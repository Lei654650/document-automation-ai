"""Verify DAI's local analysis, job and download APIs using read-only fixtures."""

from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener, install_opener

from check_workspace_flow import ROOT, call_api, disable_external_network, multipart


EMAIL = "offline-delivery@example.invalid"
MARKER = "[KIEM THU] "


class OfflineTranslations:
    """A structural test double, not a translation model."""

    settings = {"provider": "offline-fixture"}
    persistent_cache_hits = 0

    def __init__(self, source_language="auto", target_language="vi", **_):
        self.source_language_code = source_language
        self.target_language_code = target_language

    def translate(self, text):
        return MARKER + text

    def translate_many(self, texts):
        return [self.translate(text) for text in texts]

    def usage_summary(self):
        return {"provider": "offline-fixture", "providers_used": ["offline-fixture"]}


def configure_offline_runtime(runtime: str, *, ollama_model: str | None = None):
    if (ROOT / "backend" / ".env").exists():
        raise SystemExit("Run from the development copy without backend/.env.")
    sys.path.insert(0, str(ROOT / "backend"))
    for key in list(os.environ):
        if key in {"VERCEL", "VERCEL_ENV", "AWS_LAMBDA_FUNCTION_NAME", "OWNER_EMAIL", "ADMIN_EMAIL", "ADMIN_PASSWORD"} or key.startswith(
            ("STRIPE_", "LEMON_SQUEEZY_", "SMTP_", "GOOGLE_", "OPENAI_", "DEEPSEEK_", "PAYMENT_",
             "GEMINI_", "CLAUDE_", "AZURE_OPENAI_", "OPENROUTER_", "TRANSLATION_")
        ):
            os.environ.pop(key, None)
    os.environ.update(
        APP_DATA_DIR=runtime, APP_ENV="development", CLOUD_MODE="false",
        TRANSLATION_PROVIDER="none", EMAIL_VERIFICATION_DEV_CODE_ENABLED="true",
        ENFORCE_CREDITS="true", FREE_SIGNUP_CREDITS="500", LOG_LEVEL="WARNING",
    )
    os.environ.setdefault("OMP_THREAD_LIMIT", "2")
    disable_external_network()
    if ollama_model:
        # Use the existing OpenAI-compatible client only on a fixed loopback
        # endpoint. Never inherit a proxy, provider account or cloud failover.
        install_opener(build_opener(ProxyHandler({})))
        os.environ.update(
            TRANSLATION_PROVIDER="openai", OPENAI_API_KEY="offline-acceptance-only",
            OPENAI_BASE_URL="http://127.0.0.1:11434/v1", OPENAI_MODEL=ollama_model,
            TRANSLATION_TIMEOUT_SECONDS="110", TRANSLATION_FILE_AI_BUDGET_SECONDS="120",
            BATCH_TRANSLATION_MAX_WORKERS="1", TRANSLATION_FILE_WORKERS="1",
        )

    from app import main
    from app.engines import job_engine
    from app.engines.translation_engine import TranslationCapability, load_settings

    assert main.PERSISTENT_ROOT == Path(runtime).resolve() and main.LOCAL_DEVELOPMENT
    assert not any((main.SMTP_HOST, main.PAYMENT_TEST_MODE, main.LEMON_SQUEEZY_API_KEY, main.STRIPE_SECRET_KEY))
    if ollama_model:
        settings = load_settings()
        assert settings["base_url"] == "http://127.0.0.1:11434/v1"
        assert settings["routing"]["configured_providers"] == ["openai"]
        return main
    main.translation_capability = job_engine.translation_capability = lambda: TranslationCapability(
        "offline-fixture", True, "test", "structural-marker", "", "Local delivery test double"
    )
    main.translation_public_settings = lambda: {"capability": {"configured": True, "provider": "offline-fixture"}}
    job_engine.TranslationClient = OfflineTranslations
    return main


async def call_json(app, method, path, payload, headers=None):
    return await call_api(
        app, method, path, json.dumps(payload).encode(), "application/json", headers=headers,
    )


async def create_test_account(app):
    account = {"email": EMAIL, "device_fingerprint": "offline-delivery-fixture"}
    status, registered = await call_json(app, "POST", "/api/auth/register", {
        **account, "name": "Local Delivery Fixture", "password": "LocalFixture9!",
    })
    assert status == 200 and registered["delivery"] == "local", status
    status, verified = await call_json(app, "POST", "/api/auth/email-verification/confirm", {
        **account, "code": registered["development_code"],
    })
    assert status == 200, status
    return {"Authorization": f"Bearer {verified['token']}"}


async def checked_downloads(main, job_meta, *, allow_failed=False):
    app = main.app
    job_id = job_meta["processing_job"]["job_id"]
    with main._JOB_FUTURES_LOCK:
        future = main._JOB_FUTURES.get(job_id)
    if future is not None:
        await asyncio.to_thread(future.result, timeout=180)
    params = urlencode({"order_number": job_meta["order_number"], "email": EMAIL})
    status, tracked = await call_api(app, "GET", f"/api/track?{params}")
    assert status == 200, status
    result = tracked["processing_job"]["result"]
    if allow_failed and tracked["status"] == "failed":
        assert not tracked["output_files"], "Failed job published a file."
        return {}, result
    assert tracked["status"] in {"completed", "partial_completed"}, (tracked["status"], result.get("failures"))
    status, _ = await call_api(app, "POST", f"/api/track/delivery/generate?{params}")
    assert status == 200, status
    status, package = await call_api(app, "GET", f"/api/track/delivery/download-all?{params}", raw=True)
    assert status == 200, status
    artifacts = {}
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        assert archive.testzip() is None
        assert len(archive.namelist()) == len(tracked["output_files"]) == result["successful_output_count"]
        for item in tracked["output_files"]:
            status, raw = await call_api(app, "GET", f"/api/track/output-files/{item['id']}/download?{params}", raw=True)
            assert status == 200 and len(raw) == item["size_bytes"]
            assert raw == archive.read(item["original_name"])
            artifacts[item["original_name"]] = raw
    print(f"Tracking, individual downloads and ZIP agree ({len(artifacts)} outputs; {tracked['status']}).")
    return artifacts, result


def verify_workbook(source: Path, output: bytes):
    from lxml import etree
    from openpyxl import load_workbook
    import warnings

    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    watched = {"f", "tableParts", "mergeCells", "dataValidations", "conditionalFormatting", "extLst", "drawing"}
    counts = dict.fromkeys(sorted(watched), 0)
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(io.BytesIO(output)) as after:
        assert set(before.namelist()) == set(after.namelist())
        for name in before.namelist():
            if not re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name):
                if name not in {"xl/styles.xml", "xl/sharedStrings.xml"}:
                    assert before.read(name) == after.read(name), name
                continue
            old, new = (etree.fromstring(archive.read(name)) for archive in (before, after))
            cells = lambda sheet: {cell.get("r"): cell for cell in sheet.iter(ns + "c")}
            assert cells(old).keys() == cells(new).keys(), name
            for name_ in watched:
                a = [etree.tostring(node, method="c14n") for node in old.iter(ns + name_)]
                b = [etree.tostring(node, method="c14n") for node in new.iter(ns + name_)]
                assert a == b, (name, name_)
                counts[name_] += len(a)
            for coordinate, cell in cells(old).items():
                if cell.find(ns + "f") is not None:
                    assert etree.tostring(cell, method="c14n") == etree.tostring(cells(new)[coordinate], method="c14n")
    with warnings.catch_warnings():
        # openpyxl warns what a save would discard; this check only reads.
        warnings.filterwarnings("ignore", message=r"(Unknown|Conditional Formatting) extension is not supported.*")
        pair = (load_workbook(source), load_workbook(io.BytesIO(output)))
    try:
        original, delivered = (book.worksheets[0]["C2"] for book in pair)
        assert delivered.value == f"{original.value}\n{MARKER}{original.value}"
        assert delivered.alignment.wrap_text
    finally:
        for book in pair:
            book.close()
    print("XLSX: bilingual same-cell write-back reopened; structures unchanged:", counts)


def verify_word(source: Path, output: bytes):
    from docx import Document
    from docx.oxml.ns import qn

    original = Document(source)
    result = Document(io.BytesIO(output))
    assert len(original.sections) == len(result.sections)
    assert len(original.paragraphs) == len(result.paragraphs)
    assert len(original.tables) == len(result.tables)
    assert len(original.inline_shapes) == len(result.inline_shapes)
    assert result.paragraphs[0].text.split("\n") == [original.paragraphs[0].text, MARKER + original.paragraphs[0].text]
    assert result.sections[0].header.paragraphs[0].text.startswith(original.sections[0].header.paragraphs[0].text + "\n")
    assert result.sections[0].footer.paragraphs[0].text.startswith(original.sections[0].footer.paragraphs[0].text + "\n")
    assert [node.get(qn("w:type")) for node in original.element.body.xpath('.//w:br[@w:type="page"]')] == [
        node.get(qn("w:type")) for node in result.element.body.xpath('.//w:br[@w:type="page"]')
    ]
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(io.BytesIO(output)) as after:
        assert set(before.namelist()) == set(after.namelist())
    print(f"DOCX: {len(result.paragraphs)} body paragraphs, {len(result.tables)} tables; headers, footers and explicit page breaks preserved.")


def verify_slides(source: Path, output: bytes):
    from pptx import Presentation

    original = Presentation(source)
    result = Presentation(io.BytesIO(output))
    dimensions = lambda prs: (prs.slide_width, prs.slide_height)
    structure = lambda prs: [
        (slide.slide_id, [(s.shape_id, s.left, s.top, s.width, s.height, s.shape_type) for s in slide.shapes])
        for slide in prs.slides
    ]
    assert dimensions(original) == dimensions(result)
    assert structure(original) == structure(result)
    for old, new in zip(original.slides, result.slides):
        assert new.shapes[0].text.startswith(old.shapes[0].text + "\v" + MARKER)
        for a, b in zip((s.table for s in old.shapes if s.has_table), (s.table for s in new.shapes if s.has_table)):
            assert (len(a.rows), len(a.columns)) == (len(b.rows), len(b.columns))
    print(f"PPTX: {len(result.slides)} slides, {sum(len(slide.shapes) for slide in result.slides)} shapes; order, coordinates, text and tables checked.")


def verify_ocr_artifacts(pdf, images, artifacts, result):
    import fitz
    from docx import Document

    outputs = {item["source_name"]: item for item in result["outputs"]}
    if pdf.name not in outputs:
        assert any(
            failure["source_name"] == pdf.name and failure["step"] in {"ocr", "translation"}
            for failure in result["failures"]
        ), result
        print("OCR PDF: every page is below the OCR quality gate; no deliverable generated.")
    else:
        record = outputs[pdf.name]
        with fitz.open(pdf) as source, fitz.open(stream=artifacts[record["name"]], filetype="pdf") as output:
            groups = record["pdf_logical_page_groups"]
            assert len(groups) == len(source) and [i for group in groups for i in group] == list(range(len(output)))
            for page, group in zip(source, groups):
                original_images = {image["digest"] for image in page.get_image_info(hashes=True)}
                copied_images = {image["digest"] for image in output[group[0]].get_image_info(hashes=True)}
                assert original_images and original_images <= copied_images
            print(f"OCR PDF: {len(source)} source pages in order; {len(output)} output pages including continuations.")
        for page in record["ocr_pages"]:
            print(f"  Page {page['page']}: {page['lines']} lines, {len(page['low_confidence_lines'])} below 70, mean {page['mean_confidence']}/100")
    for image in images:
        if image.name not in outputs:
            assert any(failure["source_name"] == image.name and failure["step"] == "ocr" for failure in result["failures"])
            print(f"  Image {image.name}: no deliverable; OCR failure reported.")
            continue
        record = outputs[image.name]
        docx = Document(io.BytesIO(artifacts[record["name"]]))
        reading = record["ocr_reading"]
        assert len(docx.inline_shapes) == 1 and reading["lines"] > 0
        assert any(p.text.strip() for p in docx.paragraphs)
        lines = len(reading["low_confidence_lines"])
        if lines:
            assert any(item["source_name"] == image.name and item["format"] == "ocr_quality" for item in result["failures"])
        print(f"  Image {image.name}: {reading['lines']} lines, {lines} below 70, mean {reading['mean_confidence']}/100")


def file_digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


async def verify(main, fixtures: Path):
    app = main.app
    paths = [next(iter(sorted((fixtures / folder).glob(f"*{suffix}"))))
             for folder, suffix in (("02_Excel", ".xlsx"), ("01_Word", ".docx"), ("03_PPT", ".pptx"))]
    pdf = next(iter(sorted((fixtures / "05_ScanPDF").glob("*.pdf"))))
    images = sorted((fixtures / "06_Image").glob("*.png"))
    assert images, "No OCR image fixtures found."
    originals = {path: file_digest(path) for path in (*paths, pdf, *images)}
    async with app.router.lifespan_context(app):
        headers = await create_test_account(app)
        body, kind = multipart([("files", path.name, path.read_bytes()) for path in paths])
        status, plan = await call_api(app, "POST", "/api/workspace/analyze", body, kind, headers=headers)
        assert status == 200 and not plan["started_processing"] and plan["analysis"]["expanded_file_count"] == len(paths)
        with closing(main.get_db()) as db:
            assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
            credits_before = main._wallet_total(db, EMAIL)
        fields = {
            "name": "Local Delivery Fixture", "email": EMAIL, "services": json.dumps(["translation", "conversion"]),
            "translation_json": json.dumps({
                "enabled": True, "language_mode": "bilingual", "bilingual_layout": "vertical-source-first",
                "source_language": "auto", "targets": ["vi"],
            }),
            "conversion_json": json.dumps({"formats": ["original"], "output_strategy": "preserve",
                                          "options": {"preserve_cell_coordinates": True}}),
        }
        body, kind = multipart([("files", path.name, path.read_bytes()) for path in paths]
                               + [(key, None, value.encode()) for key, value in fields.items()])
        status, job = await call_api(app, "POST", "/api/orders", body, kind, headers=headers)
        assert status == 200, job
        office, result = await checked_downloads(main, job)
        assert result["failure_count"] == 0 and len(office) == len(paths)
        for check, path in zip((verify_workbook, verify_word, verify_slides), paths):
            check(path, next(raw for filename, raw in office.items() if Path(filename).suffix == path.suffix))

        body, kind = multipart([("files", pdf.name, pdf.read_bytes())])
        status, plan = await call_api(app, "POST", "/api/workspace/analyze", body, kind, headers=headers)
        assert status == 200 and plan["recommendation"]["ocr_required"] and plan["recommendation"]["ocr_available"], plan
        ids = []
        for path in (pdf, *images):
            data = path.read_bytes()
            status, meta = await call_json(app, "POST", "/api/uploads/init", {"filename": path.name, "size_bytes": len(data)}, headers)
            assert status == 200, status
            upload = f"/api/uploads/{meta['upload_id']}"
            chunk = 2 * 1024 * 1024
            for index, offset in enumerate(range(0, len(data), chunk)):
                assert (await call_api(app, "PUT", f"{upload}/chunks/{index}", data[offset:offset + chunk], headers=headers))[0] == 200
            assert (await call_api(app, "POST", f"{upload}/complete", headers=headers))[0] == 200
            ids.append(meta["upload_id"])
        status, job = await call_json(app, "POST", "/api/orders/from-uploads", {
            "name": fields["name"], "email": EMAIL,
            "upload_ids": ids, "services": ["ocr"], "translation": {"enabled": False},
            "conversion": {"output_strategy": "preserve"},
        }, headers)
        assert status == 200, job
        ocr, result = await checked_downloads(main, job)
        verify_ocr_artifacts(pdf, images, ocr, result)
        with closing(main.get_db()) as db:
            assert db.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM credit_reservations WHERE status='settled'").fetchone()[0] == 2
            assert main._wallet_total(db, EMAIL) < credits_before
    for path, digest in originals.items():
        assert file_digest(path) == digest
    print("E-drive source checksums unchanged. Only local test-account Credits were used; zero payments.")


def serve(main, port: int) -> None:
    """Optional short-lived browser check using synthetic inputs only."""
    from threading import Timer
    from fastapi.staticfiles import StaticFiles
    import uvicorn

    dist = ROOT / "frontend" / "dist"
    if not (dist / "index.html").exists():
        raise SystemExit("Build the frontend before using --serve.")
    main.app.mount("/", StaticFiles(directory=dist, html=True), name="offline-test-ui")
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning"))
    timeout = Timer(600, setattr, (server, "should_exit", True))
    timeout.daemon = True
    timeout.start()
    print(f"Local test UI: http://127.0.0.1:{port} (stops after 10 minutes)", flush=True)
    try:
        server.run()
    finally:
        timeout.cancel()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixtures", type=Path)
    mode.add_argument("--serve", type=int, metavar="PORT", help="Serve a disposable loopback UI for synthetic fixtures")
    parser.add_argument("--scratch", type=Path, help="Writable directory for temporary test data")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="dai-delivery-check-", dir=args.scratch) as runtime:
        app_module = configure_offline_runtime(runtime)
        try:
            if args.serve:
                serve(app_module, args.serve)
            else:
                asyncio.run(verify(app_module, args.fixtures))
        finally:
            app_module._JOB_EXECUTOR.shutdown()
            app_module._DELIVERY_EXECUTOR.shutdown()
            gc.collect()


if __name__ == "__main__":
    main()
