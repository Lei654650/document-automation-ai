"""Check ordinary workspace uploads against a local fixture suite, without starting a server."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import socket
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]

GROUPS = {
    "01_Word": ".docx",
    "02_Excel": ".xlsx",
    "03_PPT": ".pptx",
    "04_PDF": ".pdf",
    "05_ScanPDF": ".pdf",
    "06_Image": ".png",
    "07_CSV": ".csv",
    "08_ZIP": ".zip",
}


def disable_external_network() -> None:
    def local(host: str | None) -> bool:
        if host in (None, "localhost"):
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def guarded_connect(connect):
        def call(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6) and not local(address[0]):
                raise RuntimeError("External connections are disabled for this check.")
            return connect(sock, address)
        return call

    getaddrinfo = socket.getaddrinfo

    def guarded_lookup(host, *args, **kwargs):
        if not local(host):
            raise RuntimeError("External DNS lookups are disabled for this check.")
        return getaddrinfo(host, *args, **kwargs)

    socket.socket.connect = guarded_connect(socket.socket.connect)
    socket.socket.connect_ex = guarded_connect(socket.socket.connect_ex)
    socket.getaddrinfo = guarded_lookup


async def call_api(app, method, path, body=b"", content_type="application/octet-stream", *, headers=None, raw=False):
    """Send one HTTP-shaped request directly to the ASGI app."""
    path, _, query = path.partition("?")
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "scheme": "http", "method": method,
        "path": path, "raw_path": quote(path).encode("ascii"), "root_path": "", "query_string": query.encode("ascii"),
        "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 50000),
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"content-type", content_type.encode("ascii")),
            (b"content-length", str(len(body)).encode("ascii")),
            *((key.lower().encode("ascii"), value.encode("ascii")) for key, value in (headers or {}).items()),
        ],
    }
    started = False
    status = 0
    response = bytearray()
    finished = asyncio.Event()

    async def receive():
        nonlocal started
        if not started:
            started = True
            return {"type": "http.request", "body": body, "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        if message["type"] == "http.response.body":
            response.extend(message.get("body", b""))
            if not message.get("more_body", False):
                finished.set()

    await asyncio.wait_for(app(scope, receive, send), timeout=90)
    return status, bytes(response) if raw else json.loads(response)


def multipart(parts):
    boundary = f"dai-fixture-{uuid.uuid4().hex}"
    result = bytearray()
    for field, name, data in parts:
        if name is not None and any(char in name for char in '\r\n"'):
            raise ValueError("Unsupported fixture name")
        disposition = f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"'
        if name is not None:
            disposition += f'; filename="{name}"\r\nContent-Type: application/octet-stream'
        result.extend((disposition + "\r\n\r\n").encode("utf-8"))
        result.extend(data)
        result.extend(b"\r\n")
    result.extend(f"--{boundary}--\r\n".encode("ascii"))
    return bytes(result), f"multipart/form-data; boundary={boundary}"


async def verify(app_module, fixtures: dict[str, Path]) -> None:
    app = app_module.app
    app.dependency_overrides[app_module.require_user] = lambda: {
        "id": 1, "email": "offline-fixture@example.invalid", "role": "user"
    }
    async with app.router.lifespan_context(app):
        body, kind = multipart([("files", path.name, path.read_bytes()) for path in fixtures.values()])
        status, response = await call_api(app, "POST", "/api/workspace/analyze", body, kind)
        assert status == 200 and response["success"] and response["started_processing"] is False, status
        analysis = response["analysis"]
        assert analysis["uploaded_file_count"] == len(fixtures)
        assert analysis["expanded_file_count"] > len(fixtures)
        print(f"Analyzed {len(fixtures)} input files: {analysis['expanded_file_count']} documents after ZIP expansion.")
        print("Detected formats:", ", ".join(analysis["input_formats"]))

        archive = fixtures["08_ZIP"]
        body, kind = multipart([("file", archive.name, archive.read_bytes())])
        status, response = await call_api(app, "POST", "/api/uploads/inspect-archive", body, kind)
        assert status == 200 and response["file_count"] > 1, status
        print(f"ZIP inspection listed {response['file_count']} documents.")

        excel = fixtures["02_Excel"]
        data = excel.read_bytes()
        info = json.dumps({"filename": excel.name, "size_bytes": len(data), "content_type": "application/octet-stream"})
        status, response = await call_api(app, "POST", "/api/uploads/init", info.encode(), "application/json")
        assert status == 200, status
        path = f"/api/uploads/{response['upload_id']}"
        assert (await call_api(app, "POST", f"{path}/complete"))[0] == 409
        assert (await call_api(app, "PUT", f"{path}/chunks/0", data))[0] == 200
        assert (await call_api(app, "POST", f"{path}/complete"))[0] == 200
        assert (app_module.UPLOAD_SESSION_DIR / response["upload_id"] / "payload.bin").read_bytes() == data
        print("Chunk upload preserves all bytes and refuses incomplete completion.")

        body, kind = multipart([("files", "empty.xlsx", b"")])
        status, response = await call_api(app, "POST", "/api/workspace/analyze", body, kind)
        assert status == 400, f"Empty workbook was not rejected (HTTP {status})."
        assert "empty" in str(response.get("detail", "")).lower()
        body, kind = multipart([
            ("files", "empty.xlsx", b""),
            ("name", None, b"Offline Fixture"),
            ("email", None, b"offline-fixture@example.invalid"),
            ("services", None, b'["conversion"]'),
        ])
        status, response = await call_api(app, "POST", "/api/orders", body, kind)
        assert status == 400 and "empty" in str(response.get("detail", "")).lower(), status
        print("Empty workbook rejected during analysis and direct order submission.")


def verify_pdf_split(source: Path, output: Path) -> None:
    from pypdf import PdfReader
    from app.engines.job_engine import run_local_job

    with source.open("rb") as stream:
        pages = len(PdfReader(stream).pages)
    assert pages >= 4, "PDF fixture must have at least four pages."
    split = {"enabled": True, "mode": "ranges", "ranges": f"1-2,3-{pages}", "keep_original": False}
    result = run_local_job(
        {
            "order_number": "OFFLINE-WORKSPACE-PDF-SPLIT",
            "services": ["conversion"],
            "translation": {"enabled": False, "language_mode": "none"},
            "conversion": {"formats": ["original"], "output_strategy": "preserve", "pdf_split": split,
                           "options": {"pdf_split": split}},
            "ai_analysis": {"files": [{"name": source.name, "format": "PDF", "details": {"pages": pages}}],
                            "total_pages": pages},
        },
        [(source.name, str(source))],
        output,
    )
    assert result["state"] == "completed" and result["failure_count"] == 0, result["state"]
    parts = []
    for item in result["outputs"]:
        with Path(item["path"]).open("rb") as stream:
            parts.append(len(PdfReader(stream).pages))
    assert parts == [2, pages - 2], parts
    print(f"PDF split reopened successfully: {pages} pages → {parts[0]} + {parts[1]} pages.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=ROOT / "Enterprise_Test_Suite")
    parser.add_argument("--scratch", type=Path, help="Writable directory for temporary test data")
    args = parser.parse_args()
    fixtures = {folder: next(iter(sorted((args.fixtures / folder).glob(f"*{suffix}"))), None)
                for folder, suffix in GROUPS.items()}
    missing = [folder for folder, path in fixtures.items() if path is None]
    if missing:
        raise SystemExit(f"Missing test samples in: {', '.join(missing)}")
    if (ROOT / "backend" / ".env").exists():
        raise SystemExit("Run this check from a development copy without backend/.env.")

    sys.path.insert(0, str(ROOT / "backend"))
    disable_external_network()
    with tempfile.TemporaryDirectory(prefix="dai-workspace-check-", dir=args.scratch) as isolated:
        for flag in ("VERCEL", "VERCEL_ENV", "AWS_LAMBDA_FUNCTION_NAME", "OWNER_EMAIL", "ADMIN_EMAIL"):
            os.environ.pop(flag, None)
        os.environ.update(APP_DATA_DIR=isolated, APP_ENV="testing", CLOUD_MODE="false")
        from app import main as app_module

        assert app_module.PERSISTENT_ROOT == Path(isolated).resolve()
        asyncio.run(verify(app_module, fixtures))
        verify_pdf_split(fixtures["04_PDF"], Path(isolated) / "split-output")


if __name__ == "__main__":
    main()
