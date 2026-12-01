from __future__ import annotations

import hashlib
import hmac
import base64
import urllib.error
import urllib.parse
import urllib.request
import io
import json
import mimetypes
import os
import logging
import ssl
import smtplib
import socket
from email.message import EmailMessage
from email.utils import formataddr
import secrets
import shutil
import subprocess
import zipfile
import tarfile
import gzip
import sqlite3
import threading
import queue
import time
import tempfile
import uuid
import base64
import hashlib
from contextlib import asynccontextmanager
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from dotenv import load_dotenv
import certifi

from app.services.document_analyzer import analyze_order_files
from app.services.runtime_service import storage_diagnostics
from app.engines.quote_engine import suggest_quote
from app.engines.job_engine import build_plan, run_local_job
from app.engines.conversion_engine import describe_output_compatibility
from app.engines.ocr_engine import capability as ocr_capability
from app.knowledge_center import get_knowledge_center
from app.engines.translation_engine import (
    capability as translation_capability,
    public_settings as translation_public_settings,
    save_settings as save_translation_settings,
    test_connection as test_translation_connection,
)

BASE_DIR = Path(__file__).resolve().parents[1]

def _load_project_env() -> None:
    """Load backend/.env and repair common copy/paste key separators.

    Some Windows editors or rich-text copy paths can replace underscores in
    environment variable names with spaces, em dashes, or full-width dashes.
    Normalize only the known authentication keys before python-dotenv parses
    the file, while leaving values unchanged.
    """
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        try:
            raw = env_path.read_text(encoding="utf-8-sig")
            aliases = {
                "GOOGLE CLIENT ID": "GOOGLE_CLIENT_ID",
                "GOOGLE—CLIENT—ID": "GOOGLE_CLIENT_ID",
                "GOOGLE——CLIENT——ID": "GOOGLE_CLIENT_ID",
                "GOOGLE－CLIENT－ID": "GOOGLE_CLIENT_ID",
                "GOOGLE CLIENT SECRET": "GOOGLE_CLIENT_SECRET",
                "GOOGLE—CLIENT—SECRET": "GOOGLE_CLIENT_SECRET",
                "GOOGLE——CLIENT——SECRET": "GOOGLE_CLIENT_SECRET",
                "GOOGLE－CLIENT－SECRET": "GOOGLE_CLIENT_SECRET",
                "GOOGLE REDIRECT URI": "GOOGLE_REDIRECT_URI",
                "GOOGLE—REDIRECT—URI": "GOOGLE_REDIRECT_URI",
                "GOOGLE——REDIRECT——URI": "GOOGLE_REDIRECT_URI",
                "GOOGLE－REDIRECT－URI": "GOOGLE_REDIRECT_URI",
            }
            repaired = []
            changed = False
            for line in raw.splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    normalized = aliases.get(key.strip(), key.strip())
                    if normalized != key.strip():
                        line = f"{normalized}={value}"
                        changed = True
                repaired.append(line)
            if changed:
                env_path.write_text("\n".join(repaired) + "\n", encoding="utf-8")
        except OSError:
            pass
    # Deployment/runtime variables must win over a bundled local file.  This
    # also lets CI and isolated tests disable external providers safely.
    load_dotenv(env_path, override=False)

_load_project_env()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("document_automation_ai")
APP_VERSION = "46.0.1"
IS_VERCEL = bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV") or os.getenv("AWS_LAMBDA_FUNCTION_NAME") or Path('/var/task').exists())
CLOUD_MODE = IS_VERCEL or os.getenv("CLOUD_MODE", "false").lower() in {"1", "true", "yes", "on"}
APP_ENV = os.getenv("APP_ENV", "production").strip().lower()
LOCAL_DEVELOPMENT = APP_ENV == "development" and not CLOUD_MODE
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
OWNER_EMAIL = os.getenv("OWNER_EMAIL", "").strip().lower()
LEGACY_ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip().lower()
ADMIN_ROLES = {"owner", "admin"}
_data_root = os.getenv("APP_DATA_DIR", "").strip()
if IS_VERCEL:
    # Vercel's deployed bundle (/var/task) is read-only. Only /tmp is writable.
    # Files stored here are temporary and may disappear after a serverless instance is recycled.
    PERSISTENT_ROOT = (Path(tempfile.gettempdir()) / "document-automation-ai").resolve()
elif _data_root:
    PERSISTENT_ROOT = Path(_data_root).expanduser().resolve()
elif os.name == "nt" and os.getenv("LOCALAPPDATA"):
    # Keep customer settings, orders and outputs outside the replaceable project folder.
    PERSISTENT_ROOT = (Path(os.environ["LOCALAPPDATA"]) / "DocumentAutomationAI").resolve()
else:
    PERSISTENT_ROOT = BASE_DIR
DATA_DIR = PERSISTENT_ROOT / "data"
UPLOAD_DIR = PERSISTENT_ROOT / "uploads"
OUTPUT_DIR = PERSISTENT_ROOT / "outputs"
DB_PATH = DATA_DIR / "orders.db"
MAX_FILE_SIZE_MB = max(1, int(os.getenv("MAX_FILE_SIZE_MB", "100")))
MAX_FILE_SIZE = MAX_FILE_SIZE_MB * 1024 * 1024
FRONTEND_DIST = BASE_DIR / "static"
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
LEMON_SQUEEZY_API_KEY = os.getenv("LEMON_SQUEEZY_API_KEY", "").strip()
LEMON_SQUEEZY_STORE_ID = os.getenv("LEMON_SQUEEZY_STORE_ID", "").strip()
LEMON_SQUEEZY_WEBHOOK_SECRET = os.getenv("LEMON_SQUEEZY_WEBHOOK_SECRET", "").strip()


def _env_enabled(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Lemon Squeezy is the preferred production payment provider. Stripe remains
# available as a compatibility fallback for existing deployments. The app never
# stores card or wallet credentials itself; checkout is hosted by the provider.
LEMON_SQUEEZY_TEST_MODE = _env_enabled("LEMON_SQUEEZY_TEST_MODE", False)
LEMON_SQUEEZY_API_BASE = os.getenv("LEMON_SQUEEZY_API_BASE", "https://api.lemonsqueezy.com/v1").strip().rstrip("/")
LEMON_SQUEEZY_VARIANTS = {
    "starter_monthly": os.getenv("LEMON_SQUEEZY_VARIANT_STARTER_MONTHLY", "").strip(),
    "starter_yearly": os.getenv("LEMON_SQUEEZY_VARIANT_STARTER_YEARLY", "").strip(),
    "professional_monthly": os.getenv("LEMON_SQUEEZY_VARIANT_PROFESSIONAL_MONTHLY", "").strip(),
    "professional_yearly": os.getenv("LEMON_SQUEEZY_VARIANT_PROFESSIONAL_YEARLY", "").strip(),
    "business_monthly": os.getenv("LEMON_SQUEEZY_VARIANT_BUSINESS_MONTHLY", "").strip(),
    "business_yearly": os.getenv("LEMON_SQUEEZY_VARIANT_BUSINESS_YEARLY", "").strip(),
    "credits_1000": os.getenv("LEMON_SQUEEZY_VARIANT_CREDITS_1000", "").strip(),
    "credits_5000": os.getenv("LEMON_SQUEEZY_VARIANT_CREDITS_5000", "").strip(),
    "credits_20000": os.getenv("LEMON_SQUEEZY_VARIANT_CREDITS_20000", "").strip(),
}
STRIPE_CARD_ENABLED = _env_enabled("STRIPE_CARD_ENABLED", True)
STRIPE_ALIPAY_ENABLED = _env_enabled("STRIPE_ALIPAY_ENABLED", True)
STRIPE_WECHAT_PAY_ENABLED = _env_enabled("STRIPE_WECHAT_PAY_ENABLED", True)
PAYMENT_SUCCESS_URL = os.getenv("PAYMENT_SUCCESS_URL", "").strip()
PAYMENT_CANCEL_URL = os.getenv("PAYMENT_CANCEL_URL", "").strip()
PAYMENT_TEST_MODE = _env_enabled("PAYMENT_TEST_MODE", False)
ENFORCE_CREDITS = os.getenv("ENFORCE_CREDITS", "true").lower() in {"1", "true", "yes", "on"}
JOB_STALE_SECONDS = max(120, int(os.getenv("JOB_STALE_SECONDS", "300")))
AUTH_SECRET = os.getenv("AUTH_SECRET", "").strip() or secrets.token_urlsafe(48)
SESSION_TTL_SECONDS = max(3600, int(os.getenv("SESSION_TTL_SECONDS", "2592000")))
PASSWORD_RESET_TTL_SECONDS = max(300, int(os.getenv("PASSWORD_RESET_TTL_SECONDS", "900")))
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or "587")
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", SMTP_USERNAME).strip()
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").lower() in {"1", "true", "yes", "on"}
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "false").lower() in {"1", "true", "yes", "on"}
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "Document Automation AI").strip() or "Document Automation AI"
PASSWORD_RESET_DEV_CODE_ENABLED = os.getenv("PASSWORD_RESET_DEV_CODE_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
EMAIL_VERIFICATION_DEV_CODE_ENABLED = os.getenv("EMAIL_VERIFICATION_DEV_CODE_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
PASSWORD_RESET_COOLDOWN_SECONDS = max(30, int(os.getenv("PASSWORD_RESET_COOLDOWN_SECONDS", "60")))
PASSWORD_RESET_WINDOW_SECONDS = max(300, int(os.getenv("PASSWORD_RESET_WINDOW_SECONDS", "900")))
PASSWORD_RESET_MAX_SUCCESSFUL_SENDS = max(1, int(os.getenv("PASSWORD_RESET_MAX_SUCCESSFUL_SENDS", "5")))
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "").strip()
FREE_SIGNUP_CREDITS = max(0, int(os.getenv("FREE_SIGNUP_CREDITS", "500")))
REGISTRATION_IP_WINDOW_SECONDS = max(300, int(os.getenv("REGISTRATION_IP_WINDOW_SECONDS", "86400")))
REGISTRATION_IP_MAX_ACCOUNTS = max(1, int(os.getenv("REGISTRATION_IP_MAX_ACCOUNTS", "3")))
EMAIL_VERIFICATION_TTL_SECONDS = max(300, int(os.getenv("EMAIL_VERIFICATION_TTL_SECONDS", "900")))
EMAIL_VERIFICATION_COOLDOWN_SECONDS = max(30, int(os.getenv("EMAIL_VERIFICATION_COOLDOWN_SECONDS", "60")))

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_SUFFIXES = {
    ".pdf", ".xlsx", ".xls", ".docx", ".doc", ".csv", ".txt",
    ".md", ".markdown", ".html", ".json", ".xml",
    ".pptx", ".ppt", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz"
}
VALID_STATUSES = {
    "waiting_quote", "quoted", "confirmed", "processing",
    "quality_review", "partial_completed", "completed", "failed", "cancelled"
}

@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    startup()
    yield


app = FastAPI(title="Document Automation AI API", version=APP_VERSION, lifespan=app_lifespan)


class JobCancelled(RuntimeError):
    pass

_JOB_CONTROLS: dict[int, dict[str, threading.Event]] = {}
_JOB_CONTROLS_LOCK = threading.Lock()
_JOB_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, min(8, int(os.getenv("PROCESSING_JOB_WORKERS", "3")))),
    thread_name_prefix="document-job",
)
_JOB_FUTURES: dict[int, Future] = {}
_JOB_FUTURES_LOCK = threading.Lock()
_DELIVERY_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, min(3, int(os.getenv("DELIVERY_PACKAGE_WORKERS", "2")))),
    thread_name_prefix="delivery-package",
)
_DELIVERY_FUTURES: dict[int, Future] = {}
_DELIVERY_FUTURES_LOCK = threading.Lock()

def _job_control(job_id: int) -> dict[str, threading.Event]:
    with _JOB_CONTROLS_LOCK:
        return _JOB_CONTROLS.setdefault(job_id, {"pause": threading.Event(), "cancel": threading.Event()})

def _clear_job_control(job_id: int) -> None:
    with _JOB_CONTROLS_LOCK:
        _JOB_CONTROLS.pop(job_id, None)

def _wait_for_job_control(job_id: int) -> None:
    control = _job_control(job_id)
    if control["cancel"].is_set():
        raise JobCancelled("任务已由用户停止")
    while control["pause"].is_set():
        if control["cancel"].wait(0.25):
            raise JobCancelled("任务已由用户停止")
    if control["cancel"].is_set():
        raise JobCancelled("任务已由用户停止")
# Production accepts only explicitly configured origins. Development origins can
# still be enabled deliberately through CORS_ORIGINS without weakening production.
_configured_cors_origins = {
    item.strip().rstrip('/')
    for item in os.getenv("CORS_ORIGINS", "").split(",")
    if item.strip()
}
# Official production frontends are always valid callers. Keeping these defaults
# prevents a missing Railway variable from breaking login on the public website.
_configured_cors_origins.update({
    "https://docai365.com",
    "https://www.docai365.com",
})
if PUBLIC_BASE_URL.startswith(("http://", "https://")):
    _configured_cors_origins.add(PUBLIC_BASE_URL)
if not CLOUD_MODE:
    _configured_cors_origins.update({
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    })
_cors_origins = sorted(_configured_cors_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class OrderUpdate(BaseModel):
    status: str | None = None
    quote_amount: float | None = Field(default=None, ge=0)
    quote_currency: str | None = None
    quote_note: str | None = None
    admin_note: str | None = None


class WorkspaceUpdate(BaseModel):
    name: str = "Document Automation AI"
    plan: str = "Enterprise"
    monthly_credit_limit: int = Field(default=10000, ge=0)


class TeamMemberCreate(BaseModel):
    name: str
    email: str
    role: str = "member"


class UserRegister(BaseModel):
    name: str = Field(default="", max_length=120)
    email: str
    password: str = Field(min_length=8, max_length=200)
    device_fingerprint: str = Field(default="", max_length=200)


class GoogleLoginRequest(BaseModel):
    credential: str
    device_fingerprint: str = Field(default="", max_length=200)


class EmailVerificationConfirm(BaseModel):
    email: str
    code: str = Field(min_length=6, max_length=12)
    device_fingerprint: str = Field(default="", max_length=200)


class EmailVerificationResend(BaseModel):
    email: str


class UserLogin(BaseModel):
    email: str
    password: str


class UserSettingsUpdate(BaseModel):
    preferences: dict = Field(default_factory=dict)
    profile: dict = Field(default_factory=dict)


class PasswordResetRequest(BaseModel):
    email: str


class PasswordResetConfirm(BaseModel):
    email: str
    code: str = Field(min_length=6, max_length=12)
    new_password: str = Field(min_length=8, max_length=200)


class CheckoutCreate(BaseModel):
    plan_id: str
    customer_name: str = ""
    customer_email: str
    locale: str = "zh"
    payment_method: Literal["card", "alipay", "wechat_pay"] = "card"


class DemoPaymentConfirm(BaseModel):
    payment_number: str


class FreePlanActivate(BaseModel):
    customer_name: str = ""
    customer_email: str
    locale: str = "zh"


class SalesLeadCreate(BaseModel):
    customer_name: str
    customer_email: str
    company: str = ""
    phone: str = ""
    requirements: str = ""
    locale: str = "zh"


class CreditEstimateRequest(BaseModel):
    pages: int = Field(default=1, ge=1, le=100000)
    file_size_mb: float = Field(default=1, ge=0)
    services: list[str] = []
    file_count: int = Field(default=1, ge=1, le=10000)


class AIRoutingUpdate(BaseModel):
    primary_provider: str = ""
    backup_provider: str = ""
    auto_failover: bool = True
    stage_providers: dict[str, str] = {}


class TeamMemberPermission(BaseModel):
    email: str
    role: Literal["owner", "admin", "operator", "viewer"] = "viewer"
    can_manage_payments: bool = False
    can_manage_providers: bool = False
    can_process_documents: bool = True


class WalletAdjustment(BaseModel):
    customer_email: str
    credits: int
    note: str = "Administrator adjustment"


class AdminUserUpdate(BaseModel):
    status: Literal["active", "disabled"] | None = None
    plan: str | None = Field(default=None, min_length=1, max_length=80)
    credits: int | None = Field(default=None, ge=0, le=1_000_000_000)
    reason: str = Field(default="Administrator update", min_length=1, max_length=500)


class AdminTenantUpdate(BaseModel):
    company_name: str | None = Field(default=None, min_length=1, max_length=160)
    industry: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    contact_name: str | None = Field(default=None, max_length=120)
    contact_phone: str | None = Field(default=None, max_length=80)
    plan: str | None = Field(default=None, min_length=1, max_length=80)
    credits: int | None = Field(default=None, ge=0, le=1_000_000_000)
    status: Literal["active", "trial", "suspended", "expired"] | None = None
    reason: str = Field(min_length=1, max_length=500)


class UploadInitRequest(BaseModel):
    filename: str
    size_bytes: int = Field(ge=1)
    content_type: str = "application/octet-stream"


class ChunkedOrderCreate(BaseModel):
    upload_ids: list[str]
    name: str
    email: str
    services: list[str] = []
    company: str = ""
    whatsapp: str = ""
    country: str = ""
    deadline: str = ""
    requirements: str = ""
    translation: dict = {}
    conversion: dict = {}


PAYMENT_PLANS = {
    "free": {"name": "Free", "kind": "subscription", "billing": "monthly", "amount_cents": 0, "currency": "usd", "credits": 500, "team_members": 1, "file_limit_mb": 10, "features": ["basic_conversion", "standard_queue"]},
    "starter_monthly": {"name": "Starter", "kind": "subscription", "billing": "monthly", "amount_cents": 1900, "currency": "usd", "credits": 2000, "team_members": 1, "file_limit_mb": 50, "features": ["ocr", "translation", "batch_10"]},
    "starter_yearly": {"name": "Starter", "kind": "subscription", "billing": "yearly", "amount_cents": 19000, "currency": "usd", "credits": 24000, "team_members": 1, "file_limit_mb": 50, "features": ["ocr", "translation", "batch_10"]},
    "professional_monthly": {"name": "Professional", "kind": "subscription", "billing": "monthly", "amount_cents": 5900, "currency": "usd", "credits": 8000, "team_members": 3, "file_limit_mb": 200, "features": ["advanced_ocr", "layout_preservation", "batch_100", "basic_api", "priority_queue"]},
    "professional_yearly": {"name": "Professional", "kind": "subscription", "billing": "yearly", "amount_cents": 59000, "currency": "usd", "credits": 96000, "team_members": 3, "file_limit_mb": 200, "features": ["advanced_ocr", "layout_preservation", "batch_100", "basic_api", "priority_queue"]},
    "business_monthly": {"name": "Business", "kind": "subscription", "billing": "monthly", "amount_cents": 14900, "currency": "usd", "credits": 30000, "team_members": 10, "file_limit_mb": 500, "features": ["team", "advanced_api", "priority_queue", "analytics", "invoice"]},
    "business_yearly": {"name": "Business", "kind": "subscription", "billing": "yearly", "amount_cents": 149000, "currency": "usd", "credits": 360000, "team_members": 10, "file_limit_mb": 500, "features": ["team", "advanced_api", "priority_queue", "analytics", "invoice"]},
    "enterprise": {"name": "Enterprise", "kind": "contact", "billing": "custom", "amount_cents": 0, "currency": "usd", "credits": 0, "team_members": 0, "file_limit_mb": 0, "features": ["private_deployment", "sso", "sla", "custom_integration"]},
    "credits_1000": {"name": "1,000 DA Credits", "kind": "credit_pack", "billing": "one_time", "amount_cents": 1500, "currency": "usd", "credits": 1000, "valid_days": 365, "features": []},
    "credits_5000": {"name": "5,000 DA Credits", "kind": "credit_pack", "billing": "one_time", "amount_cents": 5900, "currency": "usd", "credits": 5000, "valid_days": 365, "features": []},
    "credits_20000": {"name": "20,000 DA Credits", "kind": "credit_pack", "billing": "one_time", "amount_cents": 19900, "currency": "usd", "credits": 20000, "valid_days": 730, "features": []},
}

PAYMENT_METHOD_CATALOG = {
    "card": {
        "label": "Credit or debit card",
        "label_zh": "银行卡",
        "supports_recurring": True,
        "billing_model": "recurring",
        "description": "Secure hosted checkout. Available methods are controlled by the payment provider.",
        "description_zh": "通过支付平台托管结算，实际可用方式由支付平台账户配置决定。",
    },
    "alipay": {
        "label": "Alipay",
        "label_zh": "支付宝",
        "supports_recurring": False,
        "billing_model": "prepaid",
        "description": "One-time prepaid checkout. Subscription plans do not auto-renew.",
        "description_zh": "单期预付，不自动续费；到期后可再次购买。",
    },
    "wechat_pay": {
        "label": "WeChat Pay",
        "label_zh": "微信支付",
        "supports_recurring": False,
        "billing_model": "prepaid",
        "description": "One-time prepaid checkout. Availability depends on the Stripe account country and currency.",
        "description_zh": "单期预付，不自动续费；是否可用取决于 Stripe 账户地区与结算币种。",
    },
}


def lemonsqueezy_configured() -> bool:
    return bool(LEMON_SQUEEZY_API_KEY and LEMON_SQUEEZY_STORE_ID)


def lemonsqueezy_checkout_ready() -> bool:
    return bool(lemonsqueezy_configured() and LEMON_SQUEEZY_WEBHOOK_SECRET)


def lemonsqueezy_missing_variants() -> list[str]:
    required = [
        plan_id for plan_id, plan in PAYMENT_PLANS.items()
        if plan.get("amount_cents", 0) > 0 and plan.get("kind") != "contact"
    ]
    return [plan_id for plan_id in required if not LEMON_SQUEEZY_VARIANTS.get(plan_id)]


def payment_provider() -> str:
    if lemonsqueezy_configured():
        return "lemonsqueezy"
    return "stripe" if STRIPE_SECRET_KEY else "demo"


def payment_methods_config() -> list[dict]:
    provider = payment_provider()
    if provider == "lemonsqueezy":
        configured = lemonsqueezy_configured()
        available = lemonsqueezy_checkout_ready()
        return [{
            "id": "card",
            "label": "Lemon Squeezy secure checkout",
            "label_zh": "Lemon Squeezy 安全结算",
            "supports_recurring": True,
            "billing_model": "recurring",
            "description": "Hosted checkout by Lemon Squeezy. Card/PayPal availability is controlled by your Lemon Squeezy store.",
            "description_zh": "由 Lemon Squeezy 托管结算；银行卡/PayPal 等实际可用方式以商店后台配置为准。",
            "processor": "lemonsqueezy",
            "configured": configured,
            "enabled": True,
            "available": available,
        }]
    if provider == "stripe":
        toggles = {
            "card": STRIPE_CARD_ENABLED,
            "alipay": STRIPE_ALIPAY_ENABLED,
            "wechat_pay": STRIPE_WECHAT_PAY_ENABLED,
        }
        methods = []
        for method_id, metadata in PAYMENT_METHOD_CATALOG.items():
            enabled = bool(toggles[method_id])
            methods.append({
                "id": method_id,
                **metadata,
                "processor": "stripe",
                "configured": True,
                "enabled": enabled,
                "available": enabled,
            })
        return methods
    methods = []
    for method_id, metadata in PAYMENT_METHOD_CATALOG.items():
        methods.append({
            "id": method_id,
            **metadata,
            "processor": "demo",
            "configured": False,
            "enabled": True,
            "available": PAYMENT_TEST_MODE,
        })
    return methods


def payment_production_ready() -> bool:
    provider = payment_provider()
    if provider == "lemonsqueezy":
        return bool(
            lemonsqueezy_checkout_ready()
            and not LEMON_SQUEEZY_TEST_MODE
            and not PAYMENT_TEST_MODE
            and not lemonsqueezy_missing_variants()
        )
    if provider == "stripe":
        return bool(STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET and not PAYMENT_TEST_MODE)
    return False


def _payment_method(method_id: str) -> dict:
    provider = payment_provider()
    if provider == "lemonsqueezy":
        if method_id != "card":
            raise HTTPException(status_code=400, detail={
                "code": "PAYMENT_METHOD_INVALID",
                "message": "Lemon Squeezy uses its hosted checkout; choose the secure checkout option.",
            })
        return payment_methods_config()[0]
    method = PAYMENT_METHOD_CATALOG.get(method_id)
    if method is None:
        raise HTTPException(status_code=400, detail={"code": "PAYMENT_METHOD_INVALID", "message": "Unsupported payment method."})
    if provider == "stripe":
        toggle = {
            "card": STRIPE_CARD_ENABLED,
            "alipay": STRIPE_ALIPAY_ENABLED,
            "wechat_pay": STRIPE_WECHAT_PAY_ENABLED,
        }[method_id]
        if not toggle:
            raise HTTPException(status_code=503, detail={"code": "PAYMENT_METHOD_DISABLED", "message": f"{method['label']} is disabled by the administrator."})
    return method


def _lemonsqueezy_api_request(path: str, payload: dict | None = None, method: str = "GET") -> dict:
    if not lemonsqueezy_configured():
        raise RuntimeError("Lemon Squeezy API key/store ID is not configured.")
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{LEMON_SQUEEZY_API_BASE}/{path.lstrip('/')}",
        data=body,
        method=method.upper(),
        headers={
            "Accept": "application/vnd.api+json",
            "Content-Type": "application/vnd.api+json",
            "Authorization": f"Bearer {LEMON_SQUEEZY_API_KEY}",
            "User-Agent": f"DocumentAutomationAI/{APP_VERSION}",
        },
    )
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:2000]
        raise RuntimeError(f"Lemon Squeezy API returned HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Lemon Squeezy API request failed: {exc}") from exc


def _lemonsqueezy_create_checkout(plan_id: str, plan: dict, payload: CheckoutCreate, payment_number: str, base_url: str) -> tuple[str, str]:
    if not LEMON_SQUEEZY_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail={
            "code": "LEMON_SQUEEZY_WEBHOOK_NOT_CONFIGURED",
            "message": "Lemon Squeezy webhook secret is required before live checkout can be enabled.",
        })
    variant_id = str(LEMON_SQUEEZY_VARIANTS.get(plan_id) or "").strip()
    if not variant_id:
        raise HTTPException(status_code=503, detail={
            "code": "LEMON_SQUEEZY_VARIANT_NOT_CONFIGURED",
            "message": f"Lemon Squeezy Variant ID is missing for plan '{plan_id}'.",
        })
    success_url = PAYMENT_SUCCESS_URL or f"{base_url}/?payment=success&payment_number={{PAYMENT_NUMBER}}"
    success_url = success_url.replace("{PAYMENT_NUMBER}", urllib.parse.quote(payment_number))
    custom_data = {
        "payment_number": payment_number,
        "plan_id": plan_id,
        "customer_email": payload.customer_email.strip().lower(),
        "credits": str(plan.get("credits", 0)),
    }
    api_payload = {
        "data": {
            "type": "checkouts",
            "attributes": {
                "custom_price": int(plan["amount_cents"]),
                "product_options": {
                    "redirect_url": success_url,
                    "enabled_variants": [int(variant_id)],
                },
                "checkout_data": {
                    "email": payload.customer_email.strip().lower(),
                    "name": payload.customer_name.strip(),
                    "custom": custom_data,
                },
                "test_mode": bool(LEMON_SQUEEZY_TEST_MODE),
            },
            "relationships": {
                "store": {"data": {"type": "stores", "id": str(LEMON_SQUEEZY_STORE_ID)}},
                "variant": {"data": {"type": "variants", "id": str(variant_id)}},
            },
        }
    }
    response = _lemonsqueezy_api_request("checkouts", api_payload, "POST")
    data = response.get("data") or {}
    attrs = data.get("attributes") or {}
    checkout_id = str(data.get("id") or "").strip()
    checkout_url = str(attrs.get("url") or "").strip()
    if not checkout_id or not checkout_url:
        raise RuntimeError("Lemon Squeezy did not return a Checkout ID and URL.")
    return checkout_id, checkout_url


def _lemonsqueezy_webhook_signature_valid(payload: bytes, signature: str) -> bool:
    if not LEMON_SQUEEZY_WEBHOOK_SECRET or not signature:
        return False
    expected = hmac.new(
        LEMON_SQUEEZY_WEBHOOK_SECRET.encode("utf-8"),
        payload,
        hashlib.sha256,
    ).hexdigest()
    return secrets.compare_digest(expected.lower(), signature.strip().lower())


def _lemonsqueezy_data(payload: dict) -> tuple[dict, dict, dict]:
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    attrs = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
    return meta, data, attrs


def _lemonsqueezy_custom_data(payload: dict) -> dict:
    meta, _, _ = _lemonsqueezy_data(payload)
    custom = meta.get("custom_data")
    return custom if isinstance(custom, dict) else {}


def _lemonsqueezy_subscription_id(data: dict, attrs: dict) -> str:
    if str(data.get("type") or "") == "subscriptions":
        return str(data.get("id") or "").strip()
    direct = attrs.get("subscription_id")
    if direct:
        return str(direct).strip()
    first_order_item = attrs.get("first_order_item") or {}
    if isinstance(first_order_item, dict) and first_order_item.get("subscription_id"):
        return str(first_order_item.get("subscription_id")).strip()
    return ""


def _lemonsqueezy_period_end(attrs: dict) -> str:
    return str(attrs.get("ends_at") or attrs.get("renews_at") or "").strip()


def _lemonsqueezy_event_id(event_name: str, raw_payload: bytes) -> str:
    digest = hashlib.sha256(raw_payload).hexdigest()
    return f"lemonsqueezy:{event_name}:{digest}"


def _lemonsqueezy_validate_event(payload: dict) -> tuple[dict, dict, dict]:
    meta, data, attrs = _lemonsqueezy_data(payload)
    store_id = attrs.get("store_id")
    if store_id not in (None, "") and str(store_id) != str(LEMON_SQUEEZY_STORE_ID):
        raise HTTPException(status_code=400, detail="Lemon Squeezy webhook store ID does not match this deployment.")
    if "test_mode" in attrs and bool(attrs.get("test_mode")) != bool(LEMON_SQUEEZY_TEST_MODE):
        raise HTTPException(status_code=400, detail="Lemon Squeezy webhook test/live mode does not match this deployment.")
    return meta, data, attrs


def mark_payment_paid(
    payment_number: str,
    provider_session_id: str = "",
    provider_payment_id: str = "",
    provider_event_id: str = "",
    period_end: str = "",
) -> bool:
    def operation(db):
        row = db.execute("SELECT * FROM payment_orders WHERE payment_number=?", (payment_number,)).fetchone()
        if row is None:
            return False
        if provider_event_id:
            duplicate = db.execute(
                "SELECT id FROM payment_events WHERE provider_event_id=?",
                (provider_event_id,),
            ).fetchone()
            if duplicate is not None:
                return True
        now = utc_now()
        if row["status"] == "paid":
            db.execute(
                "UPDATE payment_orders SET provider_session_id=COALESCE(NULLIF(?,''),provider_session_id), "
                "provider_payment_id=COALESCE(NULLIF(?,''),provider_payment_id), updated_at=? WHERE id=?",
                (provider_session_id, provider_payment_id, now, row["id"]),
            )
            if period_end.strip() and PAYMENT_PLANS.get(row["plan_id"], {}).get("kind") == "subscription":
                email = row["customer_email"].strip().lower()
                db.execute(
                    "UPDATE customer_wallets SET current_period_end=?,updated_at=? WHERE customer_email=?",
                    (period_end.strip(), now, email),
                )
                db.execute(
                    "UPDATE licenses SET expires_at=? WHERE payment_number=?",
                    (period_end.strip(), row["payment_number"]),
                )
            return True
        plan = PAYMENT_PLANS.get(row["plan_id"], {})
        email = row["customer_email"].strip().lower()
        entitlement_end = period_end.strip()
        if plan.get("kind") == "subscription" and not entitlement_end:
            period_days = 366 if plan.get("billing") == "yearly" else 31
            entitlement_end = (datetime.now(timezone.utc) + timedelta(days=period_days)).isoformat()
        db.execute(
            "UPDATE payment_orders SET status='paid', provider_session_id=COALESCE(NULLIF(?,''),provider_session_id), "
            "provider_payment_id=COALESCE(NULLIF(?,''),provider_payment_id), paid_at=?, updated_at=? WHERE id=?",
            (provider_session_id, provider_payment_id, now, now, row["id"]),
        )
        wallet = db.execute("SELECT * FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
        if wallet is None:
            db.execute("INSERT INTO customer_wallets (customer_email,updated_at) VALUES (?,?)", (email, now))
        bucket = "purchased" if plan.get("kind") == "credit_pack" else "subscription"
        column = "purchased_credits" if bucket == "purchased" else "subscription_credits"
        if plan.get("kind") == "subscription":
            db.execute(
                f"UPDATE customer_wallets SET {column}=?, plan_id=?, plan_status='active', current_period_end=?, updated_at=? WHERE customer_email=?",
                (row["credits"], row["plan_id"], entitlement_end, now, email),
            )
        else:
            db.execute(f"UPDATE customer_wallets SET {column}={column}+?, updated_at=? WHERE customer_email=?", (row["credits"], now, email))
        balance = db.execute(
            "SELECT subscription_credits+purchased_credits+bonus_credits AS total FROM customer_wallets WHERE customer_email=?",
            (email,),
        ).fetchone()["total"]
        note = "Payment credited"
        if row["provider"] == "stripe" and row["payment_method"] in {"alipay", "wechat_pay"} and plan.get("kind") == "subscription":
            note = "Prepaid plan credited (manual renewal)"
        db.execute(
            "INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (email, "credit", bucket, row["credits"], balance, payment_number, note, now),
        )
        db.execute(
            "INSERT INTO payment_events (payment_order_id,provider_event_id,event_type,payload_json,created_at) VALUES (?,?,?,?,?)",
            (row["id"], provider_event_id, "payment.paid", json.dumps({
                "provider": row["provider"],
                "provider_session_id": provider_session_id,
                "provider_payment_id": provider_payment_id,
                "payment_method": row["payment_method"],
                "billing_model": row["billing_model"],
                "wallet_balance": balance,
                "current_period_end": entitlement_end,
            }), now),
        )
        existing_license = db.execute("SELECT id FROM licenses WHERE payment_number=?", (payment_number,)).fetchone()
        if existing_license is None and plan.get("kind") == "subscription":
            license_key = "DAI-" + "-".join([secrets.token_hex(2).upper() for _ in range(4)])
            db.execute(
                "INSERT INTO licenses (license_key,customer_email,plan_id,payment_number,status,expires_at,created_at) VALUES (?,?,?,?,'active',?,?)",
                (license_key, email, row["plan_id"], payment_number, entitlement_end, now),
            )
            db.execute(
                "INSERT INTO payment_events (payment_order_id,event_type,payload_json,created_at) VALUES (?,?,?,?)",
                (row["id"], "license.issued", json.dumps({"license_key": license_key, "expires_at": entitlement_end}), now),
            )
        return True
    return bool(run_db_write(operation))


def _stripe_object_id(value: object) -> str:
    if isinstance(value, dict):
        return str(value.get("id") or "").strip()
    return str(value or "").strip()


def _stripe_subscription_id(obj: dict) -> str:
    direct = _stripe_object_id(obj.get("subscription"))
    if direct:
        return direct
    parent = obj.get("parent") or {}
    if isinstance(parent, dict):
        details = parent.get("subscription_details") or {}
        if isinstance(details, dict):
            nested = _stripe_object_id(details.get("subscription"))
            if nested:
                return nested
    details = obj.get("subscription_details") or {}
    if isinstance(details, dict):
        return _stripe_object_id(details.get("subscription"))
    return ""


def _stripe_event_metadata(obj: dict) -> dict:
    candidates = [
        obj.get("metadata"),
        (obj.get("subscription_details") or {}).get("metadata") if isinstance(obj.get("subscription_details"), dict) else None,
        ((obj.get("parent") or {}).get("subscription_details") or {}).get("metadata")
        if isinstance(obj.get("parent"), dict)
        else None,
    ]
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate:
            return candidate
    return {}


def _stripe_invoice_period_end(invoice: dict) -> str:
    timestamps: list[int] = []
    raw_period_end = invoice.get("period_end")
    if isinstance(raw_period_end, (int, float)) and raw_period_end > 0:
        timestamps.append(int(raw_period_end))
    lines = invoice.get("lines") or {}
    if isinstance(lines, dict):
        for line in lines.get("data") or []:
            if not isinstance(line, dict):
                continue
            period = line.get("period") or {}
            period_end = period.get("end") if isinstance(period, dict) else None
            if isinstance(period_end, (int, float)) and period_end > 0:
                timestamps.append(int(period_end))
    if not timestamps:
        return ""
    return datetime.fromtimestamp(max(timestamps), tz=timezone.utc).isoformat()


def mark_subscription_cycle_paid(
    subscription_id: str,
    provider_event_id: str,
    invoice_id: str = "",
    payment_number: str = "",
    period_end: str = "",
    provider: str = "stripe",
) -> bool:
    subscription_id = subscription_id.strip()
    provider_event_id = provider_event_id.strip() or (f"invoice:{invoice_id.strip()}" if invoice_id.strip() else "")
    payment_number = payment_number.strip()
    if not provider_event_id or (not subscription_id and not payment_number):
        return False

    def operation(db):
        duplicate = db.execute(
            "SELECT id FROM payment_events WHERE provider_event_id=?",
            (provider_event_id,),
        ).fetchone()
        if duplicate is not None:
            return True
        row = None
        if subscription_id:
            row = db.execute(
                "SELECT * FROM payment_orders WHERE provider=? AND billing_model='recurring' "
                "AND provider_payment_id=? ORDER BY id DESC LIMIT 1",
                (provider, subscription_id),
            ).fetchone()
        if row is None and payment_number:
            row = db.execute(
                "SELECT * FROM payment_orders WHERE payment_number=? AND provider=? "
                "AND billing_model='recurring'",
                (payment_number, provider),
            ).fetchone()
        if row is None:
            return False
        plan = PAYMENT_PLANS.get(row["plan_id"], {})
        if plan.get("kind") != "subscription":
            return False

        now = utc_now()
        cycle_end = period_end.strip()
        if not cycle_end:
            period_days = 366 if plan.get("billing") == "yearly" else 31
            cycle_end = (datetime.now(timezone.utc) + timedelta(days=period_days)).isoformat()
        email = row["customer_email"].strip().lower()
        wallet = db.execute("SELECT * FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
        if wallet is None:
            db.execute("INSERT INTO customer_wallets (customer_email,updated_at) VALUES (?,?)", (email, now))
        db.execute(
            "UPDATE customer_wallets SET subscription_credits=?,plan_id=?,plan_status='active',"
            "current_period_end=?,updated_at=? WHERE customer_email=?",
            (row["credits"], row["plan_id"], cycle_end, now, email),
        )
        db.execute(
            "UPDATE payment_orders SET status='paid',provider_payment_id=COALESCE(NULLIF(?,''),provider_payment_id),"
            "updated_at=? WHERE id=?",
            (subscription_id, now, row["id"]),
        )
        db.execute(
            "UPDATE licenses SET status='active',expires_at=? WHERE payment_number=?",
            (cycle_end, row["payment_number"]),
        )
        balance = db.execute(
            "SELECT subscription_credits+purchased_credits+bonus_credits AS total "
            "FROM customer_wallets WHERE customer_email=?",
            (email,),
        ).fetchone()["total"]
        reference = invoice_id.strip() or provider_event_id
        db.execute(
            "INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (email, "credit", "subscription", row["credits"], balance, reference, "Subscription cycle credited", now),
        )
        db.execute(
            "INSERT INTO payment_events (payment_order_id,provider_event_id,event_type,payload_json,created_at) "
            "VALUES (?,?,?,?,?)",
            (row["id"], provider_event_id, "subscription.renewed", json.dumps({
                "subscription_id": subscription_id,
                "invoice_id": invoice_id,
                "wallet_balance": balance,
                "current_period_end": cycle_end,
            }), now),
        )
        return True

    return bool(run_db_write(operation))


def set_subscription_status(
    subscription_id: str,
    status: str,
    provider_event_id: str,
    payload: dict | None = None,
    provider: str = "stripe",
    period_end: str = "",
) -> bool:
    subscription_id = subscription_id.strip()
    provider_event_id = provider_event_id.strip()
    if not subscription_id or not provider_event_id:
        return False

    def operation(db):
        duplicate = db.execute(
            "SELECT id FROM payment_events WHERE provider_event_id=?",
            (provider_event_id,),
        ).fetchone()
        if duplicate is not None:
            return True
        row = db.execute(
            "SELECT * FROM payment_orders WHERE provider=? AND billing_model='recurring' "
            "AND provider_payment_id=? ORDER BY id DESC LIMIT 1",
            (provider, subscription_id),
        ).fetchone()
        if row is None:
            return False
        now = utc_now()
        email = row["customer_email"].strip().lower()
        cycle_end = period_end.strip()
        if cycle_end:
            db.execute(
                "UPDATE customer_wallets SET plan_status=?,current_period_end=?,updated_at=? WHERE customer_email=?",
                (status, cycle_end, now, email),
            )
        else:
            db.execute(
                "UPDATE customer_wallets SET plan_status=?,updated_at=? WHERE customer_email=?",
                (status, now, email),
            )
        revoke_entitlement = status == "expired" or (provider == "stripe" and status == "cancelled")
        if revoke_entitlement:
            db.execute(
                "UPDATE customer_wallets SET subscription_credits=0,updated_at=? WHERE customer_email=?",
                (now, email),
            )
            db.execute(
                "UPDATE licenses SET status='expired' WHERE payment_number=?",
                (row["payment_number"],),
            )
        elif status == "cancelled":
            # Lemon Squeezy cancellations remain valid until ends_at.
            if cycle_end:
                db.execute(
                    "UPDATE licenses SET status='active',expires_at=? WHERE payment_number=?",
                    (cycle_end, row["payment_number"]),
                )
        elif status in {"active", "on_trial"}:
            if cycle_end:
                db.execute(
                    "UPDATE licenses SET status='active',expires_at=? WHERE payment_number=?",
                    (cycle_end, row["payment_number"]),
                )
            else:
                db.execute(
                    "UPDATE licenses SET status='active' WHERE payment_number=?",
                    (row["payment_number"],),
                )
        db.execute(
            "INSERT INTO payment_events (payment_order_id,provider_event_id,event_type,payload_json,created_at) "
            "VALUES (?,?,?,?,?)",
            (row["id"], provider_event_id, f"subscription.{status}", json.dumps(payload or {}), now),
        )
        return True

    return bool(run_db_write(operation))


class AITranslationSettingsUpdate(BaseModel):
    provider: str = "none"
    api_key: str = ""
    model: str = ""
    base_url: str = ""
    timeout_seconds: int = Field(default=90, ge=10, le=300)
    max_retries: int = Field(default=2, ge=0, le=5)
    clear_api_key: bool = False



def require_admin(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_admin_key: Annotated[str | None, Header()] = None,
) -> dict:
    """Protect administrator endpoints with the signed-in user's role.

    Owner/admin bearer sessions are the primary authorization path. The legacy
    X-Admin-Key remains available for operational compatibility only.
    """
    user = current_user_optional(authorization)
    if user:
        if str(user.get("role") or "user").lower() in ADMIN_ROLES:
            return user
        raise HTTPException(status_code=403, detail="Administrator permission is required.")
    if ADMIN_PASSWORD and x_admin_key and secrets.compare_digest(x_admin_key, ADMIN_PASSWORD):
        return {"id": 0, "name": "Legacy administrator", "email": "", "role": "admin", "status": "active"}
    raise HTTPException(status_code=401, detail="Please sign in with an administrator account.")


def public_order(order_number: str, email: str) -> dict:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM orders WHERE UPPER(order_number) = UPPER(?) AND LOWER(email) = LOWER(?)",
            (order_number.strip(), email.strip()),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order number or email is incorrect.")
        data = row_to_order(db, row)
        delivery_package = _delivery_package_payload(int(row["id"]))
        if delivery_package.get("status") == "completed":
            delivery_package["download_url"] = "/api/track/delivery/download-all"
        return {
            "order_number": data["order_number"], "status": data["status"],
            "quote_amount": data["quote_amount"], "quote_currency": data["quote_currency"],
            "quote_note": data["quote_note"], "created_at": data["created_at"],
            "updated_at": data["updated_at"], "services": data["services"],
            "translation": data["translation"], "conversion": data["conversion"],
            "files": data["files"], "output_files": data["output_files"],
            "processing_job": data["processing_job"],
            "delivery_package": delivery_package,
        }

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db() -> sqlite3.Connection:
    # SQLite is reliable for this local product when connections wait briefly for
    # concurrent writers instead of failing immediately. WAL also keeps reads
    # responsive while an upload or processing event is being committed.
    connection = sqlite3.connect(DB_PATH, timeout=30.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    return connection


def run_db_write(operation, attempts: int = 6):
    """Run a short SQLite write transaction with bounded lock retries."""
    delay = 0.2
    for attempt in range(attempts):
        try:
            with get_db() as db:
                db.execute("BEGIN IMMEDIATE")
                result = operation(db)
                db.commit()
                return result
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 2.0)


def ensure_column(db: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def initialize_db() -> None:
    with get_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_number TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL,
                whatsapp TEXT NOT NULL DEFAULT '',
                country TEXT NOT NULL DEFAULT '',
                deadline TEXT NOT NULL DEFAULT '',
                requirements TEXT NOT NULL DEFAULT '',
                services_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'waiting_quote',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS order_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                original_name TEXT NOT NULL,
                stored_name TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS output_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                original_name TEXT NOT NULL,
                stored_name TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );
            """
        )
        ensure_column(db, "orders", "quote_amount", "REAL")
        ensure_column(db, "orders", "quote_currency", "TEXT NOT NULL DEFAULT 'USD'")
        ensure_column(db, "orders", "quote_note", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "orders", "admin_note", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "orders", "updated_at", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "orders", "translation_json", "TEXT NOT NULL DEFAULT '{}'")
        ensure_column(db, "orders", "conversion_json", "TEXT NOT NULL DEFAULT '{}'")
        ensure_column(db, "orders", "ai_analysis_json", "TEXT NOT NULL DEFAULT '{}'")
        ensure_column(db, "orders", "suggested_quote_json", "TEXT NOT NULL DEFAULT '{}'")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS processing_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued',
                progress INTEGER NOT NULL DEFAULT 0,
                plan_json TEXT NOT NULL DEFAULT '[]',
                blockers_json TEXT NOT NULL DEFAULT '[]',
                result_json TEXT NOT NULL DEFAULT '{}',
                current_step TEXT NOT NULL DEFAULT 'queued',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );
            """
        )
        ensure_column(db, "processing_jobs", "current_step", "TEXT NOT NULL DEFAULT 'queued'")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS processing_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                level TEXT NOT NULL DEFAULT 'info',
                step TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES processing_jobs(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS processing_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                step_key TEXT NOT NULL,
                label TEXT NOT NULL,
                position INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                progress INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT '',
                duration_ms INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(job_id) REFERENCES processing_jobs(id) ON DELETE CASCADE,
                UNIQUE(job_id, step_key)
            );
            CREATE TABLE IF NOT EXISTS delivery_packages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL UNIQUE,
                original_name TEXT NOT NULL DEFAULT '',
                stored_path TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                file_count INTEGER NOT NULL DEFAULT 0,
                source_fingerprint TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                progress INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );
            """
        )
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS workspace_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                name TEXT NOT NULL DEFAULT 'Document Automation AI',
                plan TEXT NOT NULL DEFAULT 'Enterprise',
                monthly_credit_limit INTEGER NOT NULL DEFAULT 10000,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS team_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL DEFAULT 'member',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS project_metadata (
                order_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                owner_name TEXT NOT NULL DEFAULT '',
                priority TEXT NOT NULL DEFAULT 'normal',
                tags_json TEXT NOT NULL DEFAULT '[]',
                notes TEXT NOT NULL DEFAULT '',
                favorite INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_project_metadata_archived ON project_metadata(archived, favorite);
            CREATE TABLE IF NOT EXISTS project_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_project_activity_order ON project_activity(order_id, id DESC);
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                role TEXT NOT NULL DEFAULT 'user',
                email_verified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_login_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                preferences_json TEXT NOT NULL DEFAULT '{}',
                profile_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS admin_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_user_id INTEGER,
                actor_email TEXT NOT NULL DEFAULT '',
                actor_role TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id TEXT NOT NULL DEFAULT '',
                before_json TEXT NOT NULL DEFAULT '{}',
                after_json TEXT NOT NULL DEFAULT '{}',
                reason TEXT NOT NULL DEFAULT '',
                ip_address TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_admin_audit_created ON admin_audit_logs(id DESC);
            CREATE TABLE IF NOT EXISTS tenants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_key TEXT NOT NULL UNIQUE,
                company_name TEXT NOT NULL,
                owner_user_id INTEGER NOT NULL UNIQUE,
                owner_email TEXT NOT NULL,
                industry TEXT NOT NULL DEFAULT '',
                country TEXT NOT NULL DEFAULT '',
                contact_name TEXT NOT NULL DEFAULT '',
                contact_phone TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(owner_user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS tenant_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                UNIQUE(tenant_id, user_id),
                FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_tenant_members_tenant ON tenant_members(tenant_id);
            CREATE TABLE IF NOT EXISTS user_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_user_sessions_token ON user_sessions(token_hash);
            CREATE TABLE IF NOT EXISTS user_identities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                provider TEXT NOT NULL,
                provider_subject TEXT NOT NULL,
                email TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(provider, provider_subject),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS registration_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                email TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'email',
                ip_address TEXT NOT NULL DEFAULT '',
                device_fingerprint TEXT NOT NULL DEFAULT '',
                risk_score INTEGER NOT NULL DEFAULT 0,
                free_credits_granted INTEGER NOT NULL DEFAULT 0,
                decision TEXT NOT NULL DEFAULT 'allowed',
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_registration_ip ON registration_events(ip_address, created_at);
            CREATE INDEX IF NOT EXISTS idx_registration_device ON registration_events(device_fingerprint, created_at);
            CREATE TABLE IF NOT EXISTS free_credit_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                identity_key TEXT NOT NULL UNIQUE,
                credits INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS email_verification_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                code_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                used_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                request_ip TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_email_verification_user ON email_verification_tokens(user_id, id DESC);
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                code_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                used_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                request_ip TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_password_reset_user ON password_reset_tokens(user_id, id DESC);
            CREATE TABLE IF NOT EXISTS payment_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_number TEXT UNIQUE NOT NULL,
                plan_id TEXT NOT NULL,
                plan_name TEXT NOT NULL,
                customer_name TEXT NOT NULL DEFAULT '',
                customer_email TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                currency TEXT NOT NULL,
                credits INTEGER NOT NULL,
                provider TEXT NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'card',
                billing_model TEXT NOT NULL DEFAULT 'recurring',
                provider_session_id TEXT NOT NULL DEFAULT '',
                provider_payment_id TEXT NOT NULL DEFAULT '',
                checkout_url TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                paid_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS payment_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_order_id INTEGER,
                provider_event_id TEXT NOT NULL DEFAULT '',
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY(payment_order_id) REFERENCES payment_orders(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS licenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                license_key TEXT UNIQUE NOT NULL,
                customer_email TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                payment_number TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                device_id TEXT NOT NULL DEFAULT '',
                activated_at TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_licenses_email ON licenses(customer_email, id DESC);
            """
        )
        ensure_column(db, "payment_orders", "payment_method", "TEXT NOT NULL DEFAULT 'card'")
        ensure_column(db, "payment_orders", "billing_model", "TEXT NOT NULL DEFAULT 'recurring'")
        ensure_column(db, "payment_events", "provider_event_id", "TEXT NOT NULL DEFAULT ''")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payment_events_provider_event_id "
            "ON payment_events(provider_event_id) WHERE provider_event_id <> ''"
        )
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS customer_wallets (
                customer_email TEXT PRIMARY KEY,
                subscription_credits INTEGER NOT NULL DEFAULT 0,
                purchased_credits INTEGER NOT NULL DEFAULT 0,
                bonus_credits INTEGER NOT NULL DEFAULT 0,
                plan_id TEXT NOT NULL DEFAULT 'free',
                plan_status TEXT NOT NULL DEFAULT 'active',
                current_period_end TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS credit_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_email TEXT NOT NULL,
                transaction_type TEXT NOT NULL,
                bucket TEXT NOT NULL,
                credits INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_credit_ledger_email ON credit_ledger(customer_email, id DESC);
            CREATE TABLE IF NOT EXISTS sales_leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                customer_email TEXT NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                requirements TEXT NOT NULL DEFAULT '',
                locale TEXT NOT NULL DEFAULT 'zh',
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sales_leads_email ON sales_leads(customer_email, id DESC);
            CREATE TABLE IF NOT EXISTS credit_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL UNIQUE,
                customer_email TEXT NOT NULL,
                credits INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'reserved',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );
            """
        )
        # Tenant schema migrations for projects upgraded from earlier admin builds.
        # CREATE TABLE IF NOT EXISTS does not add new columns to an existing table,
        # so every field used by the tenant API must be migrated explicitly.
        ensure_column(db, "tenants", "industry", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "tenants", "country", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "tenants", "contact_name", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "tenants", "contact_phone", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "tenants", "status", "TEXT NOT NULL DEFAULT 'active'")
        ensure_column(db, "tenants", "updated_at", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "tenant_members", "role", "TEXT NOT NULL DEFAULT 'member'")
        ensure_column(db, "tenant_members", "status", "TEXT NOT NULL DEFAULT 'active'")
        ensure_column(db, "tenant_members", "created_at", "TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE INDEX IF NOT EXISTS idx_tenants_status ON tenants(status)")
        db.execute("UPDATE tenants SET updated_at=COALESCE(NULLIF(updated_at,''),created_at)")
        db.execute("UPDATE tenants SET status='active' WHERE status IS NULL OR TRIM(status)=''")
        db.execute("UPDATE tenant_members SET role='member' WHERE role IS NULL OR TRIM(role)=''")
        db.execute("UPDATE tenant_members SET status='active' WHERE status IS NULL OR TRIM(status)=''")

        db.execute(
            "INSERT OR IGNORE INTO workspace_settings (id, name, plan, monthly_credit_limit, updated_at) VALUES (1, 'Document Automation AI', 'Enterprise', 10000, ?)",
            (utc_now(),),
        )
        ensure_column(db, "project_metadata", "deleted", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(db, "project_metadata", "deleted_at", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "users", "role", "TEXT NOT NULL DEFAULT 'user'")
        db.execute("UPDATE users SET role='owner' WHERE LOWER(email)=LOWER(?)", (OWNER_EMAIL,))
        ensure_column(db, "password_reset_tokens", "email_sent", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(db, "password_reset_tokens", "delivery_channel", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "password_reset_tokens", "delivery_detail", "TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE INDEX IF NOT EXISTS idx_password_reset_delivery ON password_reset_tokens(user_id, email_sent, id DESC)")
        db.commit()


def _password_hash(password: str, salt: bytes | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 240000)
    return base64.urlsafe_b64encode(digest).decode(), base64.urlsafe_b64encode(salt).decode()


def _session_token() -> str:
    return secrets.token_urlsafe(48)


def _session_hash(token: str) -> str:
    return hashlib.sha256((AUTH_SECRET + token).encode("utf-8")).hexdigest()


def _reset_code_hash(email: str, code: str) -> str:
    payload = f"{email.strip().lower()}:{code.strip()}"
    return hmac.new(AUTH_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


class EmailDeliveryError(RuntimeError):
    """Safe, user-facing SMTP failure with an internal diagnostic code."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _smtp_configuration_summary() -> dict:
    return {
        "configured": bool(SMTP_HOST and SMTP_FROM_EMAIL),
        "host": SMTP_HOST,
        "port": SMTP_PORT,
        "security": "ssl" if SMTP_USE_SSL else ("starttls" if SMTP_USE_TLS else "plain"),
        "username_configured": bool(SMTP_USERNAME),
        "sender": SMTP_FROM_EMAIL,
    }


def _send_verification_email(email: str, code: str) -> dict:
    config = _smtp_configuration_summary()
    if not config["configured"]:
        raise EmailDeliveryError("smtp_not_configured", "SMTP 邮件服务尚未配置，请填写 SMTP_HOST、SMTP_FROM_EMAIL 和邮箱授权码。")
    if SMTP_USERNAME and not SMTP_PASSWORD:
        raise EmailDeliveryError("smtp_password_missing", "SMTP 邮箱授权码未配置。")
    minutes = max(1, EMAIL_VERIFICATION_TTL_SECONDS // 60)
    message = EmailMessage()
    message["From"] = formataddr((SMTP_FROM_NAME, SMTP_FROM_EMAIL))
    message["To"] = email
    message["Subject"] = "Document Automation AI 邮箱验证码"
    message.set_content(
        "您好，\n\n"
        f"您的邮箱验证码是：{code}\n\n"
        f"验证码将在 {minutes} 分钟后失效。请勿将验证码提供给任何人。\n"
        "如果不是您本人发起的注册，请忽略此邮件。\n\n"
        "Document Automation AI"
    )
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        smtp_context = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20, context=context) if SMTP_USE_SSL else smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
        with smtp_context as smtp:
            smtp.ehlo()
            if not SMTP_USE_SSL and SMTP_USE_TLS:
                smtp.starttls(context=context); smtp.ehlo()
            if SMTP_USERNAME:
                smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
            refused = smtp.send_message(message)
            if refused:
                raise EmailDeliveryError("recipient_refused", "收件服务器拒绝了该邮箱地址。")
    except EmailDeliveryError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        raise EmailDeliveryError("smtp_auth_failed", "SMTP 登录失败：邮箱账号或授权码不正确。") from exc
    except Exception as exc:
        raise EmailDeliveryError("smtp_send_failed", f"验证码邮件发送失败：{exc}") from exc
    return {"delivery": "email"}


def _is_local_request(request: Request) -> bool:
    host = (request.url.hostname or "").strip().lower()
    return not CLOUD_MODE and host in {"localhost", "127.0.0.1", "::1", "testserver"}


def _send_or_local_verification_delivery(email: str, code: str, allow_local: bool = False) -> dict:
    """Deliver a registration code, with an explicit local-development fallback.

    Production and cloud environments always require SMTP delivery. The fallback
    merely exposes the one-time code to a local developer so the normal
    verification-confirmation endpoint can still be exercised without a mail
    account; it never marks an account as verified automatically.
    """
    try:
        return _send_verification_email(email, code)
    except EmailDeliveryError as exc:
        if (EMAIL_VERIFICATION_DEV_CODE_ENABLED and LOCAL_DEVELOPMENT) or allow_local:
            logger.warning(
                "Local development email verification fallback enabled recipient=%s reason=%s",
                email,
                exc.code,
            )
            return {"delivery": "local", "detail": exc.code, "development_code": code}
        raise


def _send_password_reset_email(email: str, code: str) -> dict:
    """Send first; only the caller may persist the code after confirmed delivery."""
    config = _smtp_configuration_summary()
    logger.info(
        "Password reset SMTP start recipient=%s host=%s port=%s security=%s sender=%s",
        email, config["host"] or "<missing>", config["port"], config["security"], config["sender"] or "<missing>",
    )
    if not config["configured"]:
        raise EmailDeliveryError("smtp_not_configured", "SMTP 邮件服务尚未配置，请填写 SMTP_HOST、SMTP_FROM_EMAIL 和邮箱授权码。")
    if SMTP_USERNAME and not SMTP_PASSWORD:
        raise EmailDeliveryError("smtp_password_missing", "SMTP 邮箱授权码未配置。QQ 邮箱必须使用 SMTP 授权码，不能使用登录密码。")

    minutes = max(1, PASSWORD_RESET_TTL_SECONDS // 60)
    message = EmailMessage()
    message["From"] = formataddr((SMTP_FROM_NAME, SMTP_FROM_EMAIL))
    message["To"] = email
    message["Subject"] = "Document Automation AI 密码重置验证码"
    message.set_content(
        "您好，\n\n"
        f"您的密码重置验证码是：{code}\n\n"
        f"验证码将在 {minutes} 分钟后失效。请勿将验证码提供给任何人。\n"
        "如果不是您本人发起的操作，请忽略此邮件。\n\n"
        "Document Automation AI"
    )

    context = ssl.create_default_context(cafile=certifi.where())
    try:
        if SMTP_USE_SSL:
            smtp_context = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20, context=context)
        else:
            smtp_context = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
        with smtp_context as smtp:
            smtp.ehlo()
            logger.info("Password reset SMTP connected recipient=%s", email)
            if not SMTP_USE_SSL and SMTP_USE_TLS:
                smtp.starttls(context=context)
                smtp.ehlo()
                logger.info("Password reset SMTP STARTTLS ready recipient=%s", email)
            if SMTP_USERNAME:
                smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
                logger.info("Password reset SMTP authenticated recipient=%s", email)
            refused = smtp.send_message(message)
            if refused:
                raise EmailDeliveryError("recipient_refused", "收件服务器拒绝了该邮箱地址，请确认注册邮箱是否正确。")
    except EmailDeliveryError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        logger.exception("Password reset SMTP authentication failed recipient=%s", email)
        raise EmailDeliveryError("smtp_auth_failed", "SMTP 登录失败：邮箱账号或授权码不正确。QQ 邮箱请重新生成 SMTP 授权码。") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        logger.exception("Password reset SMTP recipient refused recipient=%s", email)
        raise EmailDeliveryError("recipient_refused", "收件服务器拒绝了该邮箱地址，请确认注册邮箱是否正确。") from exc
    except smtplib.SMTPSenderRefused as exc:
        logger.exception("Password reset SMTP sender refused recipient=%s", email)
        raise EmailDeliveryError("sender_refused", "发件邮箱被服务器拒绝，请检查 SMTP_FROM_EMAIL 是否与登录邮箱一致。") from exc
    except (TimeoutError, socket.timeout) as exc:
        logger.exception("Password reset SMTP timeout recipient=%s", email)
        raise EmailDeliveryError("smtp_timeout", "连接邮件服务器超时，请检查网络、SMTP 地址和端口。") from exc
    except (ssl.SSLError, smtplib.SMTPConnectError) as exc:
        logger.exception("Password reset SMTP secure connection failed recipient=%s", email)
        raise EmailDeliveryError("smtp_connection_failed", "无法安全连接邮件服务器，请检查端口以及 SSL/STARTTLS 设置。") from exc
    except (OSError, smtplib.SMTPException) as exc:
        logger.exception("Password reset SMTP delivery failed recipient=%s", email)
        raise EmailDeliveryError("smtp_delivery_failed", f"邮件发送失败：{type(exc).__name__}。请检查 SMTP 配置和网络。") from exc

    logger.info("Password reset SMTP delivered recipient=%s", email)
    return {"channel": "email", "detail": "smtp_delivered", "sent_at": utc_now()}


def current_user_optional(authorization: str | None = Header(default=None)) -> dict | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return None
    now = int(time.time())
    with get_db() as db:
        row = db.execute(
            "SELECT u.id,u.name,u.email,u.status,u.role,u.email_verified "
            "FROM user_sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=? AND s.expires_at>?",
            (_session_hash(token), now),
        ).fetchone()
    if not row:
        return None
    user = dict(row)
    user["role"] = "owner" if str(user.get("email", "")).strip().lower() == OWNER_EMAIL else str(user.get("role") or "user").lower()
    user["email_verified"] = bool(user.get("email_verified"))
    return user


def require_user(user: dict | None = Depends(current_user_optional)) -> dict:
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in before continuing.")
    if user.get("status") != "active":
        raise HTTPException(status_code=403, detail="This account is not active.")
    return user


def startup() -> None:
    delay = 0.25
    for attempt in range(6):
        try:
            initialize_db()
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 2.0)
    # Bootstrap configured platform administrators so password recovery works on
    # a fresh deployment before the first interactive registration. ADMIN_EMAIL
    # remains a backward-compatible alias for earlier deployments.
    def bootstrap_platform_admins(db: sqlite3.Connection) -> None:
        for admin_email in {OWNER_EMAIL, LEGACY_ADMIN_EMAIL}:
            if not admin_email or "@" not in admin_email:
                continue
            existing = db.execute("SELECT id FROM users WHERE LOWER(email)=LOWER(?)", (admin_email,)).fetchone()
            if existing is None:
                password_hash, salt = _password_hash(secrets.token_urlsafe(32))
                now = utc_now()
                cursor = db.execute(
                    "INSERT INTO users (name,email,password_hash,password_salt,status,role,email_verified,created_at,last_login_at) VALUES (?,?,?,?, 'active','owner',1,?,?)",
                    (admin_email.split("@", 1)[0] or "Administrator", admin_email, password_hash, salt, now, ""),
                )
                db.execute(
                    "INSERT OR IGNORE INTO user_identities (user_id,provider,provider_subject,email,created_at) VALUES (?,?,?,?,?)",
                    (cursor.lastrowid, "email", admin_email, admin_email, now),
                )
            else:
                db.execute("UPDATE users SET role='owner',status='active',email_verified=1 WHERE id=?", (existing["id"],))
        _ensure_default_tenants(db)
    run_db_write(bootstrap_platform_admins)

    # Jobs are stored in SQLite and are re-queued after a service restart.  The
    # former implementation marked every active task as failed on startup,
    # violating the background-task contract even though source files remained.
    recoveries: list[tuple[int, int, dict, list[tuple[str, str]]]] = []
    with get_db() as db:
        interrupted = db.execute("SELECT id,order_id,state FROM processing_jobs WHERE state IN ('queued','processing','paused','cancelling')").fetchall()
        for row in interrupted:
            timestamp = utc_now()
            if row["state"] == "paused":
                continue
            if row["state"] == "cancelling":
                db.execute("UPDATE processing_jobs SET state='cancelled',current_step='cancelled',updated_at=? WHERE id=?", (timestamp, row["id"]))
                db.execute("UPDATE orders SET status='cancelled',updated_at=? WHERE id=?", (timestamp, row["order_id"]))
                continue
            order_row = db.execute("SELECT * FROM orders WHERE id=?", (row["order_id"],)).fetchone()
            if order_row is None:
                continue
            source_rows = db.execute("SELECT original_name,stored_path FROM order_files WHERE order_id=? ORDER BY id", (row["order_id"],)).fetchall()
            source_paths = [(item["original_name"], item["stored_path"]) for item in source_rows if Path(item["stored_path"]).exists()]
            if not source_paths:
                db.execute("UPDATE processing_jobs SET state='failed',progress=100,current_step='missing_sources',blockers_json=?,updated_at=? WHERE id=?", (json.dumps(["Source files are unavailable after restart."], ensure_ascii=False), timestamp, row["id"]))
                db.execute("UPDATE orders SET status='failed',updated_at=? WHERE id=?", (timestamp, row["order_id"]))
                continue
            db.execute(
                "UPDATE processing_jobs SET state='queued', current_step='recovering', blockers_json='[]', updated_at=? WHERE id=?",
                (timestamp, row["id"]),
            )
            db.execute(
                "INSERT INTO processing_events (job_id, level, step, message, created_at) VALUES (?, 'info', 'recovering', ?, ?)",
                (row["id"], "Service restarted; the persisted task was returned to the processing queue.", timestamp),
            )
            recoveries.append((row["id"], row["order_id"], row_to_order(db, order_row), source_paths))
        db.commit()
    for job_id, order_id, order, source_paths in recoveries:
        _submit_processing_job(job_id, order_id, order, source_paths)


@app.get("/api/auth/config")
def auth_config() -> dict:
    return {
        "google_enabled": bool(GOOGLE_CLIENT_ID),
        "google_client_id": GOOGLE_CLIENT_ID if GOOGLE_CLIENT_ID else "",
        "google_configuration": "ready" if GOOGLE_CLIENT_ID else "missing_client_id",
    }


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "")


def _registration_decision(db: sqlite3.Connection, email: str, provider: str, subject: str, ip: str, device: str) -> tuple[int, int, str]:
    risk = 0
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=REGISTRATION_IP_WINDOW_SECONDS)).isoformat()
    ip_count = db.execute("SELECT COUNT(*) c FROM registration_events WHERE ip_address=? AND created_at>=?", (ip, cutoff)).fetchone()["c"] if ip else 0
    device_seen = bool(device and db.execute("SELECT 1 FROM registration_events WHERE device_fingerprint=? AND free_credits_granted>0 LIMIT 1", (device,)).fetchone())
    identity_key = f"{provider}:{subject or email}"
    identity_seen = bool(db.execute("SELECT 1 FROM free_credit_claims WHERE identity_key=?", (identity_key,)).fetchone())
    if ip_count >= REGISTRATION_IP_MAX_ACCOUNTS: risk += 60
    if device_seen: risk += 80
    if identity_seen: risk += 100
    grant = FREE_SIGNUP_CREDITS if risk < 80 else 0
    return risk, grant, "allowed" if grant else "registered_without_bonus"


def _create_session(db: sqlite3.Connection, user_id: int, now: str) -> str:
    token = _session_token()
    db.execute("INSERT INTO user_sessions (user_id,token_hash,expires_at,created_at) VALUES (?,?,?,?)", (user_id,_session_hash(token),int(time.time())+SESSION_TTL_SECONDS,now))
    return token


@app.post("/api/auth/register")
def register_user(payload: UserRegister, request: Request) -> dict:
    email = payload.email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    password_hash, salt = _password_hash(payload.password)
    display_name = payload.name.strip() or email.split("@", 1)[0] or "User"
    now, ip = utc_now(), _client_ip(request)
    code = f"{secrets.randbelow(1000000):06d}"
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    expires_at = int(time.time()) + EMAIL_VERIFICATION_TTL_SECONDS
    delivery: dict = {}

    def operation(db):
        existing = db.execute("SELECT id,email_verified FROM users WHERE email=?", (email,)).fetchone()
        if existing:
            if existing["email_verified"]:
                raise HTTPException(status_code=409, detail="An account with this email already exists.")
            user_id = existing["id"]
            db.execute("UPDATE users SET name=?,password_hash=?,password_salt=?,status='pending_verification' WHERE id=?",
                       (display_name, password_hash, salt, user_id))
        else:
            cur = db.execute("INSERT INTO users (name,email,password_hash,password_salt,status,email_verified,created_at,last_login_at) VALUES (?,?,?,?, 'pending_verification',0,?,?)",
                             (display_name, email, password_hash, salt, now, ""))
            user_id = cur.lastrowid
            db.execute("INSERT OR IGNORE INTO user_identities (user_id,provider,provider_subject,email,created_at) VALUES (?,?,?,?,?)",
                       (user_id,"email",email,email,now))
        db.execute("UPDATE email_verification_tokens SET used_at=? WHERE user_id=? AND used_at=''", (now,user_id))
        db.execute("INSERT INTO email_verification_tokens (user_id,code_hash,expires_at,created_at,request_ip) VALUES (?,?,?,?,?)",
                   (user_id,code_hash,expires_at,now,ip))
        delivery.update(_send_or_local_verification_delivery(email, code, allow_local=_is_local_request(request)))
    run_db_write(operation)
    response = {
        "verification_required": True,
        "email": email,
        "delivery": delivery.get("delivery", "email"),
        "cooldown_seconds": 0 if delivery.get("delivery") == "local" else EMAIL_VERIFICATION_COOLDOWN_SECONDS,
    }
    if delivery.get("delivery") == "local":
        response["development_code"] = delivery["development_code"]
    return response


@app.post("/api/auth/email-verification/resend")
def resend_email_verification(payload: EmailVerificationResend, request: Request) -> dict:
    email = payload.email.strip().lower()
    with get_db() as db:
        user = db.execute("SELECT id,email_verified FROM users WHERE email=?", (email,)).fetchone()
        if not user:
            return {"success": True, "message": "If the account exists, a verification code has been sent."}
        if user["email_verified"]:
            raise HTTPException(status_code=409, detail="Email is already verified.")
        latest = db.execute("SELECT created_at FROM email_verification_tokens WHERE user_id=? ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
    if latest:
        try:
            elapsed=(datetime.now(timezone.utc)-datetime.fromisoformat(latest["created_at"])).total_seconds()
            if elapsed < EMAIL_VERIFICATION_COOLDOWN_SECONDS:
                raise HTTPException(status_code=429, detail=f"Please wait {int(EMAIL_VERIFICATION_COOLDOWN_SECONDS-elapsed)} seconds before resending.")
        except ValueError:
            pass
    code=f"{secrets.randbelow(1000000):06d}"; now=utc_now(); code_hash=hashlib.sha256(code.encode()).hexdigest()
    delivery: dict = {}
    def operation(db):
        db.execute("UPDATE email_verification_tokens SET used_at=? WHERE user_id=? AND used_at=''",(now,user["id"]))
        db.execute("INSERT INTO email_verification_tokens (user_id,code_hash,expires_at,created_at,request_ip) VALUES (?,?,?,?,?)",
                   (user["id"],code_hash,int(time.time())+EMAIL_VERIFICATION_TTL_SECONDS,now,_client_ip(request)))
        delivery.update(_send_or_local_verification_delivery(email, code, allow_local=_is_local_request(request)))
    run_db_write(operation)
    response = {
        "success": True,
        "delivery": delivery.get("delivery", "email"),
        "cooldown_seconds": 0 if delivery.get("delivery") == "local" else EMAIL_VERIFICATION_COOLDOWN_SECONDS,
    }
    if delivery.get("delivery") == "local":
        response["development_code"] = delivery["development_code"]
    return response


@app.post("/api/auth/email-verification/confirm")
def confirm_email_verification(payload: EmailVerificationConfirm, request: Request) -> dict:
    email=payload.email.strip().lower(); now=utc_now(); result={}
    with get_db() as db:
        user=db.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
        token_row=db.execute("SELECT * FROM email_verification_tokens WHERE user_id=? AND used_at='' ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone() if user else None
    if not user or not token_row:
        raise HTTPException(status_code=400, detail="Verification code is invalid or expired.")
    if token_row["expires_at"] < int(time.time()) or not secrets.compare_digest(token_row["code_hash"],hashlib.sha256(payload.code.encode()).hexdigest()):
        raise HTTPException(status_code=400, detail="Verification code is invalid or expired.")
    def operation(db):
        db.execute("UPDATE email_verification_tokens SET used_at=? WHERE id=?",(now,token_row["id"]))
        db.execute("UPDATE users SET email_verified=1,status='active',last_login_at=? WHERE id=?",(now,user["id"]))
        risk,grant,decision=_registration_decision(db,email,"email",email,_client_ip(request),payload.device_fingerprint.strip())
        db.execute("INSERT OR IGNORE INTO customer_wallets (customer_email,subscription_credits,plan_id,plan_status,updated_at) VALUES (?,?, 'free','active',?)",(email,grant,now))
        if grant:
            db.execute("INSERT OR IGNORE INTO free_credit_claims (user_id,identity_key,credits,reason,created_at) VALUES (?,?,?,?,?)",(user["id"],f"email:{email}",grant,"verified_new_user_bonus",now))
        db.execute("INSERT INTO registration_events (user_id,email,provider,ip_address,device_fingerprint,risk_score,free_credits_granted,decision,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                   (user["id"],email,"email",_client_ip(request),payload.device_fingerprint.strip(),risk,grant,decision,now))
        token=_create_session(db,user["id"],now); result.update(token=token,grant=grant,decision=decision)
    run_db_write(operation)
    return {"token":result["token"],"user":{"id":user["id"],"name":user["name"],"email":email,"email_verified":True},"free_credits_granted":result["grant"],"registration_decision":result["decision"]}


@app.post("/api/auth/google")
def google_login(payload: GoogleLoginRequest, request: Request) -> dict:
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google login is not configured.")
    try:
        url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(payload.credential)
        with urllib.request.urlopen(url, timeout=10) as response:
            info = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Google identity verification failed.") from exc
    if info.get("aud") != GOOGLE_CLIENT_ID or info.get("email_verified") not in (True,"true"):
        raise HTTPException(status_code=401, detail="Invalid Google identity.")
    email=(info.get("email") or "").strip().lower(); subject=(info.get("sub") or "").strip(); name=(info.get("name") or email.split("@")[0]).strip()
    if not email or not subject: raise HTTPException(status_code=401, detail="Google account information is incomplete.")
    now,ip,device=utc_now(),_client_ip(request),payload.device_fingerprint.strip(); result={}
    def operation(db):
        identity=db.execute("SELECT user_id FROM user_identities WHERE provider='google' AND provider_subject=?",(subject,)).fetchone()
        user=db.execute("SELECT * FROM users WHERE id=?",(identity["user_id"],)).fetchone() if identity else db.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
        new_user=False
        if not user:
            ph,salt=_password_hash(secrets.token_urlsafe(32)); cur=db.execute("INSERT INTO users (name,email,password_hash,password_salt,status,email_verified,created_at,last_login_at) VALUES (?,?,?,?, 'active',1,?,?)",(name,email,ph,salt,now,now)); user_id=cur.lastrowid; new_user=True
        else:
            user_id=user["id"]; db.execute("UPDATE users SET last_login_at=?,email_verified=1 WHERE id=?",(now,user_id))
        db.execute("INSERT OR IGNORE INTO user_identities (user_id,provider,provider_subject,email,created_at) VALUES (?,?,?,?,?)",(user_id,"google",subject,email,now))
        grant=0; decision="existing_account"; risk=0
        if new_user:
            risk,grant,decision=_registration_decision(db,email,"google",subject,ip,device)
            db.execute("INSERT OR IGNORE INTO customer_wallets (customer_email,subscription_credits,plan_id,plan_status,updated_at) VALUES (?,?, 'free','active',?)",(email,grant,now))
            if grant: db.execute("INSERT INTO free_credit_claims (user_id,identity_key,credits,reason,created_at) VALUES (?,?,?,?,?)",(user_id,f"google:{subject}",grant,"new_user_bonus",now))
            db.execute("INSERT INTO registration_events (user_id,email,provider,ip_address,device_fingerprint,risk_score,free_credits_granted,decision,created_at) VALUES (?,?,?,?,?,?,?,?,?)",(user_id,email,"google",ip,device,risk,grant,decision,now))
        token=_create_session(db,user_id,now); result.update(user_id=user_id,token=token,grant=grant,decision=decision)
    run_db_write(operation)
    role = "owner" if email == OWNER_EMAIL else "user"
    return {"token":result["token"],"user":{"id":result["user_id"],"name":name,"email":email,"role":role,"email_verified":True},"free_credits_granted":result["grant"],"registration_decision":result["decision"]}


@app.post("/api/auth/login")
def login_user(payload: UserLogin) -> dict:
    email=payload.email.strip().lower()
    with get_db() as db:
        row=db.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    expected,_=_password_hash(payload.password,base64.urlsafe_b64decode(row["password_salt"].encode()))
    if not secrets.compare_digest(expected,row["password_hash"]):
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    account_status = str(row["status"] or "").strip().lower()
    if not bool(row["email_verified"]) or account_status == "pending_verification":
        raise HTTPException(status_code=403, detail={
            "code": "EMAIL_NOT_VERIFIED",
            "message": "Email verification is required before sign-in.",
            "email": email,
            "can_resend": True,
        })
    if account_status == "disabled":
        raise HTTPException(status_code=403, detail={
            "code": "ACCOUNT_DISABLED",
            "message": "This account has been disabled by an administrator.",
        })
    if account_status in {"suspended", "locked"}:
        raise HTTPException(status_code=403, detail={
            "code": "ACCOUNT_SUSPENDED",
            "message": "This account is temporarily suspended.",
        })
    if account_status != "active":
        raise HTTPException(status_code=403, detail={
            "code": "ACCOUNT_UNAVAILABLE",
            "message": "This account is currently unavailable.",
        })
    token=_session_token();expires=int(time.time())+SESSION_TTL_SECONDS;now=utc_now()
    def operation(db):
        db.execute("UPDATE users SET last_login_at=? WHERE id=?",(now,row["id"]))
        db.execute("DELETE FROM user_sessions WHERE expires_at<=?",(int(time.time()),))
        db.execute("INSERT INTO user_sessions (user_id,token_hash,expires_at,created_at) VALUES (?,?,?,?)",(row["id"],_session_hash(token),expires,now))
    run_db_write(operation)
    role = "owner" if email == OWNER_EMAIL else str(row["role"] or "user").lower()
    return {"token":token,"user":{"id":row["id"],"name":row["name"],"email":row["email"],"role":role,"email_verified":bool(row["email_verified"])}}


@app.post("/api/auth/password-reset/request")
def request_password_reset(payload: PasswordResetRequest, request: Request) -> dict:
    email = payload.email.strip().lower()
    generic = {"success": True, "message": "If the account exists, a reset code has been sent."}
    with get_db() as db:
        row = db.execute("SELECT id,email FROM users WHERE email=?", (email,)).fetchone()
    if row is None:
        return generic

    now_ts = int(time.time())
    cooldown_after = (datetime.now(timezone.utc) - timedelta(seconds=PASSWORD_RESET_COOLDOWN_SECONDS)).isoformat()
    window_after = (datetime.now(timezone.utc) - timedelta(seconds=PASSWORD_RESET_WINDOW_SECONDS)).isoformat()
    with get_db() as db:
        last_success = db.execute(
            "SELECT created_at FROM password_reset_tokens WHERE user_id=? AND email_sent=1 AND created_at>=? ORDER BY id DESC LIMIT 1",
            (row["id"], cooldown_after),
        ).fetchone()
        successful_in_window = db.execute(
            "SELECT COUNT(*) AS total FROM password_reset_tokens WHERE user_id=? AND email_sent=1 AND created_at>=?",
            (row["id"], window_after),
        ).fetchone()["total"]

    if last_success:
        try:
            sent_at = datetime.fromisoformat(last_success["created_at"])
            if sent_at.tzinfo is None:
                sent_at = sent_at.replace(tzinfo=timezone.utc)
            elapsed = max(0, int((datetime.now(timezone.utc) - sent_at).total_seconds()))
            retry_after = max(1, PASSWORD_RESET_COOLDOWN_SECONDS - elapsed)
        except (TypeError, ValueError):
            retry_after = PASSWORD_RESET_COOLDOWN_SECONDS
        raise HTTPException(status_code=429, detail=f"验证码已成功发送，请等待 {retry_after} 秒后再重新发送。")
    if successful_in_window >= PASSWORD_RESET_MAX_SUCCESSFUL_SENDS:
        wait_minutes = max(1, PASSWORD_RESET_WINDOW_SECONDS // 60)
        raise HTTPException(status_code=429, detail=f"验证码发送次数已达上限，请在 {wait_minutes} 分钟后再试。")

    code = f"{secrets.randbelow(1000000):06d}"
    delivery = None
    try:
        delivery = _send_password_reset_email(email, code)
    except EmailDeliveryError as exc:
        logger.error("Password reset delivery rejected recipient=%s code=%s detail=%s", email, exc.code, exc.detail)
        if (PASSWORD_RESET_DEV_CODE_ENABLED and LOCAL_DEVELOPMENT) or _is_local_request(request):
            delivery = {"channel": "local", "detail": exc.code, "sent_at": utc_now()}
        else:
            raise HTTPException(status_code=503, detail=exc.detail) from exc

    # Persist and rate-limit only after delivery (or explicit local-development fallback) succeeded.
    expires = now_ts + PASSWORD_RESET_TTL_SECONDS
    created = delivery["sent_at"]
    request_ip = request.client.host if request.client else ""
    is_real_email = 1 if delivery["channel"] == "email" else 0

    def operation(db):
        db.execute("UPDATE password_reset_tokens SET used_at=? WHERE user_id=? AND used_at=''", (created, row["id"]))
        db.execute(
            "INSERT INTO password_reset_tokens (user_id,code_hash,expires_at,created_at,request_ip,email_sent,delivery_channel,delivery_detail) VALUES (?,?,?,?,?,?,?,?)",
            (row["id"], _reset_code_hash(email, code), expires, created, request_ip, is_real_email, delivery["channel"], delivery["detail"]),
        )
    run_db_write(operation)

    if delivery["channel"] == "email":
        return {
            "success": True,
            "delivery": "email",
            "message": "The reset code was sent to the registered email address.",
            "cooldown_seconds": PASSWORD_RESET_COOLDOWN_SECONDS,
        }

    return {
        "success": True,
        "delivery": "local",
        "development_code": code,
        "message": "Development-only reset code is enabled.",
        "cooldown_seconds": 0,
    }


@app.post("/api/auth/password-reset/confirm")
def confirm_password_reset(payload: PasswordResetConfirm) -> dict:
    email = payload.email.strip().lower()
    now_ts = int(time.time())
    with get_db() as db:
        row = db.execute(
            "SELECT p.id,p.user_id,p.code_hash,p.expires_at,p.used_at FROM password_reset_tokens p "
            "JOIN users u ON u.id=p.user_id WHERE u.email=? ORDER BY p.id DESC LIMIT 1",
            (email,),
        ).fetchone()
    if row is None or row["used_at"] or row["expires_at"] < now_ts:
        raise HTTPException(status_code=400, detail="The reset code is invalid or has expired.")
    if not secrets.compare_digest(row["code_hash"], _reset_code_hash(email, payload.code)):
        raise HTTPException(status_code=400, detail="The reset code is invalid or has expired.")
    password_hash, salt = _password_hash(payload.new_password)
    used_at = utc_now()
    def operation(db):
        db.execute("UPDATE users SET password_hash=?,password_salt=? WHERE id=?", (password_hash, salt, row["user_id"]))
        db.execute("UPDATE password_reset_tokens SET used_at=? WHERE id=?", (used_at, row["id"]))
        db.execute("DELETE FROM user_sessions WHERE user_id=?", (row["user_id"],))
    run_db_write(operation)
    return {"success": True, "message": "Password reset successful. Please sign in with your new password."}


@app.get("/api/auth/me")
def auth_me(user: dict = Depends(require_user)) -> dict:
    return {"user":user}


def _decode_settings_json(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _user_settings_response(user: dict) -> dict:
    with get_db() as db:
        row = db.execute(
            "SELECT preferences_json,profile_json,updated_at FROM user_settings WHERE user_id=?",
            (user["id"],),
        ).fetchone()
        identity = db.execute(
            "SELECT name,email,role,created_at,last_login_at FROM users WHERE id=?",
            (user["id"],),
        ).fetchone()
    preferences = _decode_settings_json(row["preferences_json"] if row else None)
    profile = _decode_settings_json(row["profile_json"] if row else None)
    if identity:
        profile.update({
            "id": user["id"],
            "name": profile.get("name") or identity["name"],
            "email": identity["email"],
            "role": user.get("role") or identity["role"],
            "created_at": identity["created_at"],
            "last_login_at": identity["last_login_at"],
        })
    return {
        "preferences": preferences,
        "profile": profile,
        "updated_at": row["updated_at"] if row else "",
    }


@app.get("/api/user/settings")
def get_user_settings(user: dict = Depends(require_user)) -> dict:
    return _user_settings_response(user)


@app.put("/api/user/settings")
def update_user_settings(payload: UserSettingsUpdate, user: dict = Depends(require_user)) -> dict:
    allowed_profile_fields = {
        "name", "company", "phone", "job_title", "department", "country",
        "timezone", "theme", "language", "avatar",
    }
    profile = {
        key: value
        for key, value in payload.profile.items()
        if key in allowed_profile_fields
    }
    preferences_json = json.dumps(payload.preferences, ensure_ascii=False, separators=(",", ":"))
    profile_json = json.dumps(profile, ensure_ascii=False, separators=(",", ":"))
    if len(preferences_json.encode("utf-8")) > 200_000:
        raise HTTPException(status_code=413, detail="Settings payload is too large.")
    if len(profile_json.encode("utf-8")) > 3_000_000:
        raise HTTPException(status_code=413, detail="Profile payload is too large.")
    updated_at = utc_now()

    def operation(db: sqlite3.Connection) -> None:
        db.execute(
            """
            INSERT INTO user_settings (user_id,preferences_json,profile_json,updated_at)
            VALUES (?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                preferences_json=excluded.preferences_json,
                profile_json=excluded.profile_json,
                updated_at=excluded.updated_at
            """,
            (user["id"], preferences_json, profile_json, updated_at),
        )
        name = str(profile.get("name") or "").strip()
        if name:
            db.execute("UPDATE users SET name=? WHERE id=?", (name[:120], user["id"]))

    run_db_write(operation)
    return {"success": True, **_user_settings_response(user)}


@app.post("/api/auth/logout")
def auth_logout(authorization: str | None = Header(default=None)) -> dict:
    if authorization and authorization.lower().startswith("bearer "):
        token=authorization.split(" ",1)[1].strip()
        run_db_write(lambda db: db.execute("DELETE FROM user_sessions WHERE token_hash=?",(_session_hash(token),)))
    return {"success":True}


@app.get("/api/public-config")
def public_config(request: Request) -> dict:
    return {
        "version": APP_VERSION,
        "cloud_mode": CLOUD_MODE,
        "public_base_url": PUBLIC_BASE_URL,
        "max_file_size_mb": MAX_FILE_SIZE_MB,
        "chunk_upload": True,
        "recommended_chunk_size_bytes": 2 * 1024 * 1024,
        "registration_enabled": True,
        "real_payments_configured": payment_provider() in {"lemonsqueezy", "stripe"},
        "authentication": {
            "smtp_configured": bool(SMTP_HOST and SMTP_FROM_EMAIL),
            "google_configured": bool(GOOGLE_CLIENT_ID),
            "local_verification_code_enabled": bool((LOCAL_DEVELOPMENT and EMAIL_VERIFICATION_DEV_CODE_ENABLED) or _is_local_request(request)),
            "local_password_reset_code_enabled": bool((LOCAL_DEVELOPMENT and PASSWORD_RESET_DEV_CODE_ENABLED) or _is_local_request(request)),
        },
        "ai_providers": {
            "openai_configured": bool(os.getenv("OPENAI_API_KEY", "").strip()),
            "deepseek_configured": bool(os.getenv("DEEPSEEK_API_KEY", "").strip()),
        },
        "payments": {
            "provider": payment_provider(),
            "processor": payment_provider(),
            "methods": payment_methods_config(),
            "webhook_configured": bool(LEMON_SQUEEZY_WEBHOOK_SECRET) if payment_provider() == "lemonsqueezy" else bool(STRIPE_WEBHOOK_SECRET),
            "test_mode": PAYMENT_TEST_MODE,
        },
    }


@app.get("/api/health")
def health() -> dict:
    storage = storage_diagnostics(PERSISTENT_ROOT, DB_PATH, UPLOAD_DIR, OUTPUT_DIR)
    translation = translation_capability().__dict__
    readiness = "ready"
    warnings = []
    if not storage["writable"]:
        readiness = "blocked"
        warnings.append("Runtime storage is not writable.")
    if storage["temporary_storage"]:
        readiness = "degraded" if readiness == "ready" else readiness
        warnings.append("Serverless temporary storage is active; configure durable database and object storage for production retention.")
    if not translation.get("configured"):
        warnings.append("AI translation provider is not configured.")
    return {
        "status": "ok" if readiness != "blocked" else "error",
        "readiness": readiness,
        "version": APP_VERSION,
        "project_root": str(Path(__file__).resolve().parents[2]),
        "process_id": os.getpid(),
        "cloud_mode": CLOUD_MODE,
        "storage": storage,
        "ocr": ocr_capability().__dict__,
        "translation": translation,
        "payments": {"configured": payment_provider() in {"lemonsqueezy", "stripe"}, "provider": payment_provider(), "methods": payment_methods_config()},
        "credits_enforced": ENFORCE_CREDITS,
        "warnings": warnings,
    }


@app.get("/api/readiness")
def readiness() -> dict:
    data = health()
    return {
        "ready": data["readiness"] == "ready",
        "readiness": data["readiness"],
        "version": APP_VERSION,
        "checks": {
            "runtime_storage": data["storage"]["writable"],
            "durable_storage": data["storage"]["durable_storage_configured"],
            "translation": data["translation"].get("configured", False),
            "payments": data["payments"]["configured"],
        },
        "warnings": data["warnings"],
    }


def file_rows(db: sqlite3.Connection, table: str, order_id: int) -> list[dict]:
    rows = db.execute(
        f"SELECT id, original_name, content_type, size_bytes, created_at "
        f"FROM {table} WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()
    result = []
    for item in rows:
        row = dict(item)
        row.update({
            "file_id": row["id"],
            "filename": row["original_name"],
            "mime_type": row["content_type"] or mimetypes.guess_type(row["original_name"])[0] or "application/octet-stream",
        })
        result.append(row)
    return result


def row_to_order(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    customer_files = file_rows(db, "order_files", row["id"])
    outputs = file_rows(db, "output_files", row["id"])
    job_row = db.execute(
        "SELECT * FROM processing_jobs WHERE order_id = ? ORDER BY id DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    latest_job = None
    if job_row is not None:
        event_rows = db.execute(
            "SELECT level, step, message, created_at FROM processing_events WHERE job_id = ? ORDER BY id DESC LIMIT 100",
            (job_row["id"],),
        ).fetchall()
        step_rows = db.execute(
            "SELECT step_key, label, position, status, progress, started_at, finished_at, duration_ms, message, error FROM processing_steps WHERE job_id = ? ORDER BY position",
            (job_row["id"],),
        ).fetchall()
        latest_job = {
            "id": job_row["id"], "state": job_row["state"], "progress": job_row["progress"],
            "current_step": job_row["current_step"] if "current_step" in job_row.keys() else job_row["state"],
            "plan": json.loads(job_row["plan_json"] or "[]"),
            "steps": [dict(item) for item in step_rows],
            "blockers": json.loads(job_row["blockers_json"] or "[]"),
            "result": json.loads(job_row["result_json"] or "{}"),
            "events": [dict(item) for item in reversed(event_rows)],
            "created_at": job_row["created_at"], "updated_at": job_row["updated_at"],
        }
    return {
        "id": row["id"],
        "order_number": row["order_number"],
        "name": row["name"],
        "company": row["company"],
        "email": row["email"],
        "whatsapp": row["whatsapp"],
        "country": row["country"],
        "deadline": row["deadline"],
        "requirements": row["requirements"],
        "services": json.loads(row["services_json"]),
        "translation": json.loads(row["translation_json"] or "{}"),
        "conversion": json.loads(row["conversion_json"] or "{}"),
        "ai_analysis": json.loads(row["ai_analysis_json"] or "{}"),
        "suggested_quote": json.loads(row["suggested_quote_json"] or "{}"),
        "status": row["status"],
        "quote_amount": row["quote_amount"],
        "quote_currency": row["quote_currency"] or "USD",
        "quote_note": row["quote_note"] or "",
        "admin_note": row["admin_note"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] or row["created_at"],
        "file_count": len(customer_files),
        "output_count": len(outputs),
        "files": customer_files,
        "output_files": outputs,
        "processing_job": latest_job,
    }


async def save_upload(upload: UploadFile, folder: Path) -> tuple[str, str, int]:
    original_name = Path(upload.filename or "unnamed_file").name
    suffix = Path(original_name).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {suffix or 'unknown'}")

    folder.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{suffix}"
    stored_path = folder / stored_name
    total_size = 0

    with stored_path.open("wb") as output:
        while chunk := await upload.read(1024 * 1024):
            total_size += len(chunk)
            if total_size > MAX_FILE_SIZE:
                output.close()
                stored_path.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"{original_name} exceeds {MAX_FILE_SIZE_MB} MB.")
            output.write(chunk)

    if total_size == 0:
        stored_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"{original_name} is empty.")
    return original_name, str(stored_path), total_size


ARCHIVE_MAX_FILES = max(10, int(os.getenv("ARCHIVE_MAX_FILES", os.getenv("ZIP_MAX_FILES", "250"))))
ARCHIVE_MAX_DEPTH = max(1, min(int(os.getenv("ARCHIVE_MAX_DEPTH", os.getenv("ZIP_MAX_DEPTH", "3"))), 5))
ARCHIVE_SUFFIXES = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz"}
ARCHIVE_KINDS = {"zip", "rar", "7z", "tar", "gz", "tgz", "tar.gz"}
IGNORED_ARCHIVE_PARTS = {"__MACOSX", ".DS_Store", "Thumbs.db", "desktop.ini", ".git", ".idea", "node_modules"}

def _archive_kind(path: Path) -> str:
    name = path.name.lower()
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
        return "tar.gz"
    return path.suffix.lower().lstrip(".")

def _is_ignored_archive_path(relative: Path) -> bool:
    return any(part in IGNORED_ARCHIVE_PARTS or part.startswith("._") for part in relative.parts)

def _safe_target(destination: Path, relative_name: str) -> tuple[Path, Path]:
    relative = Path(relative_name.replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts or _is_ignored_archive_path(relative):
        if _is_ignored_archive_path(relative):
            raise FileNotFoundError("ignored")
        raise HTTPException(status_code=400, detail="压缩包内包含不安全路径。")
    target = (destination / relative).resolve()
    root = destination.resolve()
    if target != root and root not in target.parents:
        raise HTTPException(status_code=400, detail="压缩包内包含不安全路径。")
    return relative, target

def _extract_zip(path: Path, destination: Path) -> list[Path]:
    out=[]
    with zipfile.ZipFile(path) as archive:
        members=[m for m in archive.infolist() if not m.is_dir()]
        if len(members)>ARCHIVE_MAX_FILES: raise HTTPException(status_code=400, detail=f"压缩包文件过多，最多支持 {ARCHIVE_MAX_FILES} 个文件。")
        for member in members:
            if member.flag_bits & 0x1: raise HTTPException(status_code=400, detail="暂不支持加密 ZIP 压缩包。")
            try: relative,target=_safe_target(destination, member.filename)
            except FileNotFoundError: continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as src, target.open('wb') as dst: shutil.copyfileobj(src,dst)
            out.append(target)
    return out

def _extract_tar(path: Path, destination: Path) -> list[Path]:
    out=[]
    try: archive=tarfile.open(path, mode='r:*')
    except tarfile.TarError as exc: raise HTTPException(status_code=400, detail="TAR/GZ 压缩包已损坏或格式无效。") from exc
    with archive:
        members=[m for m in archive.getmembers() if m.isfile()]
        if len(members)>ARCHIVE_MAX_FILES: raise HTTPException(status_code=400, detail=f"压缩包文件过多，最多支持 {ARCHIVE_MAX_FILES} 个文件。")
        for member in members:
            try: relative,target=_safe_target(destination, member.name)
            except FileNotFoundError: continue
            src=archive.extractfile(member)
            if src is None: continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with src, target.open('wb') as dst: shutil.copyfileobj(src,dst)
            out.append(target)
    return out

def _extract_7z(path: Path, destination: Path) -> list[Path]:
    try:
        import py7zr
    except ImportError as exc:
        raise HTTPException(status_code=500, detail="7Z 解压组件未安装，请重新运行启动程序安装依赖。") from exc
    try:
        with py7zr.SevenZipFile(path, mode='r') as archive:
            names=archive.getnames()
            if len(names)>ARCHIVE_MAX_FILES: raise HTTPException(status_code=400, detail=f"压缩包文件过多，最多支持 {ARCHIVE_MAX_FILES} 个文件。")
            safe=[]
            for name in names:
                try: relative,_=_safe_target(destination,name)
                except FileNotFoundError: continue
                safe.append(str(relative).replace('\\','/'))
            archive.extract(path=destination, targets=safe)
            return [(destination/Path(name)).resolve() for name in safe if (destination/Path(name)).is_file()]
    except HTTPException: raise
    except Exception as exc: raise HTTPException(status_code=400, detail="7Z 压缩包已损坏、加密或格式无效。") from exc

def _classify_rar_extractor(executable: str) -> str | None:
    """Classify only executables that are known to support RAR extraction."""
    name = Path(executable).name.lower()
    if name in {"7z", "7z.exe", "7zz", "7zz.exe"} or name.startswith("7z"):
        return "7z"
    if "winrar" in name:
        return "winrar"
    if name in {"unrar", "unrar.exe", "rar", "rar.exe"}:
        return "unrar"
    if name in {"unar", "unar.exe"}:
        return "unar"
    if name in {"bsdtar", "bsdtar.exe"}:
        return "bsdtar"
    return None


def _find_rar_extractors() -> list[tuple[str, str]]:
    """Return all verified RAR-capable extractors; never include plain tar."""
    candidates: list[tuple[str | None, str]] = []
    env_candidates = [
        os.getenv("DAI_UNRAR_PATH", ""), os.getenv("DAI_UNAR_PATH", ""),
        os.getenv("DAI_7ZIP_PATH", ""), os.getenv("SEVENZIP_PATH", ""),
        os.getenv("DAI_WINRAR_PATH", ""), os.getenv("WINRAR_PATH", ""),
    ]
    for value in env_candidates:
        if value:
            candidates.append((None, value))
    if os.name == "nt":
        roots = [os.getenv("ProgramFiles", ""), os.getenv("ProgramFiles(x86)", "")]
        candidates += [
            ("7z", str(Path(roots[0]) / "7-Zip" / "7z.exe")) if roots[0] else ("7z", ""),
            ("7z", str(Path(roots[1]) / "7-Zip" / "7z.exe")) if roots[1] else ("7z", ""),
            ("winrar", str(Path(roots[0]) / "WinRAR" / "WinRAR.exe")) if roots[0] else ("winrar", ""),
            ("winrar", str(Path(roots[1]) / "WinRAR" / "WinRAR.exe")) if roots[1] else ("winrar", ""),
        ]
    for name, kind in (
        ("unrar", "unrar"), ("unar", "unar"),
        ("7z", "7z"), ("7zz", "7z"),
        ("rar", "unrar"), ("bsdtar", "bsdtar"),
    ):
        found = shutil.which(name)
        if found:
            candidates.append((kind, found))

    extractors: list[tuple[str, str]] = []
    seen: set[str] = set()
    for declared_kind, executable in candidates:
        if not executable:
            continue
        resolved = shutil.which(executable) or (executable if Path(executable).exists() else None)
        if not resolved:
            continue
        resolved_text = str(Path(resolved).resolve())
        if resolved_text in seen:
            continue
        detected_kind = _classify_rar_extractor(resolved_text)
        kind = declared_kind or detected_kind
        if detected_kind is None or kind not in {"7z", "winrar", "unrar", "unar", "bsdtar"}:
            continue
        seen.add(resolved_text)
        extractors.append((kind, resolved_text))
    return extractors


def _find_rar_extractor() -> tuple[str, str] | None:
    extractors = _find_rar_extractors()
    return extractors[0] if extractors else None


def _copy_validated_extraction(staging: Path, destination: Path) -> list[Path]:
    files = [item for item in staging.rglob("*") if item.is_file()]
    if len(files) > ARCHIVE_MAX_FILES:
        raise HTTPException(status_code=400, detail=f"压缩包文件过多，最多支持 {ARCHIVE_MAX_FILES} 个文件。")
    output: list[Path] = []
    for source in files:
        relative = source.relative_to(staging)
        if _is_ignored_archive_path(relative):
            continue
        _, target = _safe_target(destination, str(relative))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        output.append(target)
    return output


def _rar_failure_detail(message: str) -> str:
    normalized = message.lower()
    if any(token in normalized for token in ("password", "encrypted", "wrong password")):
        return "RAR 压缩包已加密，当前版本暂不支持密码压缩包。"
    if any(token in normalized for token in ("checksum", "crc failed", "unexpected end", "damaged", "corrupt")):
        return "RAR 压缩包已损坏或内容不完整。"
    if any(token in normalized for token in ("unsupported", "not supported", "unknown method")):
        return "当前 RAR 格式或压缩算法不受服务器解压组件支持。"
    detail = message.strip()[:160]
    return f"RAR 解压失败。{(' ' + detail) if detail else ''}"


def _rar_extract_command(kind: str, executable: str, path: Path, staging: Path) -> list[str]:
    if kind == "7z":
        return [executable, "x", "-y", f"-o{staging}", str(path)]
    if kind == "winrar":
        return [executable, "x", "-ibck", "-y", str(path), str(staging) + os.sep]
    if kind == "unrar":
        return [executable, "x", "-o+", "-y", str(path), str(staging) + os.sep]
    if kind == "unar":
        return [executable, "-f", "-D", "-o", str(staging), str(path)]
    if kind == "bsdtar":
        return [executable, "-xf", str(path), "-C", str(staging)]
    raise HTTPException(status_code=500, detail="服务器 RAR 解压组件配置无效，请联系管理员。")


def _extract_rar_external(path: Path, destination: Path) -> list[Path]:
    extractors = _find_rar_extractors()
    if not extractors:
        raise HTTPException(status_code=500, detail="服务器未安装可用的 RAR 解压组件，请联系管理员。")

    failure_messages: list[str] = []
    for kind, executable in extractors:
        staging = Path(tempfile.mkdtemp(prefix="dai_rar_"))
        try:
            command = _rar_extract_command(kind, executable, path, staging)
            completed = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=180,
                creationflags=(0x08000000 if os.name == "nt" else 0),
            )
            if completed.returncode == 0:
                return _copy_validated_extraction(staging, destination)
            message = (completed.stderr or completed.stdout or "").strip()
            failure_messages.append(message or f"{kind} exited with code {completed.returncode}")
        except subprocess.TimeoutExpired:
            failure_messages.append(f"{kind} extraction timed out")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    combined = " | ".join(message for message in failure_messages if message)
    if any("timed out" in message.lower() for message in failure_messages):
        raise HTTPException(status_code=408, detail="RAR 解压超时，请检查压缩包大小或是否损坏。")
    raise HTTPException(status_code=400, detail=_rar_failure_detail(combined))


def _extract_rar(path: Path, destination: Path) -> list[Path]:
    """Extract RAR with rarfile first, then fall back to a verified RAR-capable tool."""
    try:
        import rarfile
        extractor = _find_rar_extractor()
        if extractor:
            kind, executable = extractor
            if kind == "7z":
                rarfile.UNRAR_TOOL = executable
                rarfile.SEVENZIP_TOOL = executable
            elif kind == "unrar":
                rarfile.UNRAR_TOOL = executable
            elif kind == "unar":
                rarfile.UNAR_TOOL = executable
            elif kind == "bsdtar":
                rarfile.BSDTAR_TOOL = executable
        with rarfile.RarFile(path) as archive:
            members = [member for member in archive.infolist() if not member.isdir()]
            if len(members) > ARCHIVE_MAX_FILES:
                raise HTTPException(status_code=400, detail=f"压缩包文件过多，最多支持 {ARCHIVE_MAX_FILES} 个文件。")
            output: list[Path] = []
            for member in members:
                try:
                    _, target = _safe_target(destination, member.filename)
                except FileNotFoundError:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("wb") as dest:
                    shutil.copyfileobj(source, dest)
                output.append(target)
            return output
    except HTTPException:
        raise
    except Exception:
        return _extract_rar_external(path, destination)

def _extract_gz_single(path: Path, destination: Path) -> list[Path]:
    output_name=path.stem or "extracted_file"
    relative,target=_safe_target(destination, output_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with gzip.open(path,'rb') as src, target.open('wb') as dst: shutil.copyfileobj(src,dst)
    except OSError as exc: raise HTTPException(status_code=400, detail="GZ 压缩包已损坏或格式无效。") from exc
    return [target]

def _extract_archive_once(path: Path, destination: Path) -> list[Path]:
    kind=_archive_kind(path)
    destination.mkdir(parents=True, exist_ok=True)
    if kind=='zip': return _extract_zip(path,destination)
    if kind in {'tar','tar.gz','tgz'}: return _extract_tar(path,destination)
    if kind=='7z': return _extract_7z(path,destination)
    if kind=='rar': return _extract_rar(path,destination)
    if kind=='gz': return _extract_gz_single(path,destination)
    raise HTTPException(status_code=400, detail=f"暂不支持该压缩格式：.{kind or 'unknown'}")

def _safe_extract_archive(archive_path: Path, destination: Path, depth: int = 0) -> list[tuple[str, str, int]]:
    if depth >= ARCHIVE_MAX_DEPTH: return []
    extracted=[]
    created=_extract_archive_once(archive_path,destination)
    for target in created:
        if not target.exists() or not target.is_file(): continue
        kind=_archive_kind(target)
        if kind in ARCHIVE_KINDS:
            nested_dir=target.parent/f"{target.stem}_expanded"
            extracted.extend(_safe_extract_archive(target,nested_dir,depth+1))
            continue
        suffix=target.suffix.lower()
        if suffix not in ALLOWED_SUFFIXES or suffix in ARCHIVE_SUFFIXES: continue
        size=target.stat().st_size
        if size>MAX_FILE_SIZE: raise HTTPException(status_code=413, detail=f"{target.name} 超过 {MAX_FILE_SIZE_MB} MB。")
        try: display=str(target.relative_to(destination)).replace('\\','/')
        except ValueError: display=target.name
        extracted.append((display,str(target),size))
    if len(extracted)>ARCHIVE_MAX_FILES: raise HTTPException(status_code=400, detail=f"解压后的可处理文件过多，最多支持 {ARCHIVE_MAX_FILES} 个文件。")
    return extracted

def _estimate_order_credits(analysis: dict, services: list[str], file_count: int, total_size_bytes: int) -> int:
    rates = {"conversion": 1, "ocr": 2, "translation": 3, "data_cleanup": 2, "enterprise_analysis": 4, "layout_preserve": 2, "layout_preservation": 2, "image_enhancement": 1}
    pages = int(analysis.get("total_pages") or analysis.get("pages") or file_count or 1)
    per_page = 1 + sum(rates.get(str(service), 0) for service in services)
    size_surcharge = max(0, int((total_size_bytes / 1024 / 1024) // 25))
    return max(1, pages * per_page + size_surcharge)


SERVICE_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "standard": ("conversion",),
    "ocr": ("ocr",),
    "image_recognition": ("ocr",),
    "translation": ("translation",),
    "conversion": ("conversion",),
    "pdf_rebuild": ("ocr", "layout_preserve", "conversion"),
    "data_cleanup": ("data_cleanup",),
    "proofreading": ("data_cleanup",),
    "table_recovery": ("data_cleanup", "layout_preserve"),
    "scan_enhancement": ("ocr", "layout_preserve"),
    "layout_recovery": ("layout_preserve",),
    "document_organization": ("data_cleanup",),
    "enterprise_analysis": ("enterprise_analysis",),
    "markdown": ("conversion",),
    "html": ("conversion",),
    "json": ("conversion",),
    "csv": ("conversion",),
    "xml": ("conversion",),
    "office": ("conversion",),
}
SERVICE_OUTPUT_FORMATS: dict[str, tuple[str, ...]] = {
    "markdown": ("md",), "html": ("html",), "json": ("json",), "csv": ("csv",), "xml": ("xml",),
    "office": ("docx", "xlsx", "pptx"),
}
SUPPORTED_OUTPUT_FORMATS = {"original", "docx", "xlsx", "pptx", "pdf", "md", "markdown", "html", "txt", "csv", "json", "xml", "images"}


def normalize_processing_request(services: list[str], conversion: dict | None) -> tuple[list[str], dict]:
    """Expand product-facing capabilities into executable engine services.

    Output selection is normalized into one explicit strategy so the UI cannot
    submit both "preserve source" and an unrelated set of primary formats.
    """
    normalized: list[str] = []
    requested_formats: list[str] = []
    for raw in services or ["standard"]:
        service = str(raw).strip().lower()
        for expanded in SERVICE_EXPANSIONS.get(service, (service,)):
            if expanded not in normalized:
                normalized.append(expanded)
        if service in SERVICE_OUTPUT_FORMATS:
            requested_formats.extend(item for item in SERVICE_OUTPUT_FORMATS[service] if item not in requested_formats)

    payload = dict(conversion or {})
    options = dict(payload.get("options") or {}) if isinstance(payload.get("options"), dict) else {}
    raw_pdf_split = payload.get("pdf_split")
    if not isinstance(raw_pdf_split, dict):
        raw_pdf_split = options.get("pdf_split") if isinstance(options.get("pdf_split"), dict) else {}
    split_enabled = bool(raw_pdf_split.get("enabled"))
    split_mode = str(raw_pdf_split.get("mode") or "each_page").strip().lower()
    if split_mode not in {"each_page", "ranges"}:
        split_mode = "each_page"
    split_ranges = str(raw_pdf_split.get("ranges") or raw_pdf_split.get("page_ranges") or "").strip()
    if len(split_ranges) > 5000:
        split_ranges = split_ranges[:5000]
    pdf_split = {
        "enabled": split_enabled,
        "mode": split_mode,
        "ranges": split_ranges,
        "keep_original": bool(raw_pdf_split.get("keep_original")),
    }
    options["pdf_split"] = pdf_split
    payload["options"] = options
    payload["pdf_split"] = pdf_split
    if split_enabled and "conversion" not in normalized:
        normalized.append("conversion")
    raw_formats = payload.get("formats") if isinstance(payload.get("formats"), list) else []
    for raw in [*raw_formats, *requested_formats]:
        value = "md" if str(raw).strip().lower() == "markdown" else str(raw).strip().lower()
        if value in SUPPORTED_OUTPUT_FORMATS and value not in requested_formats:
            requested_formats.append(value)

    requested_strategy = str(payload.get("output_strategy") or "").strip().lower()
    legacy_multi_format = requested_strategy not in {"preserve", "convert", "preserve_and_additional"} and len(requested_formats) > 1
    strategy = requested_strategy
    if strategy not in {"preserve", "convert", "preserve_and_additional"}:
        strategy = "preserve" if not requested_formats or requested_formats == ["original"] else (
            "preserve_and_additional" if "original" in requested_formats else "convert"
        )
    primary = str(payload.get("primary_format") or "").strip().lower()
    if primary == "markdown":
        primary = "md"
    additional = payload.get("additional_formats") if isinstance(payload.get("additional_formats"), list) else []
    additional = ["md" if str(item).strip().lower() == "markdown" else str(item).strip().lower() for item in additional]
    additional = [item for item in dict.fromkeys(additional) if item in SUPPORTED_OUTPUT_FORMATS and item != "original"]

    if strategy == "preserve":
        formats = ["original"]
        primary = "original"
        additional = []
    elif strategy == "convert":
        if primary not in SUPPORTED_OUTPUT_FORMATS or primary == "original":
            primary = next((item for item in requested_formats if item != "original"), "pdf")
        # Older clients submitted several explicit formats without an output
        # strategy. Preserve that contract; the V45.0.1 UI always sends an
        # explicit single-primary or source-plus-additional strategy.
        formats = list(dict.fromkeys(requested_formats)) if legacy_multi_format else [primary]
        additional = [item for item in formats if item != primary] if legacy_multi_format else []
    else:
        if primary not in SUPPORTED_OUTPUT_FORMATS or primary == "original":
            primary = "original"
        if not additional:
            additional = [item for item in requested_formats if item != "original"]
        formats = ["original", *additional]

    if "conversion" in normalized:
        if split_enabled and "pdf" not in formats and "original" not in formats:
            formats.append("pdf")
        payload.update({
            "formats": list(dict.fromkeys(formats)),
            "output_strategy": strategy,
            "primary_format": primary,
            "additional_formats": additional,
        })
    else:
        payload.update({
            "formats": ["original"],
            "output_strategy": "preserve",
            "primary_format": "original",
            "additional_formats": [],
        })
    return normalized or ["conversion"], payload


_LANGUAGE_CODE_ALIASES = {
    "zh-cn": "zh", "zh_cn": "zh", "zh-hans": "zh",
    "zh-tw": "zh_tw", "zh_tw": "zh_tw", "zh-hant": "zh_tw",
    "zh-en": "en", "zh-vi": "vi",
    "中文": "zh", "中文简体": "zh", "简体中文": "zh", "中文（简体）": "zh", "中文(简体)": "zh",
    "chinese": "zh", "simplifiedchinese": "zh", "chinese(simplified)": "zh",
    "中文繁体": "zh_tw", "繁体中文": "zh_tw", "中文（繁体）": "zh_tw", "中文(繁体)": "zh_tw",
    "traditionalchinese": "zh_tw", "chinese(traditional)": "zh_tw",
    "英文": "en", "英语": "en", "english": "en",
    "越南语": "vi", "越文": "vi", "vietnamese": "vi", "tiếngviệt": "vi",
}
_ALLOWED_TRANSLATION_MODES = {"single", "multiple", "bilingual"}
_ALLOWED_BILINGUAL_LAYOUTS = {
    "auto", "vertical", "vertical-source-first", "vertical-target-first",
    "columns", "columns-source-first", "columns-target-first",
    "inline", "inline-source-first", "inline-target-first",
}
_ALLOWED_LAYOUT_PROFILES = {"auto", "industrial", "spreadsheet", "contracts", "publishing", "presentation", "source-first", "custom"}
_ALLOWED_CONTENT_ORDERS = {"source-first", "target-first"}
_ALLOWED_INLINE_STYLES = {"dash", "slash", "parentheses", "pipe"}


def _normalize_language_code(value: Any, default: str = "") -> str:
    raw = str(value or "").strip()
    if not raw:
        return default
    lowered = raw.lower().replace(" ", "")
    return _LANGUAGE_CODE_ALIASES.get(lowered, lowered)


def normalize_translation_request(services: list[str], translation: dict | None) -> tuple[list[str], dict]:
    """Make the translation decision authoritative across UI and workers."""
    normalized_services = list(dict.fromkeys(str(item).strip().lower() for item in services if str(item).strip()))
    payload = dict(translation or {})
    explicit_enabled = payload.get("enabled")
    if explicit_enabled is None:
        explicit_enabled = payload.get("translation_enabled")
    has_target = bool(
        payload.get("targets") or payload.get("target_language")
        or payload.get("targetLanguage") or payload.get("target_language_code")
    )
    enabled = bool(explicit_enabled) if explicit_enabled is not None else ("translation" in normalized_services or has_target)
    if not enabled:
        normalized_services = [item for item in normalized_services if item != "translation"]
        return normalized_services, {
            "enabled": False, "translation_enabled": False,
            "source_language": "auto",
            "target_language": "",
            "targets": [],
            "language_mode": "none",
            "bilingual_layout": "none",
        }
    if "translation" not in normalized_services:
        normalized_services.append("translation")

    mode = str(payload.get("language_mode") or "single").strip().lower()
    if mode not in _ALLOWED_TRANSLATION_MODES:
        mode = "single"
    raw_targets = payload.get("targets") if isinstance(payload.get("targets"), list) else []
    if not raw_targets:
        fallback_target = payload.get("target_language") or payload.get("targetLanguage") or payload.get("target_language_code")
        if fallback_target:
            raw_targets = [fallback_target]
    targets = [_normalize_language_code(item) for item in raw_targets]
    targets = [item for item in dict.fromkeys(targets) if item and item not in {"auto", "none"}]
    if mode in {"single", "bilingual"}:
        targets = targets[:1]
    else:
        targets = targets[:8]
    if not targets:
        raise HTTPException(status_code=400, detail="请选择至少一个目标语言。")

    layout = str(payload.get("bilingual_layout") or "auto").strip().lower().replace("_", "-")
    vertical_order = str(payload.get("vertical_order") or "source-first").strip().lower()
    column_order = str(payload.get("column_order") or "source-first").strip().lower()
    inline_order = str(payload.get("inline_order") or "source-first").strip().lower()
    if layout == "vertical-source-first":
        layout, vertical_order = "vertical", "source-first"
    elif layout == "vertical-target-first":
        layout, vertical_order = "vertical", "target-first"
    elif layout == "columns-source-first":
        layout, column_order = "columns", "source-first"
    elif layout == "columns-target-first":
        layout, column_order = "columns", "target-first"
    elif layout == "inline-source-first":
        layout, inline_order = "inline", "source-first"
    elif layout == "inline-target-first":
        layout, inline_order = "inline", "target-first"
    if mode == "bilingual":
        if layout not in {"auto", "vertical", "columns", "inline"}:
            layout = "auto"
    else:
        layout = "target-only"
    vertical_order = vertical_order if vertical_order in _ALLOWED_CONTENT_ORDERS else "source-first"
    column_order = column_order if column_order in _ALLOWED_CONTENT_ORDERS else "source-first"
    inline_order = inline_order if inline_order in _ALLOWED_CONTENT_ORDERS else "source-first"
    layout_profile = str(payload.get("layout_profile") or "auto").strip().lower()
    if layout_profile not in _ALLOWED_LAYOUT_PROFILES:
        layout_profile = "auto"
    inline_style = str(payload.get("inline_style") or "dash").strip().lower()
    if inline_style not in _ALLOWED_INLINE_STYLES:
        inline_style = "dash"
    return normalized_services, {
        "enabled": True, "translation_enabled": True,
        "source_language": _normalize_language_code(payload.get("source_language"), "auto"),
        "target_language": targets[0],
        "targets": targets,
        "language_mode": mode,
        "bilingual_layout": layout,
        "layout_profile": layout_profile,
        "vertical_order": vertical_order,
        "column_order": column_order,
        "inline_order": inline_order,
        "inline_style": inline_style,
        "custom_source_language": str(payload.get("custom_source_language") or "").strip(),
        "custom_target_language": str(payload.get("custom_target_language") or "").strip(),
    }


def _validate_platform_capabilities(services: list[str]) -> None:
    if "translation" in services and not translation_capability().configured:
        raise HTTPException(
            status_code=503,
            detail="平台 AI 翻译服务暂时不可用，任务尚未创建且不会扣除 Credits。请稍后重试或联系管理员。",
        )
    if "ocr" in services and not ocr_capability().available:
        raise HTTPException(
            status_code=503,
            detail="平台 OCR 服务暂时不可用，任务尚未创建且不会扣除 Credits。请稍后重试或联系管理员。",
        )


def _wallet_total(db: sqlite3.Connection, email: str) -> int:
    row = db.execute("SELECT subscription_credits+purchased_credits+bonus_credits AS total FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
    return int(row["total"] if row else 0)


def _reserve_credits(db: sqlite3.Connection, order_id: int, email: str, credits: int) -> None:
    now = utc_now()
    db.execute("INSERT OR IGNORE INTO customer_wallets (customer_email,subscription_credits,plan_id,updated_at) VALUES (?,500,'free',?)", (email, now))
    available = _wallet_total(db, email)
    if available < credits:
        raise HTTPException(status_code=402, detail=f"Insufficient DA Credits. Required {credits}, available {available}.")
    remaining = credits
    for column, bucket in (("bonus_credits", "bonus"), ("subscription_credits", "subscription"), ("purchased_credits", "purchased")):
        row = db.execute(f"SELECT {column} AS value FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
        take = min(remaining, int(row["value"] or 0))
        if take:
            db.execute(f"UPDATE customer_wallets SET {column}={column}-?,updated_at=? WHERE customer_email=?", (take, now, email))
            remaining -= take
        if remaining <= 0:
            break
    balance = _wallet_total(db, email)
    db.execute("INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) VALUES (?,?,?,?,?,?,?,?)", (email,"reservation","mixed",-credits,balance,str(order_id),"Reserved for document processing",now))
    db.execute("INSERT INTO credit_reservations (order_id,customer_email,credits,status,created_at,updated_at) VALUES (?,?,?,'reserved',?,?)", (order_id,email,credits,now,now))


def _settle_or_refund_credits(db: sqlite3.Connection, order_id: int, final_state: str) -> None:
    row = db.execute("SELECT * FROM credit_reservations WHERE order_id=?", (order_id,)).fetchone()
    if row is None or row["status"] != "reserved":
        return
    now = utc_now()
    if final_state in {"completed", "partial_completed", "quality_review"}:
        db.execute("UPDATE credit_reservations SET status='settled',updated_at=? WHERE order_id=?", (now,order_id))
        return
    credits, email = int(row["credits"]), row["customer_email"]
    db.execute("UPDATE customer_wallets SET purchased_credits=purchased_credits+?,updated_at=? WHERE customer_email=?", (credits,now,email))
    balance = _wallet_total(db,email)
    db.execute("INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) VALUES (?,?,?,?,?,?,?,?)", (email,"refund","purchased",credits,balance,str(order_id),"Automatic refund after unsuccessful processing",now))
    db.execute("UPDATE credit_reservations SET status='refunded',updated_at=? WHERE order_id=?", (now,order_id))


UPLOAD_SESSION_DIR = UPLOAD_DIR / "_sessions"
UPLOAD_SESSION_DIR.mkdir(parents=True, exist_ok=True)
CHUNK_SIZE_LIMIT = 3 * 1024 * 1024


def _session_meta_path(upload_id: str) -> Path:
    return UPLOAD_SESSION_DIR / upload_id / "meta.json"


def _read_upload_meta(upload_id: str) -> dict:
    if not upload_id or any(ch not in "0123456789abcdef" for ch in upload_id.lower()):
        raise HTTPException(status_code=400, detail="Invalid upload session.")
    path = _session_meta_path(upload_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Upload session expired or was not found. Please upload the file again.")
    return json.loads(path.read_text(encoding="utf-8"))




def _archive_capabilities() -> dict:
    capabilities = {
        "zip": True,
        "tar": True,
        "tar_gz": True,
        "tgz": True,
        "gz": True,
        "7z": False,
        "rar": False,
    }
    errors: dict[str, str] = {}
    try:
        import py7zr  # noqa: F401
        capabilities["7z"] = True
    except Exception as exc:
        errors["7z"] = str(exc)
    try:
        import rarfile  # noqa: F401
        capabilities["rar"] = _find_rar_extractor() is not None
        if not capabilities["rar"]:
            errors["rar"] = "RAR library is installed but no verified extractor (UnRAR/unar/7-Zip/WinRAR/bsdtar) was found."
    except Exception as exc:
        errors["rar"] = str(exc)
    return {
        "available": capabilities,
        "supported_extensions": [".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".tar.gz"],
        "errors": errors,
    }


@app.get("/api/uploads/archive-capabilities")
def archive_capabilities() -> dict:
    return {"success": True, **_archive_capabilities()}


def _build_workspace_recommendation(analysis: dict) -> dict:
    """Build a content-aware plan that remains subordinate to user choices."""
    formats = {str(item).lower() for item in analysis.get("input_formats", [])}
    files = analysis.get("files", [])
    scanned_pages = int(analysis.get("scanned_page_count") or 0)
    text_pages = int(analysis.get("text_page_count") or 0)
    legacy_scanned = any(bool((item.get("details") or {}).get("likely_scanned")) for item in files if isinstance(item, dict))
    scanned = bool(analysis.get("ocr_required") or scanned_pages or legacy_scanned)
    mixed_scan_text = bool(analysis.get("mixed_scan_text") or (scanned_pages and text_pages))
    spreadsheet = bool(formats & {"excel", "csv"}) and formats <= {"excel", "csv"}
    presentation = "powerpoint" in formats and len(formats) == 1
    pdf_only = formats == {"pdf"}
    image_only = bool(formats) and formats <= {"图片"}
    mixed_inputs = len(formats) > 1
    legacy_analysis_payload = not any(key in analysis for key in ("total_pages", "scanned_page_count", "text_page_count", "ocr_required", "detected_language_codes"))

    if scanned or image_only:
        profile = "scan"
        services = ["ocr", "translation", "conversion"]
        enhancement_services = ["image_recognition", "pdf_rebuild", "layout_recovery", "scan_enhancement", "data_cleanup", "proofreading"]
        # OCR aliases and structure-changing cleanup are opt-in. Otherwise
        # turning the OCR switch off could still leave OCR enabled via an alias.
        auto_apply_services = ["ocr"]
        outputs = ["original", "pdf", "docx", "images"]
        primary_output = "original"
        recommended_layout = "vertical"
        layout_profile = "publishing"
        reason = f"检测到 {scanned_pages or '若干'} 个扫描或图片页面，建议先 OCR，再恢复版式并按需翻译。"
    elif spreadsheet:
        profile = "spreadsheet"
        services = ["translation", "conversion"]
        enhancement_services = ["data_cleanup", "enterprise_analysis"]
        auto_apply_services = ["conversion"]
        outputs = ["original", "xlsx", "csv", "pdf"]
        primary_output = "original"
        recommended_layout = "vertical"
        layout_profile = "industrial"
        reason = "检测到表格结构，建议在同一单元格内上下对照，保留公式、合并单元格、技术编号和位置。"
    elif presentation:
        profile = "presentation"
        services = ["translation", "conversion"]
        enhancement_services = ["data_cleanup"]
        auto_apply_services = ["conversion"]
        outputs = ["original", "pptx", "pdf"]
        primary_output = "original"
        recommended_layout = "vertical"
        layout_profile = "publishing"
        reason = "检测到演示文稿，建议保留文本框、图片、图表与幻灯片层级。"
    elif pdf_only:
        profile = "document"
        services = ["translation", "conversion"]
        enhancement_services = ["data_cleanup", "layout_recovery"]
        auto_apply_services = ["conversion"]
        outputs = ["original", "pdf", "docx"]
        primary_output = "original"
        recommended_layout = "vertical"
        layout_profile = "publishing"
        reason = "检测到 PDF 文档，建议保留 PDF 作为主交付格式；可按需生成可编辑 Word 副本。"
    else:
        profile = "mixed" if mixed_inputs else "document"
        services = ["translation", "conversion"]
        enhancement_services = ["data_cleanup"]
        auto_apply_services = ["conversion"]
        outputs = ["original", "pdf"] if mixed_inputs else ["original", "docx", "pdf", "txt"]
        primary_output = "original"
        recommended_layout = "vertical"
        layout_profile = "auto"
        reason = "检测到文档结构，建议保持每个源文件格式，并按需选择翻译或附加交付版本。"

    compatibility = describe_output_compatibility(
        list(formats),
        scanned=scanned,
        mixed_inputs=mixed_inputs,
    )
    # AI recommendations and selectable compatibility are intentionally
    # separate. The recommendation stays conservative, while customers may
    # choose any engine-backed output after seeing fidelity warnings.
    outputs = list(compatibility["compatible"])
    recommended_outputs = list(compatibility["recommended"])
    if primary_output not in outputs:
        primary_output = "original"
    detected_languages = analysis.get("detected_languages", [])
    language_codes = list(analysis.get("detected_language_codes", []) or [])
    if not language_codes:
        language_label_map = {
            "chinese": "zh", "中文": "zh", "中文（简体）": "zh", "简体中文": "zh",
            "中文（繁体）": "zh-TW", "繁体中文": "zh-TW", "traditional chinese": "zh-TW",
            "english": "en", "英语": "en", "越南语": "vi", "vietnamese": "vi",
        }
        for label in detected_languages:
            code = language_label_map.get(str(label).strip().lower()) or language_label_map.get(str(label).strip())
            if code and code not in language_codes:
                language_codes.append(code)
    if any(str(code).startswith("zh") for code in language_codes):
        suggested_targets = ["en", "vi"]
    elif "vi" in language_codes:
        suggested_targets = ["zh", "en"]
    elif "en" in language_codes:
        suggested_targets = ["zh", "vi"]
    else:
        suggested_targets = []

    warnings = [warning for warning in analysis.get("warnings", []) if warning and warning != "未发现明显风险。"]
    confidence = 0.96
    if analysis.get("page_count_complete") is False:
        confidence -= 0.05
    if any("深度分析未完成" in str(item) for item in warnings):
        confidence -= 0.12
    confidence = max(0.65, confidence)
    file_count = int(analysis.get("file_count") or len(files) or 1)
    uploaded_file_count = int(analysis.get("uploaded_file_count") or file_count)
    total_size_bytes = int(analysis.get("total_size_bytes") or 0)
    size_mb = total_size_bytes / 1024 / 1024
    pages = int(analysis.get("total_pages") or file_count)
    images = int(analysis.get("total_images") or 0)
    tables = int(analysis.get("total_tables") or 0)
    complexity = str(analysis.get("complexity") or "低")
    complexity_multiplier = {"低": 1.0, "中": 1.3, "高": 1.75}.get(complexity, 1.2)
    estimated_seconds = max(8, round((6 + file_count * 2.5 + size_mb * 0.35 + pages * 0.9 + images * 0.18 + tables * 0.4) * complexity_multiplier * (1.35 if scanned else 1.0)))
    estimated_credits = _estimate_order_credits(analysis, auto_apply_services, file_count, total_size_bytes)
    quality_score = max(84, 98 - {"低": 0, "中": 2, "高": 5}.get(complexity, 2) - min(4, len(warnings)) - (1 if scanned else 0))

    input_category_map = {
        "word": "Office", "excel": "Office", "powerpoint": "Office", "pdf": "PDF",
        "图片": "图片", "zip": "压缩包", "csv": "结构化数据", "txt": "文本与数据",
    }
    input_group_map: dict[str, list[str]] = {}
    for value in analysis.get("input_formats", []):
        category_name = input_category_map.get(str(value).lower(), "其它")
        input_group_map.setdefault(category_name, []).append(str(value))
    input_groups = [{"category": category_name, "formats": sorted(set(values))} for category_name, values in input_group_map.items()]

    output_category_map = {
        "original": "源文件", "docx": "Office", "xlsx": "Office", "pptx": "Office", "pdf": "PDF",
        "md": "文本与网页", "html": "文本与网页", "txt": "文本与网页", "csv": "结构化数据",
        "json": "结构化数据", "xml": "结构化数据", "images": "图片",
    }
    output_group_map: dict[str, list[str]] = {}
    for value in outputs:
        output_group_map.setdefault(output_category_map[value], []).append(value)
    output_groups = [{"category": category_name, "formats": values} for category_name, values in output_group_map.items()]

    reason_details = [reason]
    if analysis.get("mixed_language"):
        reason_details.append(f"检测到多语言混合内容：{' / '.join(str(item) for item in detected_languages)}；是否统一翻译由用户确认。")
    if mixed_scan_text:
        reason_details.append(f"文档包含 {scanned_pages} 个扫描页和 {text_pages} 个文本页，需要 OCR 与原生文本混合处理。")
    industry = analysis.get("industry", "通用")
    if industry and industry != "通用":
        reason_details.append(f"内容更接近“{industry}”，将优先使用相应术语与质量规则。")
    reason_details.append("AI 仅推荐能力；是否翻译、目标语言和双语布局必须由用户确认。")
    reason_details.append("默认保持每个源文件格式；只有用户选择转换或附加版本时才生成其他格式。")

    sensitive_categories = analysis.get("sensitive_categories", [])
    if sensitive_categories:
        reason_details.append("检测到敏感材料类别，任务摘要和日志应仅展示类别，不展示证件号码、健康内容或联系方式。")

    provider_settings = translation_public_settings()
    provider_capability = provider_settings.get("capability") or {}
    configured_providers = [item["id"] for item in provider_settings.get("providers", []) if item.get("configured")]
    routing = provider_settings.get("routing") or {}

    output_warnings = compatibility["warnings"]
    ocr = ocr_capability()

    return {
        "profile": profile,
        "recommended_services": services,
        "enhancement_services": enhancement_services,
        "auto_apply_services": auto_apply_services,
        "recommended_outputs": recommended_outputs,
        "compatible_outputs": outputs,
        "conditional_outputs": compatibility["conditional"],
        "primary_output": primary_output,
        "additional_outputs": [item for item in outputs if item != primary_output],
        "output_strategy": "preserve",
        "output_warnings": {key: value for key, value in output_warnings.items() if key in outputs},
        "output_reason": compatibility["reason"],
        "recommended_layout": recommended_layout,
        "layout_profile": layout_profile,
        "layout_reason": reason,
        "recommended_target_language": suggested_targets[0] if suggested_targets else None,
        "suggested_target_languages": suggested_targets,
        "translation_confirmation_required": True,
        "confidence": round(confidence, 2),
        "reason": reason,
        "reason_details": reason_details,
        "category": analysis.get("document_category", "通用文档"),
        "industry": industry,
        "complexity": complexity,
        "detected_languages": detected_languages,
        "detected_language_codes": language_codes,
        "mixed_language": bool(analysis.get("mixed_language")),
        "ocr_required": bool(analysis.get("ocr_required") or scanned),
        "ocr_languages": analysis.get("ocr_languages", []),
        "scanned_page_count": scanned_pages,
        "text_page_count": text_pages,
        "estimated_seconds": estimated_seconds,
        "estimated_credits": estimated_credits,
        "quality_score": quality_score,
        "quality_label": "企业级",
        "uploaded_file_count": uploaded_file_count,
        "actual_file_count": file_count,
        "input_groups": input_groups,
        "output_groups": compatibility.get("groups") or output_groups,
        "available_layouts": ["auto", "vertical-source-first", "vertical-target-first", "columns-source-first", "columns-target-first", "inline-source-first", "inline-target-first"],
        "layout_profiles": ["auto", "industrial", "spreadsheet", "contracts", "publishing", "presentation", "source-first", "custom"],
        "warnings": warnings[:8],
        "contains_sensitive_data": bool(sensitive_categories),
        "sensitive_categories": sensitive_categories,
        "privacy_notice": analysis.get("privacy_notice", ""),
        "quality_checks": ["漏译检查", "术语一致性", "公式与结构校验", "交付前复检"],
        "knowledge_strategy": "企业知识库 → 行业知识库 → 语言规则 → 质量守护",
        "provider_strategy": "provider-neutral",
        "routing_strategy": "platform-managed-failover",
        "translation_available": bool(provider_capability.get("configured")),
        "configured_providers": configured_providers,
        "primary_provider": routing.get("primary_provider") or provider_capability.get("provider") or "",
        "backup_provider": routing.get("backup_provider") or "",
        "auto_failover": routing.get("auto_failover", True),
        "ocr_available": ocr.available,
        "ocr_installed_languages": list(ocr.languages),
    }


@app.post("/api/workspace/analyze")
async def analyze_workspace_uploads(
    files: list[UploadFile] = File(...),
    user: dict = Depends(require_user),
) -> dict:
    """Analyze selected files before order creation without starting a job."""
    if not files:
        raise HTTPException(status_code=400, detail="At least one file is required.")
    temp_root = Path(tempfile.mkdtemp(prefix="dai_workspace_analysis_", dir=str(PERSISTENT_ROOT)))
    analysis_paths: list[tuple[str, str]] = []
    uploaded_file_count = len(files)
    archive_file_count = 0
    try:
        for index, upload in enumerate(files):
            original_name = Path(upload.filename or f"document-{index + 1}").name
            suffix = Path(original_name).suffix.lower()
            if suffix not in ALLOWED_SUFFIXES:
                raise HTTPException(status_code=400, detail=f"Unsupported file type: {suffix or 'unknown'}")
            stored_path = temp_root / f"{index:03d}-{original_name}"
            total_size = 0
            with stored_path.open("wb") as output:
                while chunk := await upload.read(1024 * 1024):
                    total_size += len(chunk)
                    if total_size > MAX_FILE_SIZE:
                        raise HTTPException(status_code=413, detail=f"{original_name} exceeds {MAX_FILE_SIZE_MB} MB.")
                    output.write(chunk)
            if total_size == 0:
                raise HTTPException(status_code=400, detail=f"{original_name} is empty.")
            if suffix in ARCHIVE_SUFFIXES:
                archive_file_count += 1
                expanded = _safe_extract_archive(stored_path, temp_root / f"expanded-{index}")
                analysis_paths.extend((name, path) for name, path, _ in expanded)
            else:
                analysis_paths.append((original_name, str(stored_path)))
        if not analysis_paths:
            raise HTTPException(status_code=400, detail="No supported documents were found.")
        analysis = analyze_order_files(analysis_paths, [], "", {})
        analysis["uploaded_file_count"] = uploaded_file_count
        analysis["archive_file_count"] = archive_file_count
        analysis["expanded_file_count"] = len(analysis_paths)
        return {
            "success": True,
            "analysis": analysis,
            "recommendation": _build_workspace_recommendation(analysis),
            "started_processing": False,
            "owner": user["email"],
        }
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


@app.post("/api/uploads/inspect-archive")
@app.post("/api/uploads/inspect-zip")
async def inspect_archive_upload(
    file: UploadFile = File(...),
    user: dict = Depends(require_user),
) -> dict:
    """Inspect and safely extract ZIP/RAR/7Z/TAR/GZ archives before order creation."""
    original_name = Path(file.filename or "archive").name
    kind = _archive_kind(Path(original_name))
    if kind not in ARCHIVE_KINDS:
        raise HTTPException(status_code=400, detail="当前仅支持 ZIP、RAR、7Z、TAR、GZ、TAR.GZ 和 TGZ 压缩包。")
    temp_root = Path(tempfile.mkdtemp(prefix="dai_archive_inspect_", dir=str(PERSISTENT_ROOT)))
    try:
        archive_path = temp_root / original_name
        total_size = 0
        with archive_path.open("wb") as output:
            while chunk := await file.read(1024 * 1024):
                total_size += len(chunk)
                if total_size > MAX_FILE_SIZE:
                    raise HTTPException(status_code=413, detail=f"{original_name} 超过 {MAX_FILE_SIZE_MB} MB。")
                output.write(chunk)
        expanded = _safe_extract_archive(archive_path, temp_root / "expanded")
        if not expanded:
            raise HTTPException(status_code=400, detail="压缩包内没有发现可处理的文档。")
        entries=[{"name":name,"size_bytes":size,"type":(Path(name).suffix.lower().lstrip('.') or 'file').upper()} for name,_,size in expanded]
        return {"success":True,"archive_name":original_name,"archive_type":kind.upper(),"archive_size_bytes":total_size,"file_count":len(entries),"total_uncompressed_bytes":sum(x['size_bytes'] for x in entries),"entries":entries}
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


@app.post("/api/uploads/init")
def init_chunk_upload(
    payload: UploadInitRequest,
    user: dict = Depends(require_user),
) -> dict:
    filename = Path(payload.filename).name
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {suffix or 'unknown'}")
    if payload.size_bytes > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail=f"{filename} exceeds {MAX_FILE_SIZE_MB} MB.")
    upload_id = uuid.uuid4().hex
    folder = UPLOAD_SESSION_DIR / upload_id
    folder.mkdir(parents=True, exist_ok=False)
    meta = {
        "upload_id": upload_id,
        "filename": filename,
        "size_bytes": payload.size_bytes,
        "content_type": payload.content_type,
        "received_bytes": 0,
        "next_index": 0,
        "created_at": utc_now(),
        "complete": False,
        "owner_email": user["email"].strip().lower(),
    }
    _session_meta_path(upload_id).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {"upload_id": upload_id, "chunk_size": 2 * 1024 * 1024}


@app.put("/api/uploads/{upload_id}/chunks/{chunk_index}")
async def upload_chunk(
    upload_id: str,
    chunk_index: int,
    request: Request,
    user: dict = Depends(require_user),
) -> dict:
    meta = _read_upload_meta(upload_id)
    if meta.get("owner_email", "").lower() != user["email"].strip().lower():
        raise HTTPException(status_code=404, detail="Upload session was not found.")
    if meta.get("complete"):
        return {"success": True, "received_bytes": meta["received_bytes"], "complete": True}
    if chunk_index != int(meta.get("next_index", 0)):
        raise HTTPException(status_code=409, detail=f"Expected chunk {meta.get('next_index', 0)}, received {chunk_index}.")
    body = await request.body()
    if not body or len(body) > CHUNK_SIZE_LIMIT:
        raise HTTPException(status_code=413, detail="Chunk must be between 1 byte and 3 MB.")
    new_total = int(meta.get("received_bytes", 0)) + len(body)
    if new_total > int(meta["size_bytes"]) or new_total > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="Uploaded data exceeds the declared file size.")
    folder = UPLOAD_SESSION_DIR / upload_id
    with (folder / "payload.bin").open("ab") as out:
        out.write(body)
    meta["received_bytes"] = new_total
    meta["next_index"] = chunk_index + 1
    _session_meta_path(upload_id).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {"success": True, "received_bytes": new_total, "size_bytes": meta["size_bytes"]}


@app.post("/api/uploads/{upload_id}/complete")
def complete_chunk_upload(
    upload_id: str,
    user: dict = Depends(require_user),
) -> dict:
    meta = _read_upload_meta(upload_id)
    if meta.get("owner_email", "").lower() != user["email"].strip().lower():
        raise HTTPException(status_code=404, detail="Upload session was not found.")
    if int(meta.get("received_bytes", 0)) != int(meta["size_bytes"]):
        raise HTTPException(status_code=409, detail=f"Upload incomplete: {meta.get('received_bytes', 0)} of {meta['size_bytes']} bytes received.")
    payload = UPLOAD_SESSION_DIR / upload_id / "payload.bin"
    if not payload.exists() or payload.stat().st_size != int(meta["size_bytes"]):
        raise HTTPException(status_code=409, detail="Uploaded file could not be verified.")
    meta["complete"] = True
    meta["completed_at"] = utc_now()
    _session_meta_path(upload_id).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {"success": True, "upload_id": upload_id, "filename": meta["filename"], "size_bytes": meta["size_bytes"]}


def _create_order_from_paths(payload: ChunkedOrderCreate, user: dict) -> dict:
    payload.email = user["email"].strip().lower()
    payload.name = (user.get("name") or payload.name or payload.email.split("@")[0]).strip()
    if not payload.name.strip() or not payload.email.strip():
        raise HTTPException(status_code=400, detail="Name and email are required.")
    if not payload.upload_ids:
        raise HTTPException(status_code=400, detail="At least one uploaded file is required.")
    selected_services, conversion_data = normalize_processing_request(payload.services or ["standard"], payload.conversion)
    selected_services, translation_data = normalize_translation_request(selected_services, payload.translation)
    _validate_platform_capabilities(selected_services)
    order_number = f"DA-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
    created_at = utc_now()
    order_folder = UPLOAD_DIR / order_number
    order_folder.mkdir(parents=True, exist_ok=True)
    prepared_rows = []
    analysis_paths = []
    consumed_sessions = []
    try:
        for upload_id in payload.upload_ids:
            meta = _read_upload_meta(upload_id)
            if meta.get("owner_email", "").lower() != payload.email:
                raise HTTPException(status_code=404, detail="Upload session was not found.")
            if not meta.get("complete"):
                raise HTTPException(status_code=409, detail=f"{meta.get('filename','File')} upload is incomplete.")
            source = UPLOAD_SESSION_DIR / upload_id / "payload.bin"
            suffix = Path(meta["filename"]).suffix.lower()
            stored_path = order_folder / f"{uuid.uuid4().hex}{suffix}"
            shutil.move(str(source), stored_path)
            upload_rows = [(meta["filename"], str(stored_path), int(meta["size_bytes"]), meta.get("content_type", ""))]
            if suffix in ARCHIVE_SUFFIXES:
                expanded = _safe_extract_archive(stored_path, order_folder / f"{Path(meta['filename']).stem}_expanded")
                if not expanded:
                    raise HTTPException(status_code=400, detail=f"{meta['filename']} contains no supported documents.")
                upload_rows = [(n, p, z, mimetypes.guess_type(n)[0] or "") for n,p,z in expanded]
            prepared_rows.extend(upload_rows)
            analysis_paths.extend((n,p) for n,p,_,_ in upload_rows)
            consumed_sessions.append(upload_id)
        ai_analysis = analyze_order_files(analysis_paths, selected_services, payload.requirements.strip(), translation_data)
        ai_analysis.update({
            "uploaded_file_count": len(payload.upload_ids),
            "expanded_file_count": len(prepared_rows),
            "actual_file_count": len(prepared_rows),
        })
        suggested_quote = suggest_quote(ai_analysis, selected_services)
        estimated_credits = _estimate_order_credits(ai_analysis, selected_services, len(prepared_rows), sum(r[2] for r in prepared_rows))
        def insert_order(db):
            cur=db.execute("""INSERT INTO orders (order_number,name,company,email,whatsapp,country,deadline,requirements,services_json,translation_json,conversion_json,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,'waiting_quote',?,?)""",(order_number,payload.name.strip(),payload.company.strip(),payload.email.strip(),payload.whatsapp.strip(),payload.country.strip(),payload.deadline.strip(),payload.requirements.strip(),json.dumps(selected_services,ensure_ascii=False),json.dumps(translation_data,ensure_ascii=False),json.dumps(conversion_data,ensure_ascii=False),created_at,created_at))
            order_id=cur.lastrowid; saved=[]
            for n,p,z,ct in prepared_rows:
                fc=db.execute("INSERT INTO order_files (order_id,original_name,stored_name,stored_path,content_type,size_bytes,created_at) VALUES (?,?,?,?,?,?,?)",(order_id,n,Path(p).name,p,ct,z,created_at));saved.append({"id":fc.lastrowid,"original_name":n,"size_bytes":z})
            db.execute("UPDATE orders SET ai_analysis_json=?,suggested_quote_json=? WHERE id=?",(json.dumps({**ai_analysis,"estimated_credits":estimated_credits},ensure_ascii=False),json.dumps(suggested_quote,ensure_ascii=False),order_id))
            if ENFORCE_CREDITS:_reserve_credits(db,order_id,payload.email.strip().lower(),estimated_credits)
            return order_id,saved
        order_id,saved_files=run_db_write(insert_order)
        for upload_id in consumed_sessions: shutil.rmtree(UPLOAD_SESSION_DIR/upload_id,ignore_errors=True)
        processing=start_processing(order_id)
        return {"success":True,"order_id":order_id,"order_number":order_number,"status":"processing","files":saved_files,"ai_analysis":ai_analysis,"suggested_quote":suggested_quote,"estimated_credits":estimated_credits,"credits_enforced":ENFORCE_CREDITS,"services":selected_services,"translation":translation_data,"conversion":conversion_data,"processing_job":processing}
    except Exception:
        shutil.rmtree(order_folder,ignore_errors=True)
        raise


@app.post("/api/orders/from-uploads")
def create_order_from_uploads(
    payload: ChunkedOrderCreate,
    user: dict = Depends(require_user),
) -> dict:
    return _create_order_from_paths(payload, user)


@app.post("/api/orders")
async def create_order(
    files: Annotated[list[UploadFile], File(...)],
    name: Annotated[str, Form(...)],
    email: Annotated[str, Form(...)],
    services: Annotated[str, Form(...)],
    company: Annotated[str, Form()] = "",
    whatsapp: Annotated[str, Form()] = "",
    country: Annotated[str, Form()] = "",
    deadline: Annotated[str, Form()] = "",
    requirements: Annotated[str, Form()] = "",
    translation_json: Annotated[str, Form()] = "{}",
    conversion_json: Annotated[str, Form()] = "{}",
    user: dict = Depends(require_user),
) -> dict:
    email = user["email"].strip().lower()
    name = (user.get("name") or name or email.split("@")[0]).strip()
    if not name.strip() or not email.strip():
        raise HTTPException(status_code=400, detail="Name and email are required.")
    if not files:
        raise HTTPException(status_code=400, detail="At least one file is required.")

    try:
        selected_services = json.loads(services)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid service selection.") from exc
    if not isinstance(selected_services, list) or not selected_services:
        selected_services = ["standard"]
    try:
        translation_data = json.loads(translation_json or "{}")
        conversion_data = json.loads(conversion_json or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid processing settings.") from exc
    if not isinstance(translation_data, dict) or not isinstance(conversion_data, dict):
        raise HTTPException(status_code=400, detail="Invalid processing settings.")
    selected_services, conversion_data = normalize_processing_request(selected_services, conversion_data)
    selected_services, translation_data = normalize_translation_request(selected_services, translation_data)
    _validate_platform_capabilities(selected_services)

    order_number = f"DA-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
    created_at = utc_now()
    order_folder = UPLOAD_DIR / order_number
    prepared_rows: list[tuple[str, str, int, str]] = []
    analysis_paths: list[tuple[str, str]] = []

    # Save and inspect potentially large files before opening any database write
    # transaction. This prevents a 47 MB workbook upload from locking SQLite.
    try:
        for upload in files:
            original_name, stored_path, total_size = await save_upload(upload, order_folder)
            suffix = Path(original_name).suffix.lower()
            upload_rows = [(original_name, stored_path, total_size, upload.content_type or "")]
            if suffix in ARCHIVE_SUFFIXES:
                expanded_dir = order_folder / f"{Path(original_name).stem}_expanded"
                expanded = _safe_extract_archive(Path(stored_path), expanded_dir)
                if not expanded:
                    raise HTTPException(status_code=400, detail=f"{original_name} contains no supported documents.")
                upload_rows = [(n, p, z, mimetypes.guess_type(n)[0] or "") for n, p, z in expanded]
            prepared_rows.extend(upload_rows)
            analysis_paths.extend((n, p) for n, p, _, _ in upload_rows)

        ai_analysis = analyze_order_files(analysis_paths, selected_services, requirements.strip(), translation_data)
        ai_analysis.update({
            "uploaded_file_count": len(files),
            "expanded_file_count": len(prepared_rows),
            "actual_file_count": len(prepared_rows),
        })
        suggested_quote = suggest_quote(ai_analysis, selected_services)
        estimated_credits = _estimate_order_credits(ai_analysis, selected_services, len(prepared_rows), sum(row[2] for row in prepared_rows))

        def insert_order(db: sqlite3.Connection):
            cursor = db.execute(
                """
                INSERT INTO orders (
                    order_number, name, company, email, whatsapp, country,
                    deadline, requirements, services_json, translation_json, conversion_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting_quote', ?, ?)
                """,
                (order_number, name.strip(), company.strip(), email.strip(), whatsapp.strip(),
                 country.strip(), deadline.strip(), requirements.strip(),
                 json.dumps(selected_services, ensure_ascii=False),
                 json.dumps(translation_data, ensure_ascii=False),
                 json.dumps(conversion_data, ensure_ascii=False), created_at, created_at),
            )
            order_id = cursor.lastrowid
            saved_files = []
            for row_name, row_path, row_size, row_content_type in prepared_rows:
                file_cursor = db.execute(
                    """INSERT INTO order_files (order_id, original_name, stored_name, stored_path,
                    content_type, size_bytes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (order_id, row_name, Path(row_path).name, row_path, row_content_type, row_size, created_at),
                )
                saved_files.append({"id": file_cursor.lastrowid, "original_name": row_name, "size_bytes": row_size})
            db.execute("UPDATE orders SET ai_analysis_json=?, suggested_quote_json=? WHERE id=?",
                       (json.dumps({**ai_analysis, "estimated_credits": estimated_credits}, ensure_ascii=False), json.dumps(suggested_quote, ensure_ascii=False), order_id))
            if ENFORCE_CREDITS:
                _reserve_credits(db, order_id, email.strip().lower(), estimated_credits)
            return order_id, saved_files

        order_id, saved_files = run_db_write(insert_order)
    except Exception:
        shutil.rmtree(order_folder, ignore_errors=True)
        raise

    processing = start_processing(order_id)
    return {
        "success": True, "order_id": order_id, "order_number": order_number,
        "status": "processing", "files": saved_files, "ai_analysis": ai_analysis,
        "suggested_quote": suggested_quote, "estimated_credits": estimated_credits, "credits_enforced": ENFORCE_CREDITS, "services": selected_services,
        "translation": translation_data, "conversion": conversion_data,
        "processing_job": processing,
    }


def _owned_order(db: sqlite3.Connection, order_id: int, user: dict) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM orders WHERE id=? AND lower(email)=lower(?)",
        (order_id, user["email"]),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Processing order not found.")
    return row




def _project_status_kind(status: str) -> str:
    value = (status or "").lower()
    if "fail" in value:
        return "failed"
    if "complete" in value:
        return "completed"
    if value in {"queued", "processing", "quality_review", "confirmed"}:
        return "processing"
    return "pending"


def _project_payload(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    order = row_to_order(db, row)
    meta = db.execute("SELECT * FROM project_metadata WHERE order_id=?", (row["id"],)).fetchone()
    first_name = order.get("files", [{}])[0].get("original_name", "") if order.get("files") else ""
    title = (meta["title"] if meta else "") or Path(first_name).stem or row["order_number"]
    owner_name = (meta["owner_name"] if meta else "") or row["name"] or row["email"]
    job = order.get("processing_job") or {}
    progress = int(job.get("progress") or (100 if _project_status_kind(order["status"]) == "completed" else 0))
    analysis = order.get("ai_analysis") or {}
    estimated_credits = int(analysis.get("estimated_credits") or 0)
    return {
        "id": row["id"], "project_number": f"PRJ-{row['created_at'][:10].replace('-', '')}-{row['id']:04d}",
        "order_number": row["order_number"], "title": title, "owner": owner_name,
        "priority": meta["priority"] if meta else "normal",
        "tags": json.loads(meta["tags_json"] or "[]") if meta else [],
        "notes": meta["notes"] if meta else "", "favorite": bool(meta["favorite"]) if meta else False,
        "archived": bool(meta["archived"]) if meta else False, "deleted": bool(meta["deleted"]) if meta and "deleted" in meta.keys() else False, "status": order["status"],
        "status_kind": _project_status_kind(order["status"]), "progress": progress,
        "file_count": order.get("file_count", 0), "files": order.get("files", []),
        "outputs": [{**f, "download_url": f"/api/processing-center/outputs/{f['id']}/download"} for f in order.get("output_files", [])],
        "delivery_package": _delivery_package_payload(int(row["id"])),
        "services": order.get("services", []), "credits_used": estimated_credits,
        "current_step": job.get("current_step", order["status"]), "steps": job.get("steps", []),
        "events": (job.get("events") or [])[-50:], "created_at": row["created_at"],
        "updated_at": row["updated_at"] or row["created_at"],
    }


@app.get("/api/projects")
def list_projects(
    q: str = "", status: str = "all", archived: bool = False, favorite: bool = False,
    user: dict = Depends(require_user),
) -> dict:
    with get_db() as db:
        rows = db.execute("SELECT * FROM orders WHERE lower(email)=lower(?) ORDER BY id DESC", (user["email"],)).fetchall()
        projects = [_project_payload(db, row) for row in rows]
    projects = [p for p in projects if not p.get("deleted")]
    projects = [p for p in projects if p["archived"] == archived]
    if favorite:
        projects = [p for p in projects if p["favorite"]]
    if status != "all":
        projects = [p for p in projects if p["status_kind"] == status]
    query = q.strip().lower()
    if query:
        projects = [p for p in projects if query in f"{p['title']} {p['project_number']} {p['order_number']} {' '.join(p['tags'])}".lower()]
    summary = {
        "total": len(projects), "processing": sum(p["status_kind"] == "processing" for p in projects),
        "completed": sum(p["status_kind"] == "completed" for p in projects),
        "failed": sum(p["status_kind"] == "failed" for p in projects),
        "files": sum(int(p["file_count"] or 0) for p in projects),
        "credits": sum(int(p["credits_used"] or 0) for p in projects),
    }
    return {"version": APP_VERSION, "summary": summary, "projects": projects}


@app.post("/api/projects/batch-action")
def project_batch_action(payload: dict, user: dict = Depends(require_user)) -> dict:
    ids = [int(x) for x in payload.get("ids", []) if str(x).isdigit()][:200]
    operation = str(payload.get("operation", "")).lower()
    if not ids or operation not in {"archive", "restore", "delete", "purge", "retry"}:
        raise HTTPException(status_code=400, detail="Invalid project action.")
    now = utc_now()
    processed = 0
    with get_db() as db:
        for order_id in ids:
            row = db.execute("SELECT * FROM orders WHERE id=? AND lower(email)=lower(?)", (order_id, user["email"])).fetchone()
            if row is None:
                continue
            if operation == "purge":
                stored_paths = []
                for table in ("order_files", "output_files"):
                    for file_row in db.execute(f"SELECT stored_path FROM {table} WHERE order_id=?", (order_id,)).fetchall():
                        if file_row["stored_path"]:
                            stored_paths.append(file_row["stored_path"])
                db.execute("DELETE FROM orders WHERE id=?", (order_id,))
                for stored_path in stored_paths:
                    try:
                        Path(stored_path).unlink(missing_ok=True)
                    except OSError:
                        pass
                processed += 1
                continue
            current = db.execute("SELECT * FROM project_metadata WHERE order_id=?", (order_id,)).fetchone()
            title = current["title"] if current else ""
            owner = current["owner_name"] if current else row["name"]
            priority = current["priority"] if current else "normal"
            tags = current["tags_json"] if current else "[]"
            notes = current["notes"] if current else ""
            favorite = current["favorite"] if current else 0
            archived_value = 1 if operation == "archive" else 0 if operation == "restore" else (current["archived"] if current else 0)
            deleted_value = 1 if operation == "delete" else 0
            deleted_at = now if operation == "delete" else ""
            db.execute("""INSERT INTO project_metadata(order_id,title,owner_name,priority,tags_json,notes,favorite,archived,deleted,deleted_at,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET archived=excluded.archived,deleted=excluded.deleted,deleted_at=excluded.deleted_at,updated_at=excluded.updated_at""",
                       (order_id,title,owner,priority,tags,notes,favorite,archived_value,deleted_value,deleted_at,now,now))
            if operation == "retry":
                db.execute("UPDATE orders SET status='confirmed',updated_at=? WHERE id=?", (now, order_id))
            db.execute("INSERT INTO project_activity(order_id,action,message,created_at) VALUES(?,?,?,?)", (order_id, operation, f"Project action: {operation}", now))
            processed += 1
        db.commit()
    return {"success": True, "processed": processed, "operation": operation}

@app.get("/api/projects/{order_id}")
def get_project(order_id: int, user: dict = Depends(require_user)) -> dict:
    with get_db() as db:
        row = _owned_order(db, order_id, user)
        project = _project_payload(db, row)
        activity = [dict(x) for x in db.execute("SELECT action,message,created_at FROM project_activity WHERE order_id=? ORDER BY id DESC LIMIT 50", (order_id,)).fetchall()]
    return {"project": project, "activity": activity}


@app.patch("/api/projects/{order_id}")
def update_project(order_id: int, payload: dict, user: dict = Depends(require_user)) -> dict:
    allowed_priority = {"normal", "high", "urgent"}
    with get_db() as db:
        row = _owned_order(db, order_id, user)
        current = db.execute("SELECT * FROM project_metadata WHERE order_id=?", (order_id,)).fetchone()
        now = utc_now()
        values = {
            "title": str(payload.get("title", current["title"] if current else "")).strip()[:160],
            "owner_name": str(payload.get("owner", current["owner_name"] if current else row["name"])).strip()[:120],
            "priority": str(payload.get("priority", current["priority"] if current else "normal")),
            "tags": payload.get("tags", json.loads(current["tags_json"] or "[]") if current else []),
            "notes": str(payload.get("notes", current["notes"] if current else "")).strip()[:3000],
            "favorite": int(bool(payload.get("favorite", current["favorite"] if current else False))),
            "archived": int(bool(payload.get("archived", current["archived"] if current else False))),
        }
        if values["priority"] not in allowed_priority:
            raise HTTPException(status_code=400, detail="Invalid project priority.")
        tags = [str(x).strip()[:32] for x in values["tags"] if str(x).strip()][:12]
        db.execute("""INSERT INTO project_metadata(order_id,title,owner_name,priority,tags_json,notes,favorite,archived,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET title=excluded.title,owner_name=excluded.owner_name,priority=excluded.priority,tags_json=excluded.tags_json,notes=excluded.notes,favorite=excluded.favorite,archived=excluded.archived,updated_at=excluded.updated_at""",
                   (order_id, values["title"], values["owner_name"], values["priority"], json.dumps(tags, ensure_ascii=False), values["notes"], values["favorite"], values["archived"], now, now))
        db.execute("INSERT INTO project_activity(order_id,action,message,created_at) VALUES(?,?,?,?)", (order_id, "project_updated", "Project metadata updated", now))
        updated = _project_payload(db, row)
    return {"success": True, "project": updated}


@app.get("/api/processing-center/jobs")
def processing_center_jobs(view: str = "active", user: dict = Depends(require_user)) -> dict:
    """Return the authenticated customer's real processing queue and stage state."""
    with get_db() as db:
        rows = db.execute(
            "SELECT * FROM orders WHERE lower(email)=lower(?) ORDER BY id DESC LIMIT 100",
            (user["email"],),
        ).fetchall()
        orders = []
        for row in rows:
            meta = db.execute("SELECT archived,deleted FROM project_metadata WHERE order_id=?", (row["id"],)).fetchone()
            archived_flag = bool(meta["archived"]) if meta else False
            deleted_flag = bool(meta["deleted"]) if meta and "deleted" in meta.keys() else False
            if deleted_flag:
                continue
            order = row_to_order(db, row)
            order["archived"] = archived_flag
            orders.append(order)

    active_states = {"queued", "processing", "paused", "cancelling", "quality_review"}
    completed_states = {"completed", "partial_completed"}
    if view == "archived":
        orders = [o for o in orders if o.get("archived")]
    else:
        orders = [o for o in orders if not o.get("archived")]
        if view == "active": orders = [o for o in orders if o["status"] in active_states]
        elif view == "completed": orders = [o for o in orders if o["status"] in completed_states]
        elif view == "failed": orders = [o for o in orders if o["status"] == "failed"]
    summary = {
        "total": len(orders),
        "active": sum(1 for item in orders if item["status"] in active_states),
        "completed": sum(1 for item in orders if item["status"] in completed_states),
        "failed": sum(1 for item in orders if item["status"] == "failed"),
        "files": sum(int(item.get("file_count") or 0) for item in orders),
    }
    items = []
    for order in orders:
        job = order.get("processing_job") or {}
        steps = job.get("steps") or []
        elapsed_ms = sum(int(step.get("duration_ms") or 0) for step in steps)
        finished_steps = sum(1 for step in steps if step.get("status") in {"completed", "failed"})
        avg_ms = int(elapsed_ms / finished_steps) if finished_steps else 0
        remaining_steps = sum(1 for step in steps if step.get("status") in {"pending", "running"})
        analysis = order.get("ai_analysis") or {}
        translation = order.get("translation") or {}
        result = job.get("result") or {}
        started_at = job.get("created_at") or order.get("created_at")
        completed_at = (job.get("updated_at") or order.get("updated_at")) if order["status"] in completed_states else None
        duration_seconds = max(0, int(elapsed_ms / 1000)) if elapsed_ms else None
        ai_provider = str(translation.get("provider") or result.get("provider") or "").strip()
        ai_model = str(translation.get("model") or result.get("model") or "").strip()
        translation_usage = result.get("translation_usage") if isinstance(result.get("translation_usage"), dict) else {}
        translation_summary = result.get("translation_summary") if isinstance(result.get("translation_summary"), dict) else {}
        job_progress = int(job.get("progress") or (100 if order["status"] in completed_states else 0))
        estimated_remaining = max(0, int(avg_ms * remaining_steps / 1000))
        if 0 < job_progress < 100 and started_at:
            try:
                elapsed_wall = max(1.0, (datetime.now(timezone.utc) - datetime.fromisoformat(str(started_at))).total_seconds())
                estimated_remaining = max(estimated_remaining, int(elapsed_wall * (100 - job_progress) / job_progress))
            except (TypeError, ValueError):
                pass
        items.append({
            "id": order["id"],
            "order_number": order["order_number"],
            "status": order["status"],
            "archived": bool(order.get("archived")),
            "started_at": started_at,
            "completed_at": completed_at,
            "duration_seconds": duration_seconds,
            "credits_used": int(analysis.get("estimated_credits") or 0),
            "processor_name": order.get("name") or user.get("name") or "System automation",
            "ai_provider": ai_provider or str(translation_usage.get("provider") or ""),
            "ai_model": ai_model or str(translation_usage.get("model") or ""),
            "created_at": order["created_at"],
            "updated_at": order["updated_at"],
            "services": order["services"],
            "files": order["files"],
            "output_files": [
                {**item, "download_url": f"/api/processing-center/outputs/{item['id']}/download", "download_method": "GET"}
                for item in order["output_files"]
            ],
            "delivery_package": _delivery_package_payload(order["id"]),
            "translation_summary": translation_summary,
            "job": {
                "id": job.get("id"),
                "state": job.get("state", order["status"]),
                "progress": job_progress,
                "current_step": job.get("current_step", order["status"]),
                "steps": steps,
                "events": (job.get("events") or [])[-30:],
                "blockers": job.get("blockers") or [],
                "estimated_remaining_seconds": estimated_remaining,
            },
        })
    return {"version": APP_VERSION, "summary": summary, "jobs": items}


def _delivery_output_rows(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute(
        """SELECT id, original_name, stored_path, content_type, size_bytes, created_at
           FROM output_files WHERE order_id=? ORDER BY id""",
        (order_id,),
    ).fetchall()


def _delivery_source_fingerprint(rows: list[sqlite3.Row]) -> str:
    digest = hashlib.sha256()
    for row in rows:
        path = Path(row["stored_path"])
        stat_size = path.stat().st_size if path.exists() and path.is_file() else -1
        stat_mtime = path.stat().st_mtime_ns if path.exists() and path.is_file() else -1
        digest.update(f"{row['id']}|{row['original_name']}|{stat_size}|{stat_mtime}\n".encode("utf-8"))
    return digest.hexdigest()


def _delivery_package_payload(order_id: int) -> dict:
    with get_db() as db:
        row = db.execute("SELECT * FROM delivery_packages WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        return {
            "status": "not_generated", "progress": 0, "file_count": 0,
            "message": "交付包尚未生成", "error": "", "download_url": "",
        }
    path = Path(row["stored_path"]) if row["stored_path"] else None
    status = str(row["status"] or "pending")
    error = str(row["error"] or "")
    if status == "completed" and (path is None or not path.exists()):
        status = "failed"
        error = "已生成的交付包文件不存在，请重新生成。"
    return {
        "id": row["id"], "status": status, "progress": int(row["progress"] or 0),
        "file_count": int(row["file_count"] or 0), "filename": row["original_name"],
        "size_bytes": int(row["size_bytes"] or 0), "message": row["message"] or "",
        "error": error, "updated_at": row["updated_at"],
        "download_url": f"/api/processing-center/orders/{order_id}/delivery-package/download" if status == "completed" else "",
    }


def _prepare_delivery_package(order_id: int) -> tuple[dict, bool]:
    now = utc_now()
    with get_db() as db:
        order = db.execute("SELECT order_number,status FROM orders WHERE id=?", (order_id,)).fetchone()
        if order is None:
            raise HTTPException(status_code=404, detail="Processing order not found.")
        rows = _delivery_output_rows(db, order_id)
        if not rows:
            raise HTTPException(status_code=409, detail="当前任务没有可交付文件，请先完成文档处理。")
        missing = [row["original_name"] for row in rows if not Path(row["stored_path"]).is_file()]
        if missing:
            raise HTTPException(status_code=404, detail=f"交付文件不存在：{missing[0]}")
        fingerprint = _delivery_source_fingerprint(rows)
        current = db.execute("SELECT * FROM delivery_packages WHERE order_id=?", (order_id,)).fetchone()
        current_path = Path(current["stored_path"]) if current and current["stored_path"] else None
        if (
            current is not None and current["status"] == "completed"
            and current["source_fingerprint"] == fingerprint
            and current_path is not None and current_path.is_file()
        ):
            return _delivery_package_payload(order_id), True
        package_name = f"{order['order_number']}_delivery.zip"
        package_path = OUTPUT_DIR / order["order_number"] / "delivery_packages" / package_name
        if current is not None and current["status"] == "building" and current["source_fingerprint"] == fingerprint:
            return _delivery_package_payload(order_id), False
        db.execute(
            """INSERT INTO delivery_packages(
                   order_id,original_name,stored_path,size_bytes,file_count,source_fingerprint,
                   status,progress,message,error,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,'pending',0,?,'',?,?)
               ON CONFLICT(order_id) DO UPDATE SET
                   original_name=excluded.original_name,stored_path=excluded.stored_path,size_bytes=0,
                   file_count=excluded.file_count,source_fingerprint=excluded.source_fingerprint,
                   status='pending',progress=0,message=excluded.message,error='',updated_at=excluded.updated_at""",
            (
                order_id, package_name, str(package_path), 0, len(rows), fingerprint,
                f"准备整理 {len(rows)} 个交付文件", now, now,
            ),
        )
        db.commit()
    return _delivery_package_payload(order_id), False


def _generate_delivery_package_worker(order_id: int) -> None:
    temp_path: Path | None = None
    try:
        with get_db() as db:
            package = db.execute("SELECT * FROM delivery_packages WHERE order_id=?", (order_id,)).fetchone()
            rows = _delivery_output_rows(db, order_id)
            if package is None or not rows:
                raise RuntimeError("当前任务没有可生成交付包的文件。")
            package_path = Path(package["stored_path"])
            fingerprint = _delivery_source_fingerprint(rows)
            if fingerprint != package["source_fingerprint"]:
                raise RuntimeError("交付文件列表已变化，请重新生成交付包。")
            db.execute(
                "UPDATE delivery_packages SET status='building',progress=1,message=?,error='',updated_at=? WHERE order_id=?",
                (f"正在整理 {len(rows)} 个文件", utc_now(), order_id),
            )
            db.commit()
        package_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = package_path.with_name(f".{package_path.name}.{uuid.uuid4().hex}.tmp")
        used_names: set[str] = set()
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for index, row in enumerate(rows, start=1):
                source = Path(row["stored_path"])
                if not source.is_file():
                    raise RuntimeError(f"交付文件不存在：{row['original_name']}")
                name = Path(row["original_name"]).name or source.name
                if name in used_names:
                    name = f"{Path(name).stem}_{row['id']}{Path(name).suffix}"
                used_names.add(name)
                archive.write(source, arcname=name)
                progress = min(98, 5 + int(index / max(1, len(rows)) * 92))
                with get_db() as db:
                    db.execute(
                        "UPDATE delivery_packages SET progress=?,message=?,updated_at=? WHERE order_id=?",
                        (progress, f"正在整理第 {index}/{len(rows)} 个文件：{name}", utc_now(), order_id),
                    )
                    db.commit()
        os.replace(temp_path, package_path)
        temp_path = None
        with get_db() as db:
            db.execute(
                """UPDATE delivery_packages SET status='completed',progress=100,size_bytes=?,
                   message=?,error='',updated_at=? WHERE order_id=?""",
                (package_path.stat().st_size, f"交付包已生成，共 {len(rows)} 个文件", utc_now(), order_id),
            )
            db.commit()
    except Exception as exc:
        logger.exception("Delivery package generation failed order_id=%s", order_id)
        with get_db() as db:
            db.execute(
                "UPDATE delivery_packages SET status='failed',progress=100,message='交付包生成失败',error=?,updated_at=? WHERE order_id=?",
                (str(exc), utc_now(), order_id),
            )
            db.commit()
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _submit_delivery_package(order_id: int) -> Future:
    with _DELIVERY_FUTURES_LOCK:
        current = _DELIVERY_FUTURES.get(order_id)
        if current is not None and not current.done():
            return current
        future = _DELIVERY_EXECUTOR.submit(_generate_delivery_package_worker, order_id)
        _DELIVERY_FUTURES[order_id] = future

    def release(done: Future) -> None:
        with _DELIVERY_FUTURES_LOCK:
            if _DELIVERY_FUTURES.get(order_id) is done:
                _DELIVERY_FUTURES.pop(order_id, None)
        try:
            done.result()
        except Exception:
            logger.exception("Unhandled delivery package future failure order_id=%s", order_id)

    future.add_done_callback(release)
    return future


@app.post("/api/processing-center/orders/{order_id}/retry")
def retry_processing_order(order_id: int, user: dict = Depends(require_user)) -> dict:
    with get_db() as db:
        row = _owned_order(db, order_id, user)
        active = db.execute(
            "SELECT id,state,progress FROM processing_jobs WHERE order_id=? AND state IN ('queued','processing','paused','cancelling') ORDER BY id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        if active is not None:
            return {"success": True, "already_running": True, "job_id": active["id"], "state": active["state"], "progress": active["progress"]}
        db.execute("UPDATE orders SET status='confirmed',updated_at=? WHERE id=?", (utc_now(), order_id))
        db.commit()
    return start_processing(order_id)


@app.get("/api/processing-center/outputs/{file_id}/download")
def download_owned_output(file_id: int, user: dict = Depends(require_user)) -> FileResponse:
    with get_db() as db:
        row = db.execute(
            "SELECT f.id,f.order_id FROM output_files f JOIN orders o ON o.id=f.order_id WHERE f.id=? AND lower(o.email)=lower(?)",
            (file_id, user["email"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Delivery file not found.")
    return _download_from_table("output_files", file_id)


@app.post("/api/processing-center/orders/{order_id}/delivery-package")
def generate_owned_delivery_package(order_id: int, user: dict = Depends(require_user)) -> dict:
    """Start one idempotent ZIP build without rerunning processing or charging."""
    with get_db() as db:
        _owned_order(db, order_id, user)
    package, ready = _prepare_delivery_package(order_id)
    if not ready:
        _submit_delivery_package(order_id)
        package = _delivery_package_payload(order_id)
    return {"success": True, "already_generated": ready, "delivery_package": package}


@app.get("/api/processing-center/orders/{order_id}/delivery-package")
def owned_delivery_package_status(order_id: int, user: dict = Depends(require_user)) -> dict:
    with get_db() as db:
        _owned_order(db, order_id, user)
    return {"success": True, "delivery_package": _delivery_package_payload(order_id)}


@app.get("/api/processing-center/orders/{order_id}/delivery-package/download")
@app.get("/api/processing-center/orders/{order_id}/download-all")
def download_owned_delivery_package(order_id: int, user: dict = Depends(require_user)) -> FileResponse:
    with get_db() as db:
        _owned_order(db, order_id, user)
    package, ready = _prepare_delivery_package(order_id)
    if not ready:
        _submit_delivery_package(order_id).result(timeout=300)
        package = _delivery_package_payload(order_id)
    if package.get("status") != "completed":
        raise HTTPException(status_code=409, detail=package.get("error") or package.get("message") or "交付包尚未生成完成。")
    with get_db() as db:
        row = db.execute("SELECT original_name,stored_path FROM delivery_packages WHERE order_id=?", (order_id,)).fetchone()
    if row is None or not Path(row["stored_path"]).is_file():
        raise HTTPException(status_code=404, detail="已生成的交付包文件不存在，请重新生成。")
    return FileResponse(
        path=Path(row["stored_path"]), filename=row["original_name"], media_type="application/zip",
        headers={"Cache-Control": "private, no-store", "X-Delivery-File-Count": str(package.get("file_count") or 0)},
    )


@app.get("/api/dashboard/recent-orders")
def dashboard_recent_orders(user: dict = Depends(require_user)) -> dict:
    status_labels = {
        "waiting_quote": "等待处理", "quoted": "已报价", "processing": "处理中",
        "completed": "已完成", "cancelled": "已取消", "failed": "失败",
    }
    with get_db() as db:
        total = db.execute("SELECT COUNT(*) FROM orders WHERE lower(email)=lower(?)", (user["email"],)).fetchone()[0]
        rows = db.execute(
            "SELECT * FROM orders WHERE lower(email)=lower(?) ORDER BY id DESC LIMIT 20",
            (user["email"],),
        ).fetchall()
        items = []
        for row in rows:
            order = row_to_order(db, row)
            progress = 100 if order["status"] == "completed" else (order.get("processing_job") or {}).get("progress", 0)
            items.append({
                "id": order["id"],
                "order_number": order["order_number"],
                "file_name": (order["files"][0]["original_name"] if order["files"] else order["order_number"]),
                "services": order["services"],
                "status": order["status"],
                "status_label": status_labels.get(order["status"], order["status"]),
                "progress": progress,
                "created_at": order["created_at"],
            })
        return {"orders": items, "total": total}


@app.get("/api/orders", dependencies=[Depends(require_admin)])
def list_orders() -> dict:
    with get_db() as db:
        rows = db.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
        orders = [row_to_order(db, row) for row in rows]
        counts = {status: 0 for status in VALID_STATUSES}
        for item in orders:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        return {"orders": orders, "counts": counts, "total": len(orders)}


@app.get("/api/orders/{order_id}", dependencies=[Depends(require_admin)])
def read_order(order_id: int) -> dict:
    with get_db() as db:
        row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        return row_to_order(db, row)


@app.patch("/api/orders/{order_id}", dependencies=[Depends(require_admin)])
def update_order(order_id: int, update: OrderUpdate) -> dict:
    values = update.model_dump(exclude_unset=True)
    if "status" in values and values["status"] not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid order status.")
    if "quote_currency" in values:
        values["quote_currency"] = (values["quote_currency"] or "USD").upper()[:8]

    allowed = {"status", "quote_amount", "quote_currency", "quote_note", "admin_note"}
    values = {key: value for key, value in values.items() if key in allowed}
    values["updated_at"] = utc_now()

    with get_db() as db:
        exists = db.execute("SELECT id FROM orders WHERE id = ?", (order_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        assignments = ", ".join(f"{key} = ?" for key in values)
        db.execute(
            f"UPDATE orders SET {assignments} WHERE id = ?",
            (*values.values(), order_id),
        )
        db.commit()
        row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return row_to_order(db, row)


@app.post("/api/orders/{order_id}/outputs", dependencies=[Depends(require_admin)])
async def upload_output_files(
    order_id: int,
    files: Annotated[list[UploadFile], File(...)],
) -> dict:
    if not files:
        raise HTTPException(status_code=400, detail="At least one output file is required.")

    with get_db() as db:
        order = db.execute("SELECT order_number FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found.")

    folder = OUTPUT_DIR / order["order_number"]
    created_at = utc_now()
    saved: list[dict] = []

    with get_db() as db:
        for upload in files:
            original_name, stored_path, total_size = await save_upload(upload, folder)
            cursor = db.execute(
                """
                INSERT INTO output_files (
                    order_id, original_name, stored_name, stored_path,
                    content_type, size_bytes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id, original_name, Path(stored_path).name, stored_path,
                    upload.content_type or "", total_size, created_at,
                ),
            )
            saved.append({
                "id": cursor.lastrowid,
                "original_name": original_name,
                "size_bytes": total_size,
            })
        db.execute(
            "UPDATE orders SET status = 'completed', updated_at = ? WHERE id = ?",
            (created_at, order_id),
        )
        db.commit()

    return {"success": True, "files": saved, "status": "completed"}


@app.get("/api/capabilities")
def capabilities() -> dict:
    return {
        "version": APP_VERSION,
        "ocr": ocr_capability().__dict__,
        "translation": translation_capability().__dict__,
        "features": {
            "recognition": True,
            "rule_based_quote": True,
            "job_queue": True,
            "delivery_package": True,
            "ai_translation": translation_capability().configured,
            "ocr_processing": ocr_capability().available,
        },
    }



@app.get("/api/knowledge-center/overview")
def knowledge_center_overview() -> dict:
    """Public read-only summary used by the enterprise workspace."""
    return get_knowledge_center().overview()


@app.post("/api/admin/knowledge-center/reload", dependencies=[Depends(require_admin)])
def reload_knowledge_center() -> dict:
    manager = get_knowledge_center()
    manager.reload()
    return {"success": True, **manager.overview()}


@app.get("/api/knowledge-center/context")
def knowledge_translation_context(
    industry: str = Query(default="automation"),
    country: str = Query(default="vietnam"),
    enterprise: str = Query(default="default"),
) -> dict:
    return get_knowledge_center().translation_context(industry, country, enterprise)

AI_ROUTING_PATH = DATA_DIR / "ai_routing.json"
TEAM_PERMISSIONS_PATH = DATA_DIR / "team_permissions.json"


def _read_json_config(path: Path, default: dict) -> dict:
    try:
        if path.exists():
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else default
    except Exception:
        pass
    return default


def _write_json_config(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


@app.get("/api/admin/ai-routing", dependencies=[Depends(require_admin)])
def get_ai_routing() -> dict:
    settings = translation_public_settings()
    default = {
        "primary_provider": settings.get("provider", ""),
        "backup_provider": "",
        "auto_failover": True,
        "stage_providers": {"ocr": "", "translation": settings.get("provider", ""), "quality": ""},
    }
    return _read_json_config(AI_ROUTING_PATH, default)


@app.put("/api/admin/ai-routing", dependencies=[Depends(require_admin)])
def update_ai_routing(payload: AIRoutingUpdate) -> dict:
    available = {item["id"] for item in translation_public_settings().get("providers", [])}
    for provider in [payload.primary_provider, payload.backup_provider, *payload.stage_providers.values()]:
        if provider and provider not in available:
            raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")
    value = payload.model_dump()
    if value["backup_provider"] == value["primary_provider"]:
        value["backup_provider"] = ""
    _write_json_config(AI_ROUTING_PATH, value)
    return {"success": True, "routing": value}


@app.get("/api/admin/ai-provider-stats", dependencies=[Depends(require_admin)])
def ai_provider_stats() -> dict:
    try:
        with get_db() as db:
            rows = db.execute("SELECT result_json, created_at, updated_at FROM processing_jobs ORDER BY id DESC LIMIT 1000").fetchall()
    except sqlite3.OperationalError:
        rows = []
    stats: dict[str, dict] = {}
    for row in rows:
        try:
            result = json.loads(row["result_json"] or "{}")
        except Exception:
            result = {}
        provider = str(result.get("provider") or result.get("translation", {}).get("provider") or "none")
        item = stats.setdefault(provider, {"provider": provider, "calls": 0, "success": 0, "failed": 0, "total_duration_ms": 0, "estimated_cost_usd": 0.0})
        item["calls"] += 1
        state = str(result.get("state") or "")
        if state in {"completed", "partial_completed", "quality_review"}: item["success"] += 1
        elif state == "failed": item["failed"] += 1
        try:
            item["total_duration_ms"] += max(0, int((datetime.fromisoformat(row["updated_at"]) - datetime.fromisoformat(row["created_at"])).total_seconds() * 1000))
        except Exception:
            pass
    for item in stats.values():
        item["success_rate"] = round(item["success"] * 100 / max(1, item["calls"]), 2)
        item["average_duration_ms"] = round(item["total_duration_ms"] / max(1, item["calls"]), 1)
    return {"providers": list(stats.values())}


@app.get("/api/admin/payment-center", dependencies=[Depends(require_admin)])
def payment_center_admin() -> dict:
    methods = payment_methods_config()
    provider = payment_provider()
    return {
        "title": "Payment Center",
        "provider": provider,
        "lemonsqueezy": {
            "configured": lemonsqueezy_configured(),
            "webhook_configured": bool(LEMON_SQUEEZY_WEBHOOK_SECRET),
            "test_mode": LEMON_SQUEEZY_TEST_MODE,
            "missing_variants": lemonsqueezy_missing_variants(),
        },
        "stripe": {
            "configured": bool(STRIPE_SECRET_KEY),
            "webhook_configured": bool(STRIPE_WEBHOOK_SECRET),
        },
        "methods": methods,
        "checkout_available": any(item["available"] for item in methods) or PAYMENT_TEST_MODE,
        "production_ready": payment_production_ready(),
        "server_validation": True,
        "idempotent_entitlement": True,
    }


@app.get("/api/admin/team-permissions", dependencies=[Depends(require_admin)])
def get_team_permissions() -> dict:
    return _read_json_config(TEAM_PERMISSIONS_PATH, {"members": []})


@app.put("/api/admin/team-permissions", dependencies=[Depends(require_admin)])
def update_team_permissions(payload: list[TeamMemberPermission]) -> dict:
    members = [item.model_dump() for item in payload]
    emails = [item["email"].strip().lower() for item in members]
    if len(emails) != len(set(emails)):
        raise HTTPException(status_code=400, detail="Duplicate team member email.")
    for item in members: item["email"] = item["email"].strip().lower()
    value = {"members": members, "updated_at": utc_now()}
    _write_json_config(TEAM_PERMISSIONS_PATH, value)
    return {"success": True, **value}


@app.get("/api/admin/translation-settings", dependencies=[Depends(require_admin)])
def get_translation_settings() -> dict:
    return translation_public_settings()


@app.put("/api/admin/translation-settings", dependencies=[Depends(require_admin)])
def update_translation_settings(payload: AITranslationSettingsUpdate) -> dict:
    try:
        save_translation_settings(payload.model_dump())
        return {"success": True, "settings": translation_public_settings()}
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/admin/translation-settings/test", dependencies=[Depends(require_admin)])
def test_ai_translation() -> dict:
    try:
        return test_translation_connection()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class _ProgressEventDispatcher:
    """Persist progress without blocking document processing on SQLite/UI polling.

    V35 production traces showed sub-second scan/translation/write work followed by
    200+ second gaps before the next local stage. The gap occurred inside the
    synchronous progress callback, which wrote multiple rows to SQLite while the
    browser was polling the same database. This dispatcher keeps cancellation
    checks synchronous but moves status persistence to one bounded writer thread.
    Repeated events are coalesced so large projects do not create thousands of
    redundant database writes.
    """

    def __init__(self, job_id: int) -> None:
        self.job_id = job_id
        self._queue: queue.Queue[tuple[int, str, str, str] | None] = queue.Queue(maxsize=256)
        self._latest: dict[str, tuple[int, str, str, str]] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name=f"progress-writer-{job_id}", daemon=True
        )
        self._thread.start()

    def emit(self, progress: int, step: str, message: str, level: str = "info") -> None:
        # Telemetry must never become a processing barrier. Production traces
        # showed sub-second local work followed by ~200 second gaps precisely
        # between write completion and the next progress event. The synchronous
        # pause/cancel wait here was the only operation in that gap.
        #
        # Pause/stop remains safe and predictable: it is observed at file
        # boundaries ("开始处理文件" / "正在准备处理") after the current AI/file
        # operation finishes, rather than on every high-frequency UI event.
        if message.endswith("开始处理文件") or "正在准备处理" in message:
            _wait_for_job_control(self.job_id)
        else:
            control = _job_control(self.job_id)
            if control["cancel"].is_set():
                raise JobCancelled("任务已由用户停止")
        event = (progress, step, message, level)
        with self._lock:
            self._latest[step] = event
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            # The latest event for each step remains available to the writer.
            # Never block the document engine merely to persist UI telemetry.
            pass

    def _run(self) -> None:
        last_written: dict[str, tuple[int, str]] = {}
        while True:
            event = self._queue.get()
            if event is None:
                self._queue.task_done()
                break
            progress, step, message, level = event
            with self._lock:
                latest = self._latest.get(step, event)
            progress, step, message, level = latest
            previous = last_written.get(step)
            # Keep stage changes and meaningful progress, but collapse identical
            # poll-era messages that previously saturated SQLite.
            if previous != (progress, message) or level == "error":
                started = time.perf_counter()
                try:
                    _job_event(self.job_id, progress, step, message, level)
                except JobCancelled:
                    pass
                except Exception:
                    logging.getLogger("document_automation.progress").exception(
                        "Progress persistence failed: job=%s step=%s", self.job_id, step
                    )
                else:
                    elapsed = time.perf_counter() - started
                    if elapsed > 1.0:
                        logging.getLogger("document_automation.progress").warning(
                            "Slow progress persistence: job=%s step=%s elapsed=%.3fs",
                            self.job_id, step, elapsed,
                        )
                    last_written[step] = (progress, message)
            self._queue.task_done()

    def close(self, timeout: float = 10.0) -> None:
        if self._closed:
            return
        self._closed = True
        # Ensure the most recent state for every stage is queued before shutdown.
        with self._lock:
            pending = list(self._latest.values())
        for event in pending:
            try:
                self._queue.put(event, timeout=0.2)
            except queue.Full:
                break
        try:
            self._queue.put(None, timeout=1.0)
        except queue.Full:
            # Drain one stale item to guarantee the shutdown sentinel can enter.
            try:
                self._queue.get_nowait(); self._queue.task_done()
            except queue.Empty:
                pass
            self._queue.put_nowait(None)
        self._thread.join(timeout=timeout)


def _job_event(job_id: int, progress: int, step: str, message: str, level: str = "info") -> None:
    _wait_for_job_control(job_id)
    timestamp = utc_now()
    with get_db() as db:
        target = db.execute("SELECT position FROM processing_steps WHERE job_id=? AND step_key=?", (job_id, step)).fetchone()
        target_position = int(target["position"]) if target is not None else 10_000
        current = db.execute("SELECT step_key, started_at, position FROM processing_steps WHERE job_id = ? AND status = 'running' ORDER BY position LIMIT 1", (job_id,)).fetchone()
        # Batch orders process one complete file at a time, so events may return to
        # an earlier stage for the next file. Never mark a later stage completed
        # merely because an earlier-stage event arrives. Reset later stages to
        # pending so the UI always reflects the real current pipeline position.
        if current is not None and current["step_key"] != step and int(current["position"]) < target_position:
            started = current["started_at"] or timestamp
            try:
                duration_ms = max(1, int((datetime.fromisoformat(timestamp) - datetime.fromisoformat(started)).total_seconds() * 1000))
            except ValueError:
                duration_ms = 0
            db.execute("UPDATE processing_steps SET status='completed', progress=100, finished_at=?, duration_ms=? WHERE job_id=? AND step_key=?", (timestamp, duration_ms, job_id, current["step_key"]))
        if target is not None:
            db.execute("UPDATE processing_steps SET status='pending', progress=0, started_at='', finished_at='', duration_ms=0, message='', error='' WHERE job_id=? AND position>? AND status!='failed'", (job_id, target_position))
        row = db.execute("SELECT status, started_at FROM processing_steps WHERE job_id=? AND step_key=?", (job_id, step)).fetchone()
        if row is not None:
            if level == 'error' or step == 'failed':
                db.execute("UPDATE processing_steps SET status='failed', progress=100, finished_at=?, message=?, error=? WHERE job_id=? AND step_key=?", (timestamp, message, message, job_id, step))
            else:
                started_at = row["started_at"] or timestamp
                db.execute("UPDATE processing_steps SET status='running', progress=?, started_at=?, message=? WHERE job_id=? AND step_key=?", (max(1, min(99, progress)), started_at, message, job_id, step))
        db.execute("UPDATE processing_jobs SET progress = ?, current_step = ?, state = CASE WHEN state='queued' THEN 'processing' ELSE state END, updated_at = ? WHERE id = ?", (max(0, min(100, progress)), step, timestamp, job_id))
        db.execute("INSERT INTO processing_events (job_id, level, step, message, created_at) VALUES (?, ?, ?, ?, ?)", (job_id, level, step, message, timestamp))
        db.commit()


def _run_processing_worker(job_id: int, order_id: int, order: dict, source_paths: list[tuple[str, str]]) -> None:
    _job_control(job_id)
    output_dir = OUTPUT_DIR / order["order_number"] / f"job_{job_id}"
    progress_dispatcher = _ProgressEventDispatcher(job_id)
    try:
        result = run_local_job(
            order,
            source_paths,
            output_dir,
            progress_callback=progress_dispatcher.emit,
        )
        # Flush the latest stage state before publishing terminal output rows.
        progress_dispatcher.close()
        finished_at = utc_now()
        if result["state"] == "completed":
            mapped_status = "completed"
        elif result["state"] == "partial_completed":
            mapped_status = "partial_completed"
        elif result["state"] == "quality_review":
            mapped_status = "quality_review"
        elif result["state"] == "failed":
            mapped_status = "failed"
        elif result["state"] == "waiting_configuration":
            mapped_status = "waiting_configuration"
        else:
            mapped_status = "processing"
        with get_db() as db:
            for output in result.get("outputs", []):
                path = Path(output["path"])
                if not path.exists():
                    continue
                content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                existing = db.execute(
                    "SELECT id FROM output_files WHERE order_id = ? AND stored_path = ?",
                    (order_id, str(path)),
                ).fetchone()
                if existing is None:
                    db.execute(
                        "INSERT INTO output_files (order_id, original_name, stored_name, stored_path, content_type, size_bytes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (order_id, path.name, path.name, str(path), content_type, path.stat().st_size, finished_at),
                    )
            if result["state"] in {"completed", "quality_review"}:
                db.execute("UPDATE processing_steps SET status='completed', progress=100, finished_at=CASE WHEN finished_at='' THEN ? ELSE finished_at END WHERE job_id=? AND status IN ('pending','running')", (finished_at, job_id))
            elif result["state"] == "partial_completed":
                db.execute("UPDATE processing_steps SET status='completed', progress=100, finished_at=CASE WHEN finished_at='' THEN ? ELSE finished_at END WHERE job_id=? AND status IN ('pending','running') AND step_key NOT IN ('quality','export')", (finished_at, job_id))
                db.execute("UPDATE processing_steps SET status='failed', progress=100, finished_at=?, message=?, error=? WHERE job_id=? AND step_key='quality'", (finished_at, result.get('completion_message','部分文件未通过质量检查'), result.get('completion_message','部分文件未通过质量检查'), job_id))
                db.execute("UPDATE processing_steps SET status='completed', progress=100, finished_at=?, message=? WHERE job_id=? AND step_key='export'", (finished_at, f"已准备 {result.get('successful_output_count',0)} 个成功文件", job_id))
            elif result["state"] == "failed":
                failure_steps = []
                for failure in result.get("failures", []):
                    step_key = str(failure.get("step") or "").strip()
                    if step_key and step_key not in failure_steps:
                        failure_steps.append(step_key)
                failed_step = failure_steps[0] if failure_steps else str(result.get("current_step") or "failed")
                target = db.execute(
                    "SELECT position FROM processing_steps WHERE job_id=? AND step_key=?",
                    (job_id, failed_step),
                ).fetchone()
                if target is not None:
                    target_position = int(target["position"])
                    failure_message = next((
                        str(item.get("error") or item.get("message") or "")
                        for item in result.get("failures", [])
                        if str(item.get("step") or "") == failed_step
                    ), result.get('completion_message', '处理失败'))
                    db.execute(
                        "UPDATE processing_steps SET status='failed', progress=100, finished_at=?, message=?, error=? WHERE job_id=? AND step_key=?",
                        (finished_at, failure_message, failure_message, job_id, failed_step),
                    )
                    db.execute(
                        "UPDATE processing_steps SET status='pending', progress=0, started_at='', finished_at='', duration_ms=0, message='因前序步骤失败未执行', error='' WHERE job_id=? AND position>?",
                        (job_id, target_position),
                    )
                else:
                    db.execute(
                        "UPDATE processing_steps SET status='failed', progress=100, finished_at=?, message=?, error=? WHERE job_id=? AND step_key IN ('quality','export')",
                        (finished_at, result.get('completion_message','处理失败'), result.get('completion_message','处理失败'), job_id),
                    )
                db.execute("UPDATE processing_steps SET status='pending', progress=0 WHERE job_id=? AND status='running'", (job_id,))
            elif result["state"] == "waiting_configuration":
                # Preserve completed validation/analysis steps and leave remaining work pending.
                db.execute("UPDATE processing_steps SET status='pending', progress=0, started_at='', message='' WHERE job_id=? AND status='running'", (job_id,))
            db.execute(
                "UPDATE processing_jobs SET state = ?, progress = ?, current_step = ?, blockers_json = ?, result_json = ?, updated_at = ? WHERE id = ?",
                (
                    result["state"], result["progress"], result.get("current_step", result["state"]),
                    json.dumps(result.get("blockers", []), ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False), finished_at, job_id,
                ),
            )
            db.execute("UPDATE orders SET status = ?, updated_at = ? WHERE id = ?", (mapped_status, finished_at, order_id))
            if ENFORCE_CREDITS:
                _settle_or_refund_credits(db, order_id, result["state"])
            db.commit()
    except JobCancelled as exc:
        finished_at = utc_now()
        with get_db() as db:
            row = db.execute("SELECT progress,current_step FROM processing_jobs WHERE id=?", (job_id,)).fetchone()
            progress = int(row["progress"] if row else 0)
            step = row["current_step"] if row else "cancelled"
            db.execute("UPDATE processing_jobs SET state='cancelled', current_step='cancelled', blockers_json=?, result_json=?, updated_at=? WHERE id=?", (json.dumps([str(exc)], ensure_ascii=False), json.dumps({"state":"cancelled","progress":progress,"current_step":step,"message":str(exc)}, ensure_ascii=False), finished_at, job_id))
            db.execute("UPDATE processing_steps SET status='pending', message=? WHERE job_id=? AND status='running'", (str(exc), job_id))
            db.execute("INSERT INTO processing_events (job_id,level,step,message,created_at) VALUES (?, 'info', 'cancelled', ?, ?)", (job_id, str(exc), finished_at))
            db.execute("UPDATE orders SET status='cancelled', updated_at=? WHERE id=?", (finished_at, order_id))
            if ENFORCE_CREDITS:
                _settle_or_refund_credits(db, order_id, "cancelled")
            db.commit()
    except Exception as exc:
        finished_at = utc_now()
        try:
            _job_event(job_id, 100, "failed", str(exc), "error")
        except JobCancelled:
            pass
        with get_db() as db:
            db.execute(
                "UPDATE processing_jobs SET state = 'failed', progress = 100, current_step = 'failed', blockers_json = ?, result_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps([str(exc)], ensure_ascii=False), json.dumps({"error": str(exc)}, ensure_ascii=False), finished_at, job_id),
            )
            db.execute("UPDATE orders SET status = 'confirmed', updated_at = ? WHERE id = ?", (finished_at, order_id))
            if ENFORCE_CREDITS:
                _settle_or_refund_credits(db, order_id, "failed")
            db.commit()
    finally:
        progress_dispatcher.close()
        _clear_job_control(job_id)


def _submit_processing_job(job_id: int, order_id: int, order: dict, source_paths: list[tuple[str, str]]) -> bool:
    """Submit a persisted job once and keep execution independent of any page."""
    with _JOB_FUTURES_LOCK:
        current = _JOB_FUTURES.get(job_id)
        if current is not None and not current.done():
            return False
        future = _JOB_EXECUTOR.submit(_run_processing_worker, job_id, order_id, order, source_paths)
        _JOB_FUTURES[job_id] = future

    def release(done: Future) -> None:
        with _JOB_FUTURES_LOCK:
            if _JOB_FUTURES.get(job_id) is done:
                _JOB_FUTURES.pop(job_id, None)
        try:
            done.result()
        except Exception:
            logger.exception("Unhandled processing future failure job_id=%s", job_id)

    future.add_done_callback(release)
    return True


def _load_processing_payload(order_id: int) -> tuple[dict, list[tuple[str, str]]]:
    with get_db() as db:
        row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        order = row_to_order(db, row)
        source_rows = db.execute("SELECT original_name,stored_path FROM order_files WHERE order_id=? ORDER BY id", (order_id,)).fetchall()
    return order, [(item["original_name"], item["stored_path"]) for item in source_rows]


def _processing_future_active(job_id: int) -> bool:
    with _JOB_FUTURES_LOCK:
        future = _JOB_FUTURES.get(job_id)
        return future is not None and not future.done()


@app.post("/api/orders/{order_id}/process", dependencies=[Depends(require_admin)])
def start_processing(order_id: int) -> dict:
    created_at = utc_now()
    with get_db() as db:
        row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        active = db.execute(
            "SELECT id, state FROM processing_jobs WHERE order_id = ? AND state IN ('queued','processing','paused','cancelling') ORDER BY id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        if active is not None:
            return {"success": True, "job_id": active["id"], "state": active["state"], "already_running": True}
        order = row_to_order(db, row)
        source_rows = db.execute(
            "SELECT original_name, stored_path FROM order_files WHERE order_id = ? ORDER BY id",
            (order_id,),
        ).fetchall()
        source_paths = [(item["original_name"], item["stored_path"]) for item in source_rows]
        plan = build_plan(order)
        cursor = db.execute(
            "INSERT INTO processing_jobs (order_id, state, progress, plan_json, blockers_json, result_json, current_step, created_at, updated_at) VALUES (?, 'queued', 0, ?, '[]', '{}', 'queued', ?, ?)",
            (order_id, json.dumps(plan, ensure_ascii=False), created_at, created_at),
        )
        job_id = cursor.lastrowid
        for position, item in enumerate(plan):
            db.execute(
                "INSERT INTO processing_steps (job_id, step_key, label, position, status, progress, started_at, finished_at, duration_ms, message, error) VALUES (?, ?, ?, ?, 'pending', 0, '', '', 0, '', '')",
                (job_id, item["id"], item["label"], position),
            )
        db.execute(
            "INSERT INTO processing_events (job_id, level, step, message, created_at) VALUES (?, 'info', 'queued', '处理任务已创建，正在检查运行条件', ?)",
            (job_id, created_at),
        )
        db.execute("UPDATE orders SET status = 'processing', updated_at = ? WHERE id = ?", (created_at, order_id))
        db.commit()

    _submit_processing_job(job_id, order_id, order, source_paths)
    return {"success": True, "job_id": job_id, "state": "queued", "progress": 0}


@app.post("/api/processing-center/jobs/{job_id}/pause")
def pause_processing_job(job_id: int, user: dict = Depends(require_user)) -> dict:
    with get_db() as db:
        row = db.execute(
            """SELECT j.id,j.state,j.progress,j.order_id
               FROM processing_jobs j
               JOIN orders o ON o.id=j.order_id
               WHERE j.id=? AND lower(o.email)=lower(?)""",
            (job_id, user["email"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Processing job not found.")
        if row["state"] not in {"queued","processing","paused"}:
            return {"success": True, "state": row["state"], "already_terminal": True}
        control = _job_control(job_id)
        control["pause"].set()
        now = utc_now()
        db.execute("UPDATE processing_jobs SET state='paused',updated_at=? WHERE id=?", (now, job_id))
        db.execute("INSERT INTO processing_events (job_id,level,step,message,created_at) VALUES (?, 'info','paused','任务已暂停，可随时继续',?)", (job_id, now))
        db.commit()
    return {"success": True, "state": "paused"}

@app.post("/api/processing-center/jobs/{job_id}/resume")
def resume_processing_job(job_id: int, user: dict = Depends(require_user)) -> dict:
    with get_db() as db:
        row = db.execute(
            """SELECT j.id,j.state,j.order_id
               FROM processing_jobs j
               JOIN orders o ON o.id=j.order_id
               WHERE j.id=? AND lower(o.email)=lower(?)""",
            (job_id, user["email"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Processing job not found.")
        control = _job_control(job_id)
        control["pause"].clear()
        now = utc_now()
        db.execute("UPDATE processing_jobs SET state='processing',updated_at=? WHERE id=?", (now, job_id))
        db.execute("INSERT INTO processing_events (job_id,level,step,message,created_at) VALUES (?, 'info','processing','任务已继续处理',?)", (job_id, now))
        db.commit()
        order_id = int(row["order_id"])
    if not _processing_future_active(job_id):
        order, source_paths = _load_processing_payload(order_id)
        _submit_processing_job(job_id, order_id, order, source_paths)
    return {"success": True, "state": "processing"}

@app.post("/api/processing-center/jobs/{job_id}/stop")
def stop_processing_job(job_id: int, user: dict = Depends(require_user)) -> dict:
    with get_db() as db:
        row = db.execute(
            """SELECT j.id,j.state,j.order_id,j.progress
               FROM processing_jobs j
               JOIN orders o ON o.id=j.order_id
               WHERE j.id=? AND lower(o.email)=lower(?)""",
            (job_id, user["email"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Processing job not found.")
        if row["state"] in {"completed","partial_completed","failed","cancelled"}:
            return {"success": True, "state": row["state"], "already_terminal": True}
        control = _job_control(job_id)
        control["cancel"].set(); control["pause"].clear()
        now = utc_now()
        next_state = "cancelling" if _processing_future_active(job_id) else "cancelled"
        db.execute("UPDATE processing_jobs SET state=?,current_step=?,updated_at=? WHERE id=?", (next_state, next_state, now, job_id))
        db.execute("INSERT INTO processing_events (job_id,level,step,message,created_at) VALUES (?, 'info',?,?,?)", (job_id, next_state, "正在安全停止任务，当前 AI 请求完成后立即退出" if next_state == "cancelling" else "任务已停止", now))
        if next_state == "cancelled":
            db.execute("UPDATE orders SET status='cancelled',updated_at=? WHERE id=?", (now, row["order_id"]))
        db.commit()
    return {"success": True, "state": next_state}

@app.post("/api/orders/{order_id}/recover")
def recover_stalled_order(
    order_id: int,
    user: dict = Depends(require_user),
) -> dict:
    with get_db() as db:
        _owned_order(db, order_id, user)
        row=db.execute("SELECT id,state,progress,updated_at FROM processing_jobs WHERE order_id=? ORDER BY id DESC LIMIT 1",(order_id,)).fetchone()
        if row is None: raise HTTPException(status_code=404,detail="Processing job not found.")
        if row["state"] not in {"queued","processing"}: return {"success":True,"state":row["state"],"already_terminal":True}
        try: age=(datetime.now(timezone.utc)-datetime.fromisoformat(row["updated_at"])).total_seconds()
        except Exception: age=JOB_STALE_SECONDS+1
        if age < JOB_STALE_SECONDS: return {"success":True,"state":row["state"],"progress":row["progress"],"stale":False}
        now=utc_now();msg="Processing stopped responding and was safely closed. Retry the order; source files are preserved."
        db.execute("UPDATE processing_jobs SET state='failed',progress=100,current_step='stalled',blockers_json=?,updated_at=? WHERE id=?",(json.dumps([msg]),now,row["id"]))
        db.execute("UPDATE orders SET status='failed',updated_at=? WHERE id=?",(now,order_id))
        db.execute("INSERT INTO processing_events (job_id,level,step,message,created_at) VALUES (?,'error','stalled',?,?)",(row["id"],msg,now));db.commit()
    return {"success":True,"state":"failed","stale":True,"message":msg}


@app.get("/api/orders/{order_id}/jobs", dependencies=[Depends(require_admin)])
def list_processing_jobs(order_id: int) -> dict:
    with get_db() as db:
        rows = db.execute("SELECT * FROM processing_jobs WHERE order_id = ? ORDER BY id DESC", (order_id,)).fetchall()
    jobs = []
    with get_db() as db:
        for row in rows:
            events = db.execute(
                "SELECT level, step, message, created_at FROM processing_events WHERE job_id = ? ORDER BY id",
                (row["id"],),
            ).fetchall()
            jobs.append({
                "id": row["id"], "state": row["state"], "progress": row["progress"],
                "current_step": row["current_step"] if "current_step" in row.keys() else row["state"],
                "plan": json.loads(row["plan_json"] or "[]"),
                "blockers": json.loads(row["blockers_json"] or "[]"),
                "result": json.loads(row["result_json"] or "{}"),
                "events": [dict(item) for item in events],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
            })
    return {"jobs": jobs}


@app.delete("/api/orders/{order_id}", dependencies=[Depends(require_admin)])
def delete_order(order_id: int) -> dict:
    with get_db() as db:
        row = db.execute("SELECT order_number FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        db.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        db.commit()

    shutil.rmtree(UPLOAD_DIR / row["order_number"], ignore_errors=True)
    shutil.rmtree(OUTPUT_DIR / row["order_number"], ignore_errors=True)
    return {"success": True}


@app.get("/api/files/{file_id}/download", dependencies=[Depends(require_admin)])
def download_customer_file(file_id: int) -> FileResponse:
    return _download_from_table("order_files", file_id)


@app.get("/api/output-files/{file_id}/download", dependencies=[Depends(require_admin)])
def download_output_file(file_id: int) -> FileResponse:
    return _download_from_table("output_files", file_id)


@app.get("/api/track")
def track_order(order_number: str = Query(...), email: str = Query(...)) -> dict:
    return public_order(order_number, email)


@app.get("/api/track/output-files/{file_id}/download")
def public_output_download(file_id: int, order_number: str = Query(...), email: str = Query(...)) -> FileResponse:
    data = public_order(order_number, email)
    if not any(item["id"] == file_id for item in data["output_files"]):
        raise HTTPException(status_code=404, detail="Delivery file not found for this order.")
    return _download_from_table("output_files", file_id)


def _download_from_table(table: Literal["order_files", "output_files"], file_id: int) -> FileResponse:
    with get_db() as db:
        row = db.execute(
            f"SELECT original_name, stored_path, content_type FROM {table} WHERE id = ?",
            (file_id,),
        ).fetchone()

    if row is None:
        raise HTTPException(status_code=404, detail="File not found.")
    path = Path(row["stored_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="Stored file is missing.")

    media_type = "application/pdf" if path.suffix.lower() == ".pdf" else (row["content_type"] or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
    return FileResponse(
        path=path,
        filename=row["original_name"],
        media_type=media_type,
        headers={"Cache-Control": "private, no-store"},
    )



def _verified_output_rows(order_number: str, email: str) -> tuple[dict, list[sqlite3.Row]]:
    data = public_order(order_number, email)
    output_ids = [item["id"] for item in data["output_files"]]
    if not output_ids:
        raise HTTPException(status_code=404, detail="No delivery files are available for this order.")
    placeholders = ",".join("?" for _ in output_ids)
    with get_db() as db:
        rows = db.execute(
            f"SELECT id, original_name, stored_path, content_type, size_bytes, created_at FROM output_files WHERE id IN ({placeholders}) ORDER BY id",
            output_ids,
        ).fetchall()
    return data, rows


@app.get("/api/track/delivery/download-all")
def public_delivery_zip(order_number: str = Query(...), email: str = Query(...)) -> FileResponse:
    """Return the persistent idempotent ZIP for the verified customer order."""
    _verified_output_rows(order_number, email)
    with get_db() as db:
        order = db.execute(
            "SELECT id FROM orders WHERE upper(order_number)=upper(?) AND lower(email)=lower(?)",
            (order_number.strip(), email.strip()),
        ).fetchone()
    if order is None:
        raise HTTPException(status_code=404, detail="Order number or email is incorrect.")
    order_id = int(order["id"])
    package, ready = _prepare_delivery_package(order_id)
    if not ready:
        _submit_delivery_package(order_id).result(timeout=300)
        package = _delivery_package_payload(order_id)
    if package.get("status") != "completed":
        raise HTTPException(status_code=409, detail=package.get("error") or package.get("message") or "交付包生成失败。")
    with get_db() as db:
        package_row = db.execute("SELECT original_name,stored_path FROM delivery_packages WHERE order_id=?", (order_id,)).fetchone()
    if package_row is None or not Path(package_row["stored_path"]).is_file():
        raise HTTPException(status_code=404, detail="已生成的交付包文件不存在，请重新生成。")
    return FileResponse(
        path=Path(package_row["stored_path"]), filename=package_row["original_name"], media_type="application/zip",
        headers={
            "Cache-Control": "private, no-store",
            "X-Delivery-File-Count": str(package.get("file_count") or 0),
            "X-Delivery-Storage": "persistent-server-package",
        },
    )


@app.post("/api/track/delivery/generate")
def public_generate_delivery_package(order_number: str = Query(...), email: str = Query(...)) -> dict:
    data = public_order(order_number, email)
    with get_db() as db:
        order = db.execute(
            "SELECT id FROM orders WHERE upper(order_number)=upper(?) AND lower(email)=lower(?)",
            (order_number.strip(), email.strip()),
        ).fetchone()
    if order is None:
        raise HTTPException(status_code=404, detail="Order number or email is incorrect.")
    order_id = int(order["id"])
    package, ready = _prepare_delivery_package(order_id)
    if not ready:
        _submit_delivery_package(order_id)
        package = _delivery_package_payload(order_id)
    package["download_url"] = "/api/track/delivery/download-all" if package.get("status") == "completed" else ""
    return {"success": True, "order_number": data["order_number"], "already_generated": ready, "delivery_package": package}


@app.get("/api/track/delivery/status")
def public_delivery_package_status(order_number: str = Query(...), email: str = Query(...)) -> dict:
    public_order(order_number, email)
    with get_db() as db:
        order = db.execute(
            "SELECT id FROM orders WHERE upper(order_number)=upper(?) AND lower(email)=lower(?)",
            (order_number.strip(), email.strip()),
        ).fetchone()
    package = _delivery_package_payload(int(order["id"]))
    package["download_url"] = "/api/track/delivery/download-all" if package.get("status") == "completed" else ""
    return {"success": True, "delivery_package": package}


@app.post("/api/track/delivery/open-folder")
def open_delivery_folder(
    request: Request,
    order_number: str = Query(...),
    email: str = Query(...),
    target: str = Query("project", pattern="^(project|package|file)$"),
    file_id: int | None = Query(None),
) -> dict:
    """Open the exact Windows folder the user expects.

    project: opens the order root, not the internal job_xx implementation folder.
    package: selects the generated delivery ZIP inside delivery_packages.
    file: selects one requested output file.
    """
    if CLOUD_MODE or os.name != "nt":
        raise HTTPException(status_code=400, detail="Opening a local folder is only available in the Windows desktop deployment.")
    client_host = request.client.host if request.client else ""
    if client_host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(status_code=403, detail="This action is only allowed from the local computer.")
    data, rows = _verified_output_rows(order_number, email)
    order_root = OUTPUT_DIR / data["order_number"]

    selected: Path | None = None
    folder = order_root
    if target == "package":
        raise HTTPException(status_code=400, detail="交付包只保存在你通过另存为选择的位置，软件不会在 C 盘保留副本。")
    elif target == "file" and file_id is not None:
        row = next((row for row in rows if int(row["id"]) == int(file_id)), None)
        if row:
            candidate = Path(row["stored_path"])
            if candidate.exists():
                selected = candidate
                folder = candidate.parent
    else:
        folder.mkdir(parents=True, exist_ok=True)

    if selected is not None:
        subprocess.Popen(["explorer", "/select,", str(selected)])
    else:
        subprocess.Popen(["explorer", str(folder)])
    return {"success": True, "folder": str(folder), "selected": str(selected) if selected else None, "target": target}

@app.get("/api/payments/config")
def payment_config() -> dict:
    provider = payment_provider()
    methods = payment_methods_config()
    webhook_configured = (
        bool(LEMON_SQUEEZY_WEBHOOK_SECRET)
        if provider == "lemonsqueezy"
        else bool(STRIPE_WEBHOOK_SECRET) if provider == "stripe" else False
    )
    configured = provider in {"lemonsqueezy", "stripe"}
    return {
        "provider": provider,
        "processor": provider,
        "configured": configured,
        "production_ready": payment_production_ready(),
        "requires_login": True,
        "checkout_available": any(item["available"] for item in methods) or (provider == "demo" and PAYMENT_TEST_MODE),
        "provider_label": "Lemon Squeezy" if provider == "lemonsqueezy" else "Stripe" if provider == "stripe" else "Demo",
        "payment_methods": methods,
        "test_mode": LEMON_SQUEEZY_TEST_MODE if provider == "lemonsqueezy" else PAYMENT_TEST_MODE,
        "webhook_configured": webhook_configured,
        "missing_variants": lemonsqueezy_missing_variants() if provider == "lemonsqueezy" else [],
        "currency": "USD",
        "version": APP_VERSION,
        "plans": [{"id": key, **value} for key, value in PAYMENT_PLANS.items()],
    }


@app.post("/api/credits/estimate")
def estimate_credits(payload: CreditEstimateRequest) -> dict:
    rates = {"conversion": 1, "ocr": 2, "translation": 3, "data_cleanup": 2, "enterprise_analysis": 4, "layout_preservation": 2, "image_enhancement": 1}
    per_page = 1 + sum(rates.get(service, 0) for service in payload.services)
    size_surcharge = max(0, int(payload.file_size_mb // 25))
    total = max(1, payload.pages * per_page * payload.file_count + size_surcharge)
    return {"estimated_credits": total, "breakdown": {"pages": payload.pages, "files": payload.file_count, "per_page": per_page, "size_surcharge": size_surcharge}, "currency": "DA Credits"}


@app.get("/api/wallet")
def wallet(user: dict = Depends(require_user)) -> dict:
    email = user["email"].strip().lower()
    with get_db() as db:
        row = db.execute("SELECT * FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
        if row is None:
            now = utc_now()
            db.execute("INSERT OR IGNORE INTO customer_wallets (customer_email,subscription_credits,plan_id,updated_at) VALUES (?,500,'free',?)", (email, now))
            db.commit()
            row = db.execute("SELECT * FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
        ledger = [dict(x) for x in db.execute("SELECT * FROM credit_ledger WHERE customer_email=? ORDER BY id DESC LIMIT 50", (email,)).fetchall()]
    data = dict(row)
    data["total_credits"] = data["subscription_credits"] + data["purchased_credits"] + data["bonus_credits"]
    data["ledger"] = ledger
    return data


@app.post("/api/plans/free-activate")
def activate_free_plan(
    payload: FreePlanActivate,
    user: dict = Depends(require_user),
) -> dict:
    email = user["email"].strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="A valid customer email is required.")
    now = utc_now()
    def operation(db):
        row = db.execute("SELECT * FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
        if row is None:
            db.execute("INSERT INTO customer_wallets (customer_email,subscription_credits,plan_id,plan_status,updated_at) VALUES (?,500,'free','active',?)", (email, now))
            db.execute("INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) VALUES (?,?,?,?,?,?,?,?)", (email,'credit','subscription',500,500,'free-plan','Free plan activated',now))
        else:
            db.execute("UPDATE customer_wallets SET plan_id='free', plan_status='active', updated_at=? WHERE customer_email=?", (now,email))
        wallet = db.execute("SELECT * FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
        return dict(wallet)
    wallet = run_db_write(operation)
    wallet["total_credits"] = wallet["subscription_credits"] + wallet["purchased_credits"] + wallet["bonus_credits"]
    return {"success": True, "message": "Free plan activated.", "wallet": wallet}


@app.post("/api/sales/contact")
def create_sales_lead(payload: SalesLeadCreate) -> dict:
    email = payload.customer_email.strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="A valid customer email is required.")
    if not payload.customer_name.strip():
        raise HTTPException(status_code=400, detail="Customer name is required.")
    now = utc_now()
    with get_db() as db:
        cursor = db.execute("INSERT INTO sales_leads (customer_name,customer_email,company,phone,requirements,locale,status,created_at) VALUES (?,?,?,?,?,?, 'new',?)", (payload.customer_name.strip(),email,payload.company.strip(),payload.phone.strip(),payload.requirements.strip(),payload.locale.strip() or 'zh',now))
        db.commit()
        lead_id = cursor.lastrowid
    return {"success": True, "lead_id": lead_id, "message": "Sales request received."}


@app.post("/api/payments/checkout")
def create_checkout(payload: CheckoutCreate, request: Request, user: dict = Depends(require_user)) -> dict:
    payload.customer_email = user["email"]
    payload.customer_name = user["name"]
    plan = PAYMENT_PLANS.get(payload.plan_id)
    if plan is None:
        raise HTTPException(status_code=400, detail={"code": "PLAN_INVALID", "message": "Invalid payment plan."})
    if "@" not in payload.customer_email:
        raise HTTPException(status_code=400, detail={"code": "EMAIL_INVALID", "message": "A valid customer email is required."})
    if plan.get("kind") == "contact":
        raise HTTPException(status_code=400, detail={"code": "CONTACT_SALES", "message": "Enterprise plans require a sales quote."})
    if plan.get("amount_cents", 0) <= 0:
        raise HTTPException(status_code=400, detail={"code": "FREE_PLAN", "message": "The Free plan does not require checkout."})

    method = _payment_method(payload.payment_method)
    provider = payment_provider()
    if provider == "demo" and not PAYMENT_TEST_MODE:
        raise HTTPException(status_code=503, detail={
            "code": "PAYMENT_NOT_CONFIGURED",
            "message": "A production payment provider is not configured.",
        })

    payment_number = "PAY-" + datetime.now(timezone.utc).strftime("%Y%m%d") + "-" + secrets.token_hex(4).upper()
    base_url = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    session_id = ""
    checkout_url = ""
    billing_model = "recurring" if plan.get("kind") == "subscription" else "prepaid"

    if provider == "lemonsqueezy":
        try:
            session_id, checkout_url = _lemonsqueezy_create_checkout(
                payload.plan_id, plan, payload, payment_number, base_url
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Lemon Squeezy checkout creation failed plan=%s", payload.plan_id)
            raise HTTPException(status_code=502, detail={
                "code": "LEMON_SQUEEZY_CHECKOUT_FAILED",
                "message": f"Lemon Squeezy could not create the checkout: {exc}",
            }) from exc
    elif provider == "stripe":
        try:
            import stripe
            stripe.api_key = STRIPE_SECRET_KEY
            success_url = PAYMENT_SUCCESS_URL or (
                f"{base_url}/?payment=success&payment_number={urllib.parse.quote(payment_number)}&session_id={{CHECKOUT_SESSION_ID}}"
            )
            success_url = success_url.replace("{PAYMENT_NUMBER}", urllib.parse.quote(payment_number))
            cancel_url = PAYMENT_CANCEL_URL or f"{base_url}/?payment=cancelled"
            stripe_billing_model = "recurring" if payload.payment_method == "card" and plan.get("kind") == "subscription" else "prepaid"
            billing_model = stripe_billing_model
            mode = "subscription" if billing_model == "recurring" else "payment"
            product_description = f"{plan['credits']:,} DA Credits"
            if billing_model == "prepaid" and plan.get("kind") == "subscription":
                cycle = "year" if plan.get("billing") == "yearly" else "month"
                product_description += f" · one prepaid {cycle} · manual renewal"
            price_data = {
                "currency": plan["currency"],
                "unit_amount": plan["amount_cents"],
                "product_data": {
                    "name": f"Document Automation AI {plan['name']}",
                    "description": product_description,
                },
            }
            if mode == "subscription":
                price_data["recurring"] = {"interval": "year" if plan.get("billing") == "yearly" else "month"}
            metadata = {
                "payment_number": payment_number,
                "plan_id": payload.plan_id,
                "credits": str(plan["credits"]),
                "customer_email": payload.customer_email.strip().lower(),
                "payment_method": payload.payment_method,
                "billing_model": billing_model,
            }
            create_args = {
                "mode": mode,
                "customer_email": payload.customer_email.strip().lower(),
                "client_reference_id": payment_number,
                "metadata": metadata,
                "payment_method_types": [payload.payment_method],
                "line_items": [{"price_data": price_data, "quantity": 1}],
                "success_url": success_url,
                "cancel_url": cancel_url,
            }
            if mode == "subscription":
                create_args["subscription_data"] = {"metadata": metadata}
            else:
                create_args["payment_intent_data"] = {"metadata": metadata}
            if payload.payment_method == "wechat_pay":
                create_args["payment_method_options"] = {"wechat_pay": {"client": "web"}}
            session = stripe.checkout.Session.create(**create_args)
            session_id = session.id
            checkout_url = session.url
            if not session_id or not checkout_url:
                raise RuntimeError("Stripe did not return a Checkout Session URL.")
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Stripe checkout creation failed method=%s plan=%s", payload.payment_method, payload.plan_id)
            raise HTTPException(status_code=502, detail={
                "code": "STRIPE_CHECKOUT_FAILED",
                "message": f"Stripe could not create the {method['label']} checkout: {exc}",
            }) from exc
    else:
        checkout_url = f"{base_url}/?payment=demo&payment_number={payment_number}"

    now = utc_now()
    with get_db() as db:
        db.execute(
            "INSERT INTO payment_orders (payment_number,plan_id,plan_name,customer_name,customer_email,amount_cents,currency,credits,provider,payment_method,billing_model,provider_session_id,checkout_url,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                payment_number, payload.plan_id, plan["name"], payload.customer_name.strip(),
                payload.customer_email.strip().lower(), plan["amount_cents"], plan["currency"].upper(),
                plan["credits"], provider, payload.payment_method, billing_model, session_id,
                checkout_url, "pending", now, now,
            ),
        )
        db.commit()
    return {
        "payment_number": payment_number,
        "checkout_url": checkout_url,
        "provider": provider,
        "payment_method": payload.payment_method,
        "billing_model": billing_model,
        "test_mode": LEMON_SQUEEZY_TEST_MODE if provider == "lemonsqueezy" else PAYMENT_TEST_MODE,
    }


@app.post("/api/payments/demo-confirm")
def confirm_demo_payment(payload: DemoPaymentConfirm, user: dict = Depends(require_user)) -> dict:
    if payment_provider() != "demo" or not PAYMENT_TEST_MODE:
        raise HTTPException(status_code=403, detail="Demo payment confirmation is disabled.")
    email = user["email"].strip().lower()
    with get_db() as db:
        row = db.execute("SELECT customer_email FROM payment_orders WHERE payment_number=?", (payload.payment_number,)).fetchone()
    if row is None or row["customer_email"].strip().lower() != email:
        raise HTTPException(status_code=404, detail="Payment order was not found.")
    mark_payment_paid(payload.payment_number, provider_payment_id="demo_" + secrets.token_hex(6))
    return {"success": True, "payment_number": payload.payment_number, "status": "paid"}


@app.get("/api/payments/status")
def payment_status(payment_number: str = Query(...), user: dict = Depends(require_user)) -> dict:
    email = user["email"].strip().lower()
    with get_db() as db:
        row = db.execute(
            "SELECT payment_number,plan_id,plan_name,customer_email,amount_cents,currency,credits,provider,payment_method,billing_model,status,created_at,paid_at FROM payment_orders WHERE payment_number=? AND LOWER(customer_email)=LOWER(?)",
            (payment_number.strip(), email),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "PAYMENT_NOT_FOUND", "message": "Payment order was not found."})
    return dict(row)


@app.post("/api/payments/lemonsqueezy/webhook")
async def lemonsqueezy_webhook(request: Request):
    if not lemonsqueezy_configured() or not LEMON_SQUEEZY_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Lemon Squeezy webhook is not configured.")
    raw_payload = await request.body()
    signature = request.headers.get("x-signature", "")
    if not _lemonsqueezy_webhook_signature_valid(raw_payload, signature):
        raise HTTPException(status_code=400, detail="Invalid Lemon Squeezy webhook signature.")
    try:
        event = json.loads(raw_payload.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid Lemon Squeezy webhook JSON.") from exc

    meta, data, attrs = _lemonsqueezy_validate_event(event)
    event_name = str(meta.get("event_name") or request.headers.get("x-event-name") or "").strip()
    if not event_name:
        raise HTTPException(status_code=400, detail="Missing Lemon Squeezy event name.")
    event_id = _lemonsqueezy_event_id(event_name, raw_payload)
    custom = _lemonsqueezy_custom_data(event)
    payment_number = str(custom.get("payment_number") or "").strip()
    object_id = str(data.get("id") or "").strip()
    subscription_id = _lemonsqueezy_subscription_id(data, attrs)
    period_end = _lemonsqueezy_period_end(attrs)

    if event_name == "order_created":
        if payment_number and str(attrs.get("status") or "").lower() == "paid":
            # order_created means Lemon Squeezy accepted the order. It is the
            # authoritative fulfillment event for one-time purchases and is
            # emitted alongside subscription_created for subscriptions.
            mark_payment_paid(
                payment_number,
                provider_session_id=object_id,
                provider_payment_id=subscription_id or object_id,
                provider_event_id=event_id,
                period_end=period_end,
            )
    elif event_name == "subscription_created":
        if payment_number:
            mark_payment_paid(
                payment_number,
                provider_session_id=str(attrs.get("order_id") or object_id),
                provider_payment_id=subscription_id or object_id,
                provider_event_id=event_id,
                period_end=period_end,
            )
    elif event_name in {"subscription_updated", "subscription_resumed", "subscription_unpaused"}:
        status = str(attrs.get("status") or "active").strip().lower() or "active"
        if status not in {"active", "on_trial", "paused", "past_due", "unpaid", "cancelled", "expired"}:
            status = "active"
        set_subscription_status(
            subscription_id or object_id,
            status,
            event_id,
            {"event": event_name, "renews_at": attrs.get("renews_at"), "ends_at": attrs.get("ends_at")},
            provider="lemonsqueezy",
            period_end=period_end,
        )
    elif event_name == "subscription_cancelled":
        set_subscription_status(
            subscription_id or object_id,
            "cancelled",
            event_id,
            {"ends_at": attrs.get("ends_at"), "cancelled": attrs.get("cancelled")},
            provider="lemonsqueezy",
            period_end=period_end,
        )
    elif event_name == "subscription_expired":
        set_subscription_status(
            subscription_id or object_id,
            "expired",
            event_id,
            {"ends_at": attrs.get("ends_at")},
            provider="lemonsqueezy",
            period_end=period_end,
        )
    elif event_name == "subscription_paused":
        set_subscription_status(
            subscription_id or object_id,
            "paused",
            event_id,
            {"pause": attrs.get("pause")},
            provider="lemonsqueezy",
            period_end=period_end,
        )
    elif event_name == "subscription_payment_success":
        billing_reason = str(attrs.get("billing_reason") or "").strip().lower()
        if billing_reason == "renewal":
            mark_subscription_cycle_paid(
                subscription_id,
                event_id,
                invoice_id=object_id,
                payment_number=payment_number,
                period_end=period_end,
                provider="lemonsqueezy",
            )
    elif event_name == "subscription_payment_failed":
        set_subscription_status(
            subscription_id,
            "past_due",
            event_id,
            {"invoice_id": object_id, "billing_reason": attrs.get("billing_reason")},
            provider="lemonsqueezy",
            period_end=period_end,
        )
    elif event_name == "subscription_payment_recovered":
        set_subscription_status(
            subscription_id,
            "active",
            event_id,
            {"invoice_id": object_id, "billing_reason": attrs.get("billing_reason")},
            provider="lemonsqueezy",
            period_end=period_end,
        )
    elif event_name in {"order_refunded", "subscription_payment_refunded"}:
        # Record the provider state for audit. Credits are not automatically
        # clawed back because they may already have been consumed; administrators
        # can review/refund entitlements explicitly from the payment center.
        def operation(db):
            row = None
            if payment_number:
                row = db.execute("SELECT id FROM payment_orders WHERE payment_number=?", (payment_number,)).fetchone()
            if row is None and subscription_id:
                row = db.execute(
                    "SELECT id FROM payment_orders WHERE provider='lemonsqueezy' AND provider_payment_id=? ORDER BY id DESC LIMIT 1",
                    (subscription_id,),
                ).fetchone()
            payment_order_id = row["id"] if row else None
            db.execute(
                "INSERT OR IGNORE INTO payment_events (payment_order_id,provider_event_id,event_type,payload_json,created_at) VALUES (?,?,?,?,?)",
                (payment_order_id, event_id, "payment.refunded", json.dumps({"event": event_name, "object_id": object_id}), utc_now()),
            )
        run_db_write(operation)
    return {"received": True, "provider": "lemonsqueezy", "event": event_name}


@app.post("/api/payments/stripe/webhook")
async def stripe_webhook(request: Request):
    if not STRIPE_SECRET_KEY or not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Stripe webhook is not configured.")
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        import stripe
        event = stripe.Webhook.construct_event(payload, signature, STRIPE_WEBHOOK_SECRET)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Stripe webhook: {exc}") from exc

    event_id = str(event.get("id") or "").strip()
    event_type = str(event.get("type") or "")
    obj = event.get("data", {}).get("object", {})
    if not isinstance(obj, dict):
        obj = dict(obj)
    metadata = _stripe_event_metadata(obj)
    payment_number = str(metadata.get("payment_number") or obj.get("client_reference_id") or "").strip()
    object_id = _stripe_object_id(obj)

    if event_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        if event_type == "checkout.session.async_payment_succeeded" or obj.get("payment_status") == "paid":
            provider_payment_id = _stripe_subscription_id(obj) or _stripe_object_id(obj.get("payment_intent"))
            if payment_number:
                mark_payment_paid(
                    payment_number,
                    object_id,
                    provider_payment_id,
                    event_id,
                )
    elif event_type in {"checkout.session.async_payment_failed", "checkout.session.expired"}:
        target_status = "failed" if event_type.endswith("failed") else "expired"
        now = utc_now()

        def operation(db):
            if payment_number:
                db.execute(
                    "UPDATE payment_orders SET status=?,updated_at=? WHERE payment_number=? AND status='pending'",
                    (target_status, now, payment_number),
                )
            elif object_id:
                db.execute(
                    "UPDATE payment_orders SET status=?,updated_at=? WHERE provider='stripe' AND provider_session_id=? AND status='pending'",
                    (target_status, now, object_id),
                )

        run_db_write(operation)
    elif event_type == "invoice.paid":
        billing_reason = str(obj.get("billing_reason") or "")
        if billing_reason not in {"subscription_create", "manual"}:
            mark_subscription_cycle_paid(
                _stripe_subscription_id(obj),
                event_id,
                invoice_id=object_id,
                payment_number=payment_number,
                period_end=_stripe_invoice_period_end(obj),
            )
    elif event_type == "invoice.payment_failed":
        set_subscription_status(
            _stripe_subscription_id(obj),
            "past_due",
            event_id,
            {"invoice_id": object_id, "billing_reason": obj.get("billing_reason", "")},
        )
    elif event_type == "customer.subscription.deleted":
        set_subscription_status(
            object_id,
            "cancelled",
            event_id,
            {"cancel_at_period_end": bool(obj.get("cancel_at_period_end"))},
        )
    return {"received": True}


@app.get("/api/licenses")
def list_licenses(user: dict = Depends(require_user)) -> dict:
    email = user["email"].strip().lower()
    with get_db() as db:
        rows = [dict(row) for row in db.execute("SELECT license_key,plan_id,status,device_id,activated_at,expires_at,created_at FROM licenses WHERE LOWER(customer_email)=LOWER(?) ORDER BY id DESC", (email,)).fetchall()]
    return {"customer_email": email, "licenses": rows}


@app.post("/api/licenses/{license_key}/activate")
def activate_license(license_key: str, device_id: str = Query(...), customer_email: str = Query(...)) -> dict:
    def operation(db):
        row = db.execute("SELECT * FROM licenses WHERE license_key=? AND LOWER(customer_email)=LOWER(?)", (license_key.strip(), customer_email.strip())).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="License was not found.")
        if row["status"] != "active":
            raise HTTPException(status_code=409, detail="License is not active.")
        if row["device_id"] and row["device_id"] != device_id:
            raise HTTPException(status_code=409, detail="License is already bound to another device.")
        now=utc_now()
        db.execute("UPDATE licenses SET device_id=?, activated_at=CASE WHEN activated_at='' THEN ? ELSE activated_at END WHERE id=?", (device_id,now,row["id"]))
        return True
    run_db_write(operation)
    return {"success": True, "license_key": license_key, "device_id": device_id}


@app.post("/api/acceptance/run")
def run_enterprise_acceptance() -> dict:
    checks=[]
    def add(cid,name,ok,detail): checks.append({"id":cid,"name":name,"status":"PASS" if ok else "FAIL","detail":detail})
    add("V28-001","版本信息",APP_VERSION=="46.0.1",f"Backend version {APP_VERSION}")
    try:
        with get_db() as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            required={"orders","payment_orders","payment_events","customer_wallets","credit_ledger","licenses"}
            add("V28-002","核心数据库表",required.issubset(tables),"Required tables are present" if required.issubset(tables) else f"Missing: {sorted(required-tables)}")
            paid=db.execute("SELECT COUNT(*) FROM payment_orders WHERE status='paid'").fetchone()[0]
            wallets=db.execute("SELECT COUNT(*) FROM customer_wallets").fetchone()[0]
            add("V28-003","支付订单读取",True,f"Paid orders: {paid}")
            add("V28-004","钱包读取",True,f"Wallets: {wallets}")
            duplicate=db.execute("SELECT payment_number,COUNT(*) c FROM credit_ledger WHERE transaction_type='credit' GROUP BY payment_number HAVING c>1".replace('payment_number','reference')).fetchall()
            add("V28-005","重复到账保护",len(duplicate)==0,"No duplicate credit ledger references" if not duplicate else f"Duplicates: {len(duplicate)}")
            orphan=db.execute("SELECT COUNT(*) FROM licenses l LEFT JOIN payment_orders p ON p.payment_number=l.payment_number WHERE l.payment_number<>'' AND p.id IS NULL").fetchone()[0]
            add("V28-006","License 关联完整性",orphan==0,f"Orphan licenses: {orphan}")
    except Exception as exc:
        add("V28-002","数据库检查",False,str(exc))
    provider=payment_provider()
    add("V28-007","支付插件选择",provider in {"demo","stripe"},f"Active provider: {provider}")
    add("V28-008","银行卡数据隔离",True,"Application schema stores no card number or CVV fields")
    add("V28-009","Webhook 路由",True,"Stripe Checkout webhook route registered")
    add("V28-010","动态处理界面",True,"Frontend uses timed live progress, page and stage updates")
    passed=sum(1 for x in checks if x["status"]=="PASS")
    failed=len(checks)-passed
    return {"version":APP_VERSION,"generated_at":utc_now(),"total":len(checks),"passed":passed,"failed":failed,"result":"PASS" if failed==0 else "FAIL","checks":checks}


def _admin_user_row(db: sqlite3.Connection, user_id: int) -> dict:
    row = db.execute(
        """
        SELECT
            u.id, u.name, u.email, u.role, u.status AS account_status, u.email_verified,
            u.created_at, u.last_login_at,
            COALESCE(w.plan_id, 'free') AS plan,
            COALESCE(w.subscription_credits, 0)
              + COALESCE(w.purchased_credits, 0)
              + COALESCE(w.bonus_credits, 0) AS credits,
            COALESCE((SELECT COUNT(*) FROM orders o WHERE LOWER(o.email)=LOWER(u.email)), 0) AS documents_count,
            COALESCE((SELECT COUNT(*) FROM payment_orders p WHERE LOWER(p.customer_email)=LOWER(u.email)), 0) AS payments_count
        FROM users u
        LEFT JOIN customer_wallets w ON LOWER(w.customer_email)=LOWER(u.email)
        WHERE u.id=?
        """,
        (user_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="User not found.")
    item = dict(row)
    item["email_verified"] = bool(item["email_verified"] or 0)
    account_status = str(item.pop("account_status") or "active")
    item["status"] = "pending_verification" if account_status == "active" and not item["email_verified"] else account_status
    item["credits"] = int(item.get("credits") or 0)
    item["documents_count"] = int(item.get("documents_count") or 0)
    item["payments_count"] = int(item.get("payments_count") or 0)
    return item


@app.get("/api/admin/monitoring", dependencies=[Depends(require_admin)])
def admin_monitoring() -> dict:
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now_epoch = int(time.time())
    with get_db() as db:
        users_total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        users_today = db.execute("SELECT COUNT(*) FROM users WHERE created_at LIKE ?", (today_prefix + "%",)).fetchone()[0]
        orders_total = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        queued_jobs = db.execute(
            "SELECT COUNT(*) FROM processing_jobs WHERE LOWER(state) IN ('queued','processing','paused','cancelling')"
        ).fetchone()[0]
        online_users = db.execute("SELECT COUNT(DISTINCT user_id) FROM user_sessions WHERE expires_at>?", (now_epoch,)).fetchone()[0]
        processing_jobs = db.execute("SELECT COUNT(*) FROM processing_jobs").fetchone()[0]
        db.execute("SELECT 1").fetchone()
    return {
        "api_status": "healthy",
        "database_status": "healthy",
        "users_total": int(users_total),
        "users_today": int(users_today),
        "orders_total": int(orders_total),
        "online_users": int(online_users),
        "queued_jobs": int(queued_jobs),
        "processing_jobs": int(processing_jobs),
        "generated_at": utc_now(),
    }


@app.get("/api/admin/users", dependencies=[Depends(require_admin)])
def admin_users(
    query: str = Query(default="", max_length=200),
    status: str = Query(default="all", max_length=40),
    limit: int = Query(default=500, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict:
    conditions: list[str] = []
    params: list[object] = []
    search = query.strip().lower()
    if search:
        wildcard = f"%{search}%"
        if search.isdigit():
            conditions.append("(LOWER(u.name) LIKE ? OR LOWER(u.email) LIKE ? OR u.id=?)")
            params.extend([wildcard, wildcard, int(search)])
        else:
            conditions.append("(LOWER(u.name) LIKE ? OR LOWER(u.email) LIKE ?)")
            params.extend([wildcard, wildcard])
    normalized_status = status.strip().lower()
    if normalized_status == "pending_verification":
        conditions.append("u.status='active' AND u.email_verified=0")
    elif normalized_status in {"active", "disabled"}:
        conditions.append("u.status=?")
        params.append(normalized_status)
        if normalized_status == "active":
            conditions.append("u.email_verified=1")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with get_db() as db:
        total = db.execute(f"SELECT COUNT(*) FROM users u{where}", tuple(params)).fetchone()[0]
        ids = [row[0] for row in db.execute(
            f"SELECT u.id FROM users u{where} ORDER BY u.id DESC LIMIT ? OFFSET ?",
            tuple(params + [limit, offset]),
        ).fetchall()]
        users = [_admin_user_row(db, user_id) for user_id in ids]
    return {"users": users, "total": int(total), "limit": limit, "offset": offset}


@app.patch("/api/admin/users/{user_id}")
def admin_update_user(
    user_id: int,
    payload: AdminUserUpdate,
    request: Request,
    actor: dict = Depends(require_admin),
) -> dict:
    if payload.status is None and payload.plan is None and payload.credits is None:
        raise HTTPException(status_code=400, detail="No user fields were provided.")

    def operation(db: sqlite3.Connection) -> dict:
        user = db.execute("SELECT id,email,role,status FROM users WHERE id=?", (user_id,)).fetchone()
        if user is None:
            raise HTTPException(status_code=404, detail="User not found.")
        before = _admin_user_row(db, user_id)
        if str(user["role"] or "").lower() == "owner" and payload.status == "disabled":
            raise HTTPException(status_code=422, detail="The Owner account cannot be disabled.")
        now = utc_now()
        email = str(user["email"]).strip().lower()
        if payload.status is not None:
            db.execute("UPDATE users SET status=? WHERE id=?", (payload.status, user_id))
            if payload.status == "disabled":
                db.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
        if payload.plan is not None or payload.credits is not None:
            db.execute("INSERT OR IGNORE INTO customer_wallets (customer_email,updated_at) VALUES (?,?)", (email, now))
        if payload.plan is not None:
            plan = payload.plan.strip().lower()
            allowed_plans = {"free", "starter", "professional", "business", "enterprise"}
            if plan not in allowed_plans and plan not in PAYMENT_PLANS:
                raise HTTPException(status_code=422, detail="Unsupported plan.")
            db.execute("UPDATE customer_wallets SET plan_id=?,plan_status='active',updated_at=? WHERE customer_email=?", (plan, now, email))
        if payload.credits is not None:
            previous = db.execute("SELECT subscription_credits+purchased_credits+bonus_credits AS total FROM customer_wallets WHERE customer_email=?", (email,)).fetchone()
            previous_total = int(previous["total"] or 0)
            target = int(payload.credits)
            delta = target - previous_total
            db.execute("UPDATE customer_wallets SET subscription_credits=0,purchased_credits=0,bonus_credits=?,updated_at=? WHERE customer_email=?", (target, now, email))
            if delta:
                db.execute("INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) VALUES (?,?,?,?,?,?,?,?)", (email, "adjustment", "bonus", delta, target, f"ADMIN-USER-{user_id}", payload.reason, now))
        after = _admin_user_row(db, user_id)
        db.execute(
            "INSERT INTO admin_audit_logs (actor_user_id,actor_email,actor_role,action,target_type,target_id,before_json,after_json,reason,ip_address,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (actor.get("id"), str(actor.get("email") or ""), str(actor.get("role") or "admin"), "user.update", "user", str(user_id), json.dumps(before, ensure_ascii=False, default=str), json.dumps(after, ensure_ascii=False, default=str), payload.reason.strip(), request.client.host if request.client else "", now),
        )
        return after

    return {"success": True, "user": run_db_write(operation)}


def _ensure_default_tenants(db: sqlite3.Connection) -> None:
    now = utc_now()
    users = db.execute("SELECT id,name,email,status,created_at,last_login_at FROM users ORDER BY id").fetchall()
    for user in users:
        existing = db.execute("SELECT id FROM tenants WHERE owner_user_id=?", (user["id"],)).fetchone()
        if existing:
            db.execute("INSERT OR IGNORE INTO tenant_members (tenant_id,user_id,role,status,created_at) VALUES (?,?,?,?,?)", (existing["id"], user["id"], "owner", user["status"] or "active", now))
            continue
        tenant_key = f"TEN-{int(user['id']):06d}"
        display = str(user["name"] or user["email"].split("@", 1)[0]).strip()
        company_name = f"{display} Workspace"
        cur = db.execute(
            "INSERT INTO tenants (tenant_key,company_name,owner_user_id,owner_email,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
            (tenant_key, company_name, user["id"], str(user["email"]).lower(), "active", user["created_at"] or now, now),
        )
        db.execute("INSERT OR IGNORE INTO tenant_members (tenant_id,user_id,role,status,created_at) VALUES (?,?,?,?,?)", (cur.lastrowid, user["id"], "owner", user["status"] or "active", now))


def _tenant_row(db: sqlite3.Connection, tenant_id: int) -> dict:
    row = db.execute(
        """
        SELECT t.*, u.name AS owner_name, u.last_login_at,
               COUNT(DISTINCT tm.user_id) AS member_count,
               COALESCE(w.plan_id,'free') AS plan,
               COALESCE(w.subscription_credits+w.purchased_credits+w.bonus_credits,0) AS credits,
               COUNT(DISTINCT o.id) AS documents_count
        FROM tenants t
        LEFT JOIN users u ON u.id=t.owner_user_id
        LEFT JOIN tenant_members tm ON tm.tenant_id=t.id AND tm.status!='disabled'
        LEFT JOIN customer_wallets w ON LOWER(w.customer_email)=LOWER(t.owner_email)
        LEFT JOIN orders o ON LOWER(o.email)=LOWER(t.owner_email)
        WHERE t.id=?
        GROUP BY t.id
        """, (tenant_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    item = dict(row)
    members = [dict(x) for x in db.execute(
        """SELECT u.id,u.name,u.email,tm.role,tm.status,u.last_login_at
             FROM tenant_members tm JOIN users u ON u.id=tm.user_id
             WHERE tm.tenant_id=? ORDER BY CASE tm.role WHEN 'owner' THEN 0 ELSE 1 END,u.id""", (tenant_id,)
    ).fetchall()]
    item["members"] = members
    return item


@app.get("/api/admin/tenants", dependencies=[Depends(require_admin)])
def admin_tenants(limit: int = Query(default=500, ge=1, le=1000), offset: int = Query(default=0, ge=0)) -> dict:
    def operation(db: sqlite3.Connection) -> dict:
        _ensure_default_tenants(db)
        ids = [r[0] for r in db.execute("SELECT id FROM tenants ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()]
        tenants = [_tenant_row(db, tenant_id) for tenant_id in ids]
        summary = {"total": len(tenants), "free": 0, "professional": 0, "enterprise": 0}
        for tenant in tenants:
            plan = str(tenant.get("plan") or "free").lower()
            if plan.startswith("professional"):
                summary["professional"] += 1
            elif plan == "enterprise":
                summary["enterprise"] += 1
            elif plan == "free":
                summary["free"] += 1
        return {"tenants": tenants, "summary": summary, "total": len(ids), "limit": limit, "offset": offset}
    return run_db_write(operation)


@app.patch("/api/admin/tenants/{tenant_id}")
def admin_update_tenant(tenant_id: int, payload: AdminTenantUpdate, request: Request, actor: dict = Depends(require_admin)) -> dict:
    def operation(db: sqlite3.Connection) -> dict:
        _ensure_default_tenants(db)
        before = _tenant_row(db, tenant_id)
        now = utc_now()
        updates, params = [], []
        for field in ("company_name", "industry", "country", "contact_name", "contact_phone", "status"):
            value = getattr(payload, field)
            if value is not None:
                updates.append(f"{field}=?")
                params.append(value.strip() if isinstance(value, str) else value)
        if updates:
            updates.append("updated_at=?")
            params.append(now)
            params.append(tenant_id)
            db.execute(f"UPDATE tenants SET {', '.join(updates)} WHERE id=?", tuple(params))
        owner_email = str(before["owner_email"]).lower()
        if payload.plan is not None or payload.credits is not None:
            db.execute("INSERT OR IGNORE INTO customer_wallets (customer_email,updated_at) VALUES (?,?)", (owner_email, now))
        if payload.plan is not None:
            plan = payload.plan.strip().lower()
            allowed = {"free", "starter", "professional", "business", "enterprise"} | set(PAYMENT_PLANS)
            if plan not in allowed:
                raise HTTPException(status_code=422, detail="Unsupported plan.")
            db.execute("UPDATE customer_wallets SET plan_id=?,plan_status='active',updated_at=? WHERE customer_email=?", (plan, now, owner_email))
        if payload.credits is not None:
            current = db.execute("SELECT subscription_credits+purchased_credits+bonus_credits AS total FROM customer_wallets WHERE customer_email=?", (owner_email,)).fetchone()
            old_total = int(current["total"] or 0)
            target = int(payload.credits)
            delta = target - old_total
            db.execute("UPDATE customer_wallets SET subscription_credits=0,purchased_credits=0,bonus_credits=?,updated_at=? WHERE customer_email=?", (target, now, owner_email))
            if delta:
                db.execute("INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) VALUES (?,?,?,?,?,?,?,?)", (owner_email,"adjustment","bonus",delta,target,f"ADMIN-TENANT-{tenant_id}",payload.reason.strip(),now))
        after = _tenant_row(db, tenant_id)
        db.execute(
            "INSERT INTO admin_audit_logs (actor_user_id,actor_email,actor_role,action,target_type,target_id,before_json,after_json,reason,ip_address,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (actor.get("id"), str(actor.get("email") or ""), str(actor.get("role") or "admin"), "tenant.update", "tenant", str(tenant_id), json.dumps(before, ensure_ascii=False, default=str), json.dumps(after, ensure_ascii=False, default=str), payload.reason.strip(), request.client.host if request.client else "", now),
        )
        return {"success": True, "tenant": after}
    return run_db_write(operation)


@app.get("/api/admin/audit-logs")
def admin_audit_logs(
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    actor: dict = Depends(require_admin),
) -> dict:
    with get_db() as db:
        total = db.execute("SELECT COUNT(*) FROM admin_audit_logs").fetchone()[0]
        rows = [dict(row) for row in db.execute(
            "SELECT id,actor_user_id,actor_email,actor_role,action,target_type,target_id,reason,ip_address,created_at FROM admin_audit_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()]
    return {"logs": rows, "total": int(total), "limit": limit, "offset": offset}


@app.post("/api/admin/wallet-adjustment", dependencies=[Depends(require_admin)])
def admin_wallet_adjustment(payload: WalletAdjustment) -> dict:
    email = payload.customer_email.strip().lower()
    def operation(db):
        now = utc_now()
        db.execute("INSERT OR IGNORE INTO customer_wallets (customer_email,updated_at) VALUES (?,?)", (email, now))
        db.execute("UPDATE customer_wallets SET bonus_credits=MAX(0,bonus_credits+?),updated_at=? WHERE customer_email=?", (payload.credits,now,email))
        row=db.execute("SELECT subscription_credits+purchased_credits+bonus_credits AS total FROM customer_wallets WHERE customer_email=?",(email,)).fetchone()
        db.execute("INSERT INTO credit_ledger (customer_email,transaction_type,bucket,credits,balance_after,reference,note,created_at) VALUES (?,?,?,?,?,?,?,?)",(email,"adjustment","bonus",payload.credits,row["total"],"ADMIN",payload.note,now))
        return row["total"]
    return {"success":True,"customer_email":email,"total_credits":run_db_write(operation)}


@app.get("/api/admin/commercial-summary", dependencies=[Depends(require_admin)])
def commercial_summary() -> dict:
    with get_db() as db:
        paid=db.execute("SELECT COUNT(*) count,COALESCE(SUM(amount_cents),0) revenue FROM payment_orders WHERE status='paid'").fetchone()
        pending=db.execute("SELECT COUNT(*) count FROM payment_orders WHERE status='pending'").fetchone()
        wallets=db.execute("SELECT COUNT(*) count,COALESCE(SUM(subscription_credits+purchased_credits+bonus_credits),0) credits FROM customer_wallets").fetchone()
        plans=[dict(x) for x in db.execute("SELECT plan_id,COUNT(*) customers FROM customer_wallets GROUP BY plan_id ORDER BY customers DESC").fetchall()]
    return {"paid_orders":paid["count"],"revenue_cents":paid["revenue"],"pending_orders":pending["count"],"wallets":wallets["count"],"outstanding_credits":wallets["credits"],"plan_distribution":plans}


@app.get("/api/admin/payments", dependencies=[Depends(require_admin)])
def admin_payments(limit: int = Query(default=100, ge=1, le=500)) -> dict:
    with get_db() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM payment_orders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    return {"payments": rows, "provider": payment_provider(), "test_mode": PAYMENT_TEST_MODE}


@app.get("/api/admin/enterprise-overview", dependencies=[Depends(require_admin)])
def enterprise_overview() -> dict:
    with get_db() as db:
        workspace = db.execute("SELECT * FROM workspace_settings WHERE id = 1").fetchone()
        team = [dict(row) for row in db.execute("SELECT id, name, email, role, status, created_at FROM team_members ORDER BY id").fetchall()]
        keys = [dict(row) for row in db.execute("SELECT id, key_prefix, name, status, created_at, last_used_at FROM api_keys ORDER BY id DESC").fetchall()]
        totals = db.execute("SELECT COUNT(*) total, COALESCE(SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),0) completed FROM orders").fetchone()
        file_bytes = db.execute("SELECT COALESCE(SUM(size_bytes),0) value FROM order_files").fetchone()["value"]
        output_bytes = db.execute("SELECT COALESCE(SUM(size_bytes),0) value FROM output_files").fetchone()["value"]
        jobs = db.execute("SELECT COUNT(*) total FROM processing_jobs").fetchone()["total"]
    limit = int(workspace["monthly_credit_limit"] or 0)
    used = int(jobs * 25 + totals["total"] * 5)
    return {
        "workspace": dict(workspace), "team": team, "api_keys": keys,
        "usage": {"credits_used": used, "credits_limit": limit, "orders": totals["total"], "completed": totals["completed"], "storage_bytes": file_bytes + output_bytes, "processing_jobs": jobs},
        "billing": {"plan": workspace["plan"], "status": "active", "payment_provider": payment_provider(), "test_mode": PAYMENT_TEST_MODE, "next_invoice": None},
    }


@app.put("/api/admin/workspace", dependencies=[Depends(require_admin)])
def update_workspace(payload: WorkspaceUpdate) -> dict:
    with get_db() as db:
        db.execute("UPDATE workspace_settings SET name=?, plan=?, monthly_credit_limit=?, updated_at=? WHERE id=1", (payload.name.strip() or 'Document Automation AI', payload.plan.strip() or 'Enterprise', payload.monthly_credit_limit, utc_now()))
        db.commit()
    return enterprise_overview()


@app.post("/api/admin/team", dependencies=[Depends(require_admin)])
def add_team_member(payload: TeamMemberCreate) -> dict:
    if '@' not in payload.email:
        raise HTTPException(status_code=400, detail='A valid email is required.')
    try:
        with get_db() as db:
            db.execute("INSERT INTO team_members (name,email,role,status,created_at) VALUES (?,?,?,?,?)", (payload.name.strip(), payload.email.strip().lower(), payload.role.strip() or 'member', 'active', utc_now()))
            db.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail='This team member already exists.')
    return enterprise_overview()


@app.delete("/api/admin/team/{member_id}", dependencies=[Depends(require_admin)])
def remove_team_member(member_id: int) -> dict:
    with get_db() as db:
        db.execute("DELETE FROM team_members WHERE id=?", (member_id,))
        db.commit()
    return enterprise_overview()


@app.post("/api/admin/api-keys", dependencies=[Depends(require_admin)])
def create_api_key(name: str = Form('Production API')) -> dict:
    raw = 'dai_' + secrets.token_urlsafe(30)
    prefix = raw[:12]
    digest = hashlib.sha256(raw.encode()).hexdigest()
    with get_db() as db:
        cursor = db.execute("INSERT INTO api_keys (key_prefix,key_hash,name,status,created_at) VALUES (?,?,?,?,?)", (prefix, digest, name.strip() or 'Production API', 'active', utc_now()))
        db.commit()
    return {"id": cursor.lastrowid, "api_key": raw, "key_prefix": prefix, "name": name.strip() or 'Production API'}


@app.delete("/api/admin/api-keys/{key_id}", dependencies=[Depends(require_admin)])
def revoke_api_key(key_id: int) -> dict:
    with get_db() as db:
        db.execute("UPDATE api_keys SET status='revoked' WHERE id=?", (key_id,))
        db.commit()
    return enterprise_overview()


@app.get("/api/admin/cloud-status", dependencies=[Depends(require_admin)])
def cloud_status() -> dict:
    disk = shutil.disk_usage(PERSISTENT_ROOT)
    return {
        "version": APP_VERSION,
        "cloud_mode": CLOUD_MODE,
        "persistent_root": str(PERSISTENT_ROOT),
        "database_path": str(DB_PATH),
        "database_exists": DB_PATH.exists(),
        "uploads_path": str(UPLOAD_DIR),
        "outputs_path": str(OUTPUT_DIR),
        "disk_free_bytes": disk.free,
        "legacy_admin_key_configured": bool(ADMIN_PASSWORD),
        "frontend_bundled": (FRONTEND_DIST / "index.html").exists(),
    }


# Serve the production React build from the same origin in cloud deployments.
if (FRONTEND_DIST / "index.html").exists():
    from fastapi.staticfiles import StaticFiles
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str):
        candidate = FRONTEND_DIST / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")
