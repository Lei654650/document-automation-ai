from pathlib import Path
from zipfile import ZipFile

import fitz
import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as SheetImage
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from app.engines import job_engine as engine
from app.engines import ocr_engine
from app.engines.ocr_engine import OcrReading


class BilingualFixture:
    target_language_code = "vi"
    bilingual_layout = "vertical"
    output_options = {"language_mode": "bilingual", "preserve_cell_coordinates": True}

    def translate(self, text):
        return f"Target: {text}"

    def translate_many(self, texts):
        return [self.translate(text) for text in texts]


def test_excel_plain_string_formula_cache_and_extension_namespaces(tmp_path):
    ns = engine._XLSX_NS
    mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    vendor = "urn:fixture:excel"
    pic = tmp_path / "sample.png"
    Image.new("RGB", (24, 20), "green").save(pic)
    base = tmp_path / "base.xlsx"
    source = tmp_path / "source.xlsx"
    out = tmp_path / "delivery.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = "Component description"
    sheet.merge_cells("A1:B1")
    sheet["A2"] = 15.75
    sheet["A2"].number_format = "0.00"
    sheet["C1"] = '="Formula label"'
    sheet.add_image(SheetImage(pic), "D2")
    workbook.save(base)
    worksheet = "xl/worksheets/sheet1.xml"
    with ZipFile(base) as original, ZipFile(source, "w") as modified:
        root = etree.fromstring(original.read(worksheet))
        sheet_xml = etree.Element(root.tag, nsmap={**root.nsmap, "mc": mc, "fx": vendor})
        sheet_xml.extend(list(root))
        sheet_xml.set(f"{{{mc}}}Ignorable", "fx")
        extension = etree.SubElement(sheet_xml, ns + "extLst")
        node = etree.SubElement(extension, ns + "ext", uri="urn:fixture:condition")
        etree.SubElement(node, f"{{{vendor}}}condition").text = "Keep exactly"
        for cell in sheet_xml.iter(ns + "c"):
            if cell.get("r") == "A1":
                inline = cell.find(ns + "is")
                value = inline.findtext(ns + "t")
                cell.remove(inline)
                cell.set("t", "str")
                etree.SubElement(cell, ns + "v").text = value
            elif cell.get("r") == "C1":
                cell.set("t", "str")
                cell.find(ns + "v").text = "Cached string"
        for name in original.namelist():
            modified.writestr(name, etree.tostring(sheet_xml) if name == worksheet else original.read(name))

    assert engine._translate_xlsx(source, out, BilingualFixture(), None) == 1
    with ZipFile(source) as old, ZipFile(out) as new:
        assert set(old.namelist()) == set(new.namelist())
        for name in new.namelist():
            if name.startswith(("xl/media/", "xl/drawings/")):
                assert old.read(name) == new.read(name)
        root = etree.fromstring(new.read(worksheet))
        assert root.get(f"{{{mc}}}Ignorable") == "fx" and root.nsmap["fx"] == vendor
        assert root.findtext(f".//{{{vendor}}}condition") == "Keep exactly"
        cells = {cell.get("r"): cell for cell in root.iter(ns + "c")}
        assert cells["C1"].findtext(ns + "f") == '"Formula label"'
        assert cells["C1"].findtext(ns + "v") == "Cached string"
        assert cells["A2"].findtext(ns + "v") == "15.75"
    with pytest.warns(UserWarning, match="Unknown extension"):
        reopened = load_workbook(out)
    try:
        assert reopened.active["A1"].value == "Component description\nTarget: Component description"
        assert reopened.active["A1"].alignment.wrap_text
        assert reopened.active["A2"].number_format == "0.00"
        assert {str(merge) for merge in reopened.active.merged_cells.ranges} == {"A1:B1"}
    finally:
        reopened.close()


def test_excel_columns_refuse_a_workbook_with_formulas(tmp_path):
    source = tmp_path / "formula.xlsx"
    out = tmp_path / "delivery.xlsx"
    workbook = Workbook()
    workbook.active.append(["Source label", "=SUM(2,3)"])
    workbook.save(source)
    with pytest.raises(RuntimeError, match="not safe for this workbook"):
        engine._translate_xlsx(source, out, BilingualFixture(), None, {
            "language_mode": "bilingual", "bilingual_layout": "columns", "preserve_cell_coordinates": False,
        })
    assert not out.exists()


def test_word_bilingual_keeps_runs_picture_page_field_and_header_parts(tmp_path):
    pic = tmp_path / "sample.png"
    Image.new("RGB", (24, 24), "orange").save(pic)
    source, out = tmp_path / "source.docx", tmp_path / "delivery.docx"
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("Source ").bold = True
    paragraph.add_run("caption").italic = True
    document.add_picture(str(pic))
    document.sections[0].header.paragraphs[0].text = "Header label"
    footer = document.sections[0].footer.paragraphs[0]
    footer.add_run("Page ")
    number = OxmlElement("w:fldSimple")
    number.set(qn("w:instr"), "PAGE")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "7"
    run.append(text)
    number.append(run)
    footer._p.append(number)
    document.save(source)

    engine._translate_docx(source, out, BilingualFixture(), None)
    result = Document(out)
    first, second, translation = result.paragraphs[0].runs
    assert (first.text, first.bold, second.text, second.italic) == ("Source ", True, "caption", True)
    assert translation.text == "\nTarget: Source caption"
    assert len(result.inline_shapes) == 1
    footer = result.sections[0].footer.paragraphs[0]
    assert footer._p.xpath(".//w:fldSimple/@w:instr") == ["PAGE"]
    assert footer._p.xpath(".//w:fldSimple//w:t")[0].text == "7"
    with ZipFile(source) as a, ZipFile(out) as b:
        assert set(a.namelist()) == set(b.namelist())
        assert a.read("word/media/image1.png") == b.read("word/media/image1.png")


def test_pptx_bilingual_preserves_group_and_image_geometry(tmp_path):
    pic = tmp_path / "sample.png"
    Image.new("RGB", (20, 20), "navy").save(pic)
    source, out = tmp_path / "source.pptx", tmp_path / "delivery.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    group = slide.shapes.add_group_shape()
    shape = group.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
    paragraph = shape.text_frame.paragraphs[0]
    run = paragraph.add_run()
    run.text, run.font.bold = "Source ", True
    run = paragraph.add_run()
    run.text, run.font.italic = "caption", True
    picture = slide.shapes.add_picture(str(pic), Inches(5), Inches(1))
    presentation.save(source)

    assert engine._translate_pptx(source, out, BilingualFixture(), None) == 1
    reopened = Presentation(out)
    new_group, new_picture = reopened.slides[0].shapes
    assert new_picture.image.blob == picture.image.blob
    assert (new_group.left, new_group.top, new_group.width, new_group.height) == (group.left, group.top, group.width, group.height)
    new_paragraph = new_group.shapes[0].text_frame.paragraphs[0]
    assert new_paragraph.text == "Source caption\vTarget: Source caption"
    assert new_paragraph.runs[0].font.bold and new_paragraph.runs[1].font.italic


def test_ocr_confidence_is_grouped_by_recognized_line_only():
    reading = ocr_engine._reading_from_tsv({
        "text": ["", "Equipment", "Label", "Missing", "Details"],
        "conf": [-1, 95, 80, 42, 52],
        "page_num": [1, 1, 1, 1, 1],
        "block_num": [0, 1, 1, 2, 2],
        "par_num": [0, 1, 1, 1, 1],
        "line_num": [0, 1, 1, 1, 1],
    }, "eng")
    assert reading.text == "Equipment Label\n\nMissing Details"
    assert reading.line_count == 2 and reading.word_count == 4
    assert reading.low_confidence_lines == (2,)
    assert reading.mean_confidence == 67.2
    assert "text" not in reading.report()


def test_explicit_missing_ocr_language_does_not_use_english():
    assert ocr_engine._select_languages("auto", ("eng",)) == "eng"
    assert ocr_engine._select_languages("vi", ("eng", "vie")) == "vie+eng"
    with pytest.raises(RuntimeError, match="vie"):
        ocr_engine._select_languages("vi", ("eng",))


def test_ocr_pdf_preserves_and_flags_an_unreadable_page(tmp_path, monkeypatch):
    source, out = tmp_path / "scan.pdf", tmp_path / "delivery.pdf"
    with fitz.open() as doc:
        doc.new_page().draw_rect(fitz.Rect(10, 10, 400, 600))
        doc.new_page()
        doc.save(source)
    readings = iter([OcrReading("Recognized header", "eng", 2, 1, 74, (1,), 900), OcrReading(languages="eng")])
    monkeypatch.setattr(engine, "recognize_image", lambda *_: next(readings))
    report = engine._translate_pdf_preserving_pages(source, out, None, None, True, {})
    assert report["ocr_page_count"] == 1 and report["source_page_count"] == 2
    assert "below confidence 70" in report["ocr_warnings"][0]
    assert "Page 2: OCR found no readable text" in report["ocr_warnings"][1]
    with fitz.open(out) as pdf:
        assert len(pdf) == 2
        assert "Recognized header" in pdf[0].get_text()
        assert "No readable text" in pdf[1].get_text()


def test_ocr_pdf_blocks_delivery_when_all_pages_are_unreadable(tmp_path, monkeypatch):
    source, out = tmp_path / "scan.pdf", tmp_path / "delivery.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(source)
    monkeypatch.setattr(engine, "recognize_image", lambda *_: OcrReading())
    with pytest.raises(RuntimeError, match="no readable text"):
        engine._translate_pdf_preserving_pages(source, out, None, None, True, {})
    assert not out.exists()


def test_copy_delivery_keeps_names_without_overwriting_same_named_sources(tmp_path):
    files: list[tuple[str, str]] = []
    for index in range(2):
        path = tmp_path / f"storage-{index}.txt"
        path.write_text(f"Fixture {index}", encoding="utf-8")
        files.append(("inspection.txt", str(path)))
    result = engine.run_local_job(
        {"order_number": "LOCAL-TEST", "services": ["conversion"], "conversion": {"formats": ["original"]}},
        files, tmp_path / "outputs",
    )
    assert result["state"] == "completed"
    delivered = [Path(item["path"]) for item in result["outputs"]]
    assert [item.name for item in delivered] == ["inspection.txt", "inspection.txt"]
    assert [item.read_text(encoding="utf-8") for item in delivered] == ["Fixture 0", "Fixture 1"]
