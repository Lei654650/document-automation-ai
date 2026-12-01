"""Run actual offline translation and OCR against known acceptance answers."""

from __future__ import annotations

import argparse
import asyncio
import gc
import io
import json
import os
import re
import tempfile
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

from check_delivery_flow import EMAIL, checked_downloads, configure_offline_runtime, create_test_account, file_digest
from check_workspace_flow import call_api, multipart


@dataclass(frozen=True)
class Case:
    id: str
    source: str
    required: tuple[str, ...]


VI_EXCEL = (
    Case("deadline-items", "在 30 天内完成 3 项验收检查。", (
        r"30\s*ngày", r"3\s*(?:hạng mục|mục|lần kiểm tra|lần nghiệm thu)", r"nghiệm thu",
    )),
    Case("unit-price-total", "采购 2 台伺服电机，每台 12,500,000 VND，合计 25,000,000 VND。", (
        r"2\s+(?:cái |máy |chiếc )?(?:động cơ|motor|mô[- ]?tơ) servo",
        r"(?:mỗi|một|đơn giá).{0,40}12[., ]500[., ]000\s*VND",
        r"tổng.{0,24}25[., ]000[., ]000\s*VND",
    )),
    Case("warranty-and-quantity", "设备 EQ-012 的保修期为 12 个月，采购量为 2 台。", (
        r"\bEQ-012\b", r"bảo hành.{0,40}12\s*tháng", r"2\s*(?:máy|cái|chiếc|thiết bị)",
    )),
    Case("plc-input", "X030 气缸IO输入_原点", (r"\bX030\b", r"đầu vào", r"xi lanh", r"(?:vị trí|điểm) gốc")),
)
VI_WORD = (
    Case("negation", "安全门未关闭时，禁止启动设备。", (
        r"(?:không được|không cho phép|cấm).{0,35}khởi động", r"cửa an toàn.{0,15}chưa (?:được )?đóng",
    )),
    Case("document-date", "供方须于 2026-12-15 前提交报告，报告编号 QAR-042。", (
        r"trước.{0,20}2026-12-15", r"(?:nộp|gửi|trình).{0,30}báo cáo", r"\bQAR-042\b",
    )),
)
EN_PPT = (
    Case("working-days-and-prohibition", "到货后 10 个工作日内完成验收；未通过验收不得投入生产。", (
        r"within\s+10\s+(?:working|business)\s+days", r"(?:arrival|delivery|receipt)",
        r"(?:shall|must|may)\s+not|cannot|do not", r"acceptance|inspection", r"production",
    )),
)
EN_PDF = Case("rated-pressure-versus-drop", "额定压力为 0.60 MPa，允许压降不得超过 0.03 MPa。", (
    r"rated pressure.{0,28}0\.60?\s*MPa",
    r"pressure drop.{0,32}(?:not exceed|no more than|must be below|at most).{0,8}0\.03\s*MPa",
))

ZH_SCAN = ("设备编号 EQ-012", "交付数量 24 台", "额定压力 0.60 MPa")
VI_SCAN = ("Mã thiết bị EQ-012", "Số lượng giao hàng 24 máy", "Áp suất danh định 0.60 MPa")
EN_SCAN = ("Serial number EQ-012", "Amount 12,500,000 VND")
E_ROW = re.compile(
    r"\bLine\s*(\d\d)\s*:\s*Equipment\s+(EQ-\d{3})\s*;?\s*value\s*=\s*(\d+\.\d)\s*;?\s*status\s*=\s*(PASS)\b",
)


def build_office_inputs(root: Path, excel_source: Path, word_source: Path, ppt_source: Path):
    import fitz
    from docx import Document
    from openpyxl import Workbook, load_workbook
    from openpyxl.drawing.image import Image as SheetImage
    from PIL import Image, ImageDraw
    from pptx import Presentation
    from pptx.util import Inches, Pt

    with closing(load_workbook(excel_source, read_only=True)) as book:
        excel_excerpt = book.worksheets[0]["C2"].value
    word_excerpt = next(p.text for p in Document(word_source).paragraphs if p.text.startswith("中文：设备编号"))
    slide_excerpt = Presentation(ppt_source).slides[0].shapes[1].text_frame.paragraphs[0].text
    excel_cases = (*VI_EXCEL, Case("e-bom-excerpt", excel_excerpt, (
        r"linh kiện|bộ phận|thành phần|phần tử|chi tiết", r"tự động hóa", r"\b1\b",
    )))
    word_cases = (*VI_WORD, Case("e-word-excerpt", word_excerpt, (
        r"\bEQ-001\b", r"độ chính xác", r"chu kỳ|nhịp", r"an toàn", r"truy xuất|truy vết",
    )))
    ppt_cases = (*EN_PPT, Case("e-slide-excerpt", slide_excerpt, (r"KPI 1-1", r"OEE\s*70\s*%", r"Chinese", r"Vietnamese")))

    picture = root / "local-mark.png"
    mark = Image.new("RGB", (102, 40), "white")
    ImageDraw.Draw(mark).rectangle((4, 4, 93, 35), outline="navy", width=4)
    mark.save(picture)

    xlsx = root / "01_acceptance_vi.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.column_dimensions["A"].width = 111
    sheet.column_dimensions["B"].width = 18
    sheet.column_dimensions["C"].width = 18
    for i, case in enumerate(excel_cases, 1):
        sheet.cell(i, 1, case.source)
    sheet["B2"], sheet["C2"], sheet["D2"] = 2, 12_500_000, "=B2*C2"
    sheet["C2"].number_format = '#,##0" VND"'
    sheet["B8"] = "X030"
    sheet.merge_cells("B8:C8")
    sheet.add_image(SheetImage(picture), "B10")
    book.save(xlsx)
    book.close()

    docx = root / "02_acceptance_vi.docx"
    document = Document()
    document.sections[0].header.paragraphs[0].text = "质量验收记录"
    for case in word_cases:
        paragraph = document.add_paragraph()
        paragraph.add_run(case.source).bold = True
    document.add_picture(str(picture))
    document.sections[0].footer.paragraphs[0].text = "设备验收归档"
    document.save(docx)

    pptx = root / "03_acceptance_en.pptx"
    presentation = Presentation()
    presentation.slide_width, presentation.slide_height = Inches(13.33), Inches(7.5)
    for case in ppt_cases:
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        textbox = slide.shapes.add_textbox(Inches(0.8), Inches(1.0), Inches(11.7), Inches(2.0))
        textbox.text_frame.word_wrap = True
        paragraph = textbox.text_frame.paragraphs[0]
        paragraph.text = case.source
        paragraph.font.size = Pt(24)
        slide.shapes.add_picture(str(picture), Inches(0.8), Inches(5.5))
    presentation.save(pptx)

    pdf = root / "04_acceptance_en.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_htmlbox(fitz.Rect(48, 42, 550, 190), EN_PDF.source)
        doc.save(pdf)
    return [xlsx, docx, pptx, pdf], [excel_cases, word_cases, ppt_cases, (EN_PDF,)]


def write_scan(root: Path, name: str, groups) -> Path:
    from PIL import Image, ImageDraw, ImageFont

    canvas = Image.new("RGB", (1800, 1100), "white")
    draw = ImageDraw.Draw(canvas)
    y = 100
    for lines, font_name in groups:
        font = ImageFont.truetype(font_name, 52)
        for line in lines:
            draw.text((100, y), line, fill="black", font=font)
            y += 98
    path = root / name
    canvas.save(path)
    return path


async def run_order(main, headers, paths, services, translation, *, allow_failed=True):
    app = main.app
    files = [("files", path.name, path.read_bytes()) for path in paths]
    body, kind = multipart(files)
    status, analysis = await call_api(app, "POST", "/api/workspace/analyze", body, kind, headers=headers)
    assert status == 200 and not analysis["started_processing"]
    fields = {
        "name": "Local Delivery Fixture",
        "email": EMAIL,
        "services": json.dumps(services),
        "translation_json": json.dumps(translation),
        "conversion_json": json.dumps({
            "output_strategy": "preserve", "formats": ["original"],
            "options": {"preserve_cell_coordinates": True},
        }),
    }
    body, kind = multipart(files + [(key, None, value.encode()) for key, value in fields.items()])
    status, job = await call_api(app, "POST", "/api/orders", body, kind, headers=headers)
    assert status == 200, (status, job.get("detail"))
    return await checked_downloads(main, job, allow_failed=allow_failed)


def recognized_docx(data: bytes) -> str:
    from docx import Document

    document = Document(io.BytesIO(data))
    assert len(document.inline_shapes) == 1
    lines = [paragraph.text for paragraph in document.paragraphs]
    assert "Original scan" in lines
    return "\n".join(lines[:lines.index("Original scan")])


def exact_records(text: str, fixture_number: int) -> int:
    return len({
        int(row) for row, code, value, _ in E_ROW.findall(text)
        if 1 <= int(row) <= 45 and code == f"EQ-{fixture_number:03d}" and value == f"{100+(int(row)-1)/10:.1f}"
    })


async def check_e_scans(main, headers, images, pdf):
    import fitz
    from PIL import Image
    from app.engines.ocr_engine import capability

    artifacts, result = await run_order(main, headers, [*images, pdf], ["ocr"], {"enabled": False})
    outputs = {row["source_name"]: row for row in result.get("outputs", [])}
    counts = []
    for path in images:
        index = int(path.name[:2])
        row = outputs.get(path.name)
        count = exact_records(recognized_docx(artifacts[row["name"]]), index) if row else 0
        counts.append({
            "fixture": path.name, "exact": count, "total": 45, "delivered": bool(row),
            "clear_control": index == 5,
        })
    pdf_row = outputs.get(pdf.name)
    pdf_pages = None
    if pdf_row:
        with fitz.open(pdf) as source, fitz.open(stream=artifacts[pdf_row["name"]], filetype="pdf") as delivered:
            pdf_pages = {
                "source_pages": source.page_count, "delivered_pages": delivered.page_count,
                "preserved_images": sum(
                    bool(page.get_images(full=True)) for page in delivered
                ),
                "warnings": pdf_row.get("ocr_warnings") or [],
            }
    clear = next(row for row in counts if row["clear_control"])
    degraded = [row for row in counts if not row["clear_control"]]
    passed = (
        clear["delivered"] and clear["exact"] >= 44
        and not any(row["delivered"] for row in degraded)
        and pdf_row is None
    )
    return {
        "passed": passed,
        "language_packs": list(capability().languages), "records": counts,
        "pdf_delivered": bool(pdf_row), "pdf": pdf_pages,
        "job_state": result.get("state"),
        "criteria": (
            "The clear scan must be delivered with at least 44/45 exact records; "
            "each rotated or blurred scan must be blocked; the all-unreadable PDF must be blocked."
        ),
    }


async def check_clear_scans(main, headers, source, delivery, tessdata, zh_font, latin_font):
    from app.engines.ocr_engine import capability

    if tessdata:
        os.environ["TESSDATA_PREFIX"] = str(tessdata.resolve())
    packs = capability().languages
    if not {"chi_sim", "vie", "eng"} <= set(packs):
        return {"passed": False, "reason": "chi_sim, vie and eng are required", "language_packs": list(packs)}
    examples = [
        ("ocr_zh.png", [(ZH_SCAN, zh_font)]),
        ("ocr_vi.png", [(VI_SCAN, latin_font)]),
        ("ocr_zh_vi_en.png", [(ZH_SCAN, zh_font), (VI_SCAN, latin_font), (EN_SCAN, latin_font)]),
    ]
    images = [write_scan(source, name, groups) for name, groups in examples]
    artifacts, result = await run_order(main, headers, images, ["ocr"], {"enabled": False})
    outputs = {row["source_name"]: row for row in result.get("outputs", [])}

    def normalize(line):
        return re.sub(r"\s+", "", unicodedata.normalize("NFC", line))

    checks = []
    for name, groups in examples:
        expected = [normalize(line) for lines, _ in groups for line in lines]
        row = outputs.get(name)
        text = recognized_docx(artifacts[row["name"]]) if row else ""
        actual = [normalize(line) for line in text.splitlines() if line.strip()]
        if row:
            (delivery / row["name"]).write_bytes(artifacts[row["name"]])
        checks.append({
            "fixture": name, "passed": actual == expected,
            "exact_lines": sum(a == b for a, b in zip(actual, expected)),
            "expected_lines": len(expected), "reading": row.get("ocr_reading") if row else None,
        })
    return {"passed": all(row["passed"] for row in checks), "language_packs": list(packs), "cases": checks}


def check_cases(cases, delivered, target_code, *, bilingual):
    from app.engines.translation_integrity import critical_content_issues

    checks = []
    for case, text in zip(cases, delivered, strict=True):
        prefix = case.source + "\n"
        source_intact = not bilingual or bool(text and text.startswith(prefix))
        target = text[len(prefix):].strip() if bilingual and source_intact else (text or "").strip()
        missing = [pattern for pattern in case.required if not re.search(pattern, target, re.IGNORECASE | re.DOTALL)]
        issues = list(critical_content_issues(case.source, target, target_code))
        checks.append({
            "case": case.id, "source": case.source, "target": target,
            "source_intact": source_intact, "missing_checks": missing, "critical_issues": issues,
            "passed": bool(target) and source_intact and target != case.source and not missing and not issues
            and not re.search(r"[\u3400-\u9fff]", target),
        })
    return checks


def check_office(paths, cases, artifacts):
    import fitz
    from docx import Document
    from openpyxl import load_workbook
    from pptx import Presentation

    formats = []
    for source, examples in zip(paths, cases, strict=True):
        target_code = "vi" if source.suffix in {".xlsx", ".docx"} else "en"
        export = artifacts.get(f"{source.stem}_{target_code}{source.suffix}")
        structure = False
        values = [None] * len(examples)
        if export and source.suffix == ".xlsx":
            with closing(load_workbook(io.BytesIO(export))) as workbook, ZipFile(source) as before, ZipFile(io.BytesIO(export)) as after:
                sheet = workbook.active
                structure = (
                    (sheet["B2"].value, sheet["C2"].value, sheet["D2"].value) == (2, 12_500_000, "=B2*C2")
                    and sheet["C2"].number_format == '#,##0" VND"'
                    and sheet["B8"].value == "X030" and str(sheet.merged_cells) == "B8:C8"
                    and before.read("xl/media/image1.png") == after.read("xl/media/image1.png")
                    and all(sheet.cell(i, 1).alignment.wrap_text for i in range(1, len(examples) + 1))
                )
                values = [sheet.cell(i, 1).value for i in range(1, len(examples) + 1)]
        elif export and source.suffix == ".docx":
            document = Document(io.BytesIO(export))
            structure = (
                document.sections[0].header.paragraphs[0].text.startswith("质量验收记录\n")
                and document.sections[0].footer.paragraphs[0].text.startswith("设备验收归档\n")
                and len(document.inline_shapes) == 1 and len(document.paragraphs) == len(examples) + 1
                and all(p.runs[0].bold for p in document.paragraphs[:len(examples)])
            )
            values = [p.text for p in document.paragraphs[:len(examples)]]
        elif export and source.suffix == ".pptx":
            original, delivered = Presentation(source), Presentation(io.BytesIO(export))
            shapes = lambda p: [[(s.left, s.top, s.width, s.height) for s in slide.shapes] for slide in p.slides]
            structure = shapes(original) == shapes(delivered)
            values = [slide.shapes[0].text for slide in delivered.slides]
        elif export and source.suffix == ".pdf":
            with fitz.open(stream=export, filetype="pdf") as doc:
                lower = doc[0].rect
                lower.y0 = lower.height / 2
                structure = len(doc) == 1 and "0.60 MPa" in doc[0].get_text()
                values = [" ".join(doc[0].get_text(clip=lower).splitlines())]
        check = check_cases(examples, values, target_code, bilingual=target_code == "vi")
        formats.append({
            "fixture": source.name, "passed": structure and all(row["passed"] for row in check),
            "structure": structure, "checks": check,
        })
    return formats


async def verify(main, args, output: Path):
    paths = [next(iter(sorted((args.fixtures / folder).glob(f"*{suffix}"))))
             for folder, suffix in (("02_Excel", ".xlsx"), ("01_Word", ".docx"), ("03_PPT", ".pptx"))]
    pdf = next(iter(sorted((args.fixtures / "05_ScanPDF").glob("*.pdf"))))
    images = sorted((args.fixtures / "06_Image").glob("*.png"))
    assert len(images) == 6, "Expected the six Enterprise OCR fixtures."
    originals = {path: file_digest(path) for path in (*paths, pdf, *images)}
    source, delivery = output / "test-inputs", output / "test-outputs"
    source.mkdir()
    delivery.mkdir()
    inputs, cases = build_office_inputs(source, *paths)
    async with main.app.router.lifespan_context(main.app):
        headers = await create_test_account(main.app)
        results = {"model": args.model}
        results["e_scan_ocr"] = await check_e_scans(main, headers, images, pdf)
        results["clean_ocr"] = await check_clear_scans(
            main, headers, source, delivery, args.tessdata, args.zh_font, args.latin_font,
        )
        (output / "ocr.json").write_text(json.dumps({
            key: results[key] for key in ("e_scan_ocr", "clean_ocr")
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        downloadable = {}
        results["translation_jobs"] = []
        for subset, target, mode in ((inputs[:2], "vi", "bilingual"), (inputs[2:3], "en", "single"), (inputs[3:], "en", "bilingual")):
            files, job = await run_order(main, headers, subset, ["translation"], {
                "enabled": True, "source_language": "auto", "targets": [target],
                "language_mode": mode, "bilingual_layout": "vertical-source-first",
            })
            downloadable.update(files)
            results["translation_jobs"].append({
                "target": target, "mode": mode, "state": job.get("state"),
                "failures": job.get("failures"), "usage": job.get("translation_usage"),
            })
        for filename, data in downloadable.items():
            (delivery / filename).write_bytes(data)
        results["translation"] = check_office(inputs, cases, downloadable)
        with closing(main.get_db()) as db:
            assert db.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 0
    assert all(file_digest(path) == digest for path, digest in originals.items())
    results["passed"] = results["e_scan_ocr"]["passed"] and results["clean_ocr"]["passed"] and all(
        item["passed"] for item in results["translation"]
    )
    (output / "acceptance.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Acceptance gates {'passed' if results['passed'] else 'did not all pass'}; report: {output / 'acceptance.json'}")
    return 0 if results["passed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="A new writable directory outside the fixture suite")
    parser.add_argument("--model", default="qwen2.5:7b", help="Already-installed local Ollama model")
    parser.add_argument("--tessdata", type=Path, help="Optional multilingual packs for the synthetic scans")
    parser.add_argument("--zh-font", default="C:/Windows/Fonts/msyh.ttc")
    parser.add_argument("--latin-font", default="C:/Windows/Fonts/arial.ttf")
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.is_relative_to(args.fixtures.resolve()):
        parser.error("Place reports outside the read-only fixture suite.")
    with tempfile.TemporaryDirectory(prefix="dai-quality-acceptance-", dir=args.scratch) as runtime:
        app = configure_offline_runtime(runtime, ollama_model=args.model)
        with urlopen("http://127.0.0.1:11434/api/tags", timeout=5) as response:
            assert args.model in {row["name"] for row in json.load(response)["models"]}, "Install the local model first."
        output.mkdir(exist_ok=False, parents=True)
        try:
            return asyncio.run(verify(app, args, output))
        finally:
            app._JOB_EXECUTOR.shutdown()
            app._DELIVERY_EXECUTOR.shutdown()
            gc.collect()


if __name__ == "__main__":
    raise SystemExit(main())
