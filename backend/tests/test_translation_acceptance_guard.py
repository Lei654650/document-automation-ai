import re

import pytest
from openpyxl import Workbook

from app.engines.job_engine import _translate_xlsx
from app.engines.translation_engine import (
    TranslationClient,
    _canonicalize_technical_placeholders,
    _mask_prelocalized_tokens,
    _mask_protected_tokens,
    _normalize_target_punctuation,
    _prelocalize_labels,
    _repair_and_validate_cached_translation,
    _restore_protected_tokens,
    _technical_placeholders,
)
from app.engines.ocr_engine import OcrReading, _normalize_ocr_punctuation, is_unreliable
from app.engines.translation_integrity import critical_content_issues


def test_same_digits_with_wrong_units_cannot_be_cached_or_accepted():
    source = "在 30 天内完成 3 项验收检查。"
    swapped = "Hoàn tất 30 hạng mục kiểm tra trong 3 ngày."
    assert critical_content_issues(source, swapped, "vi") == ("quantity:days", "quantity:items")
    assert _repair_and_validate_cached_translation(source, swapped, "vi") is None
    with pytest.raises(RuntimeError, match="protected values or their units"):
        TranslationClient._validate_translation(swapped, source, "vi")


def test_correct_quantity_pairs_can_be_reordered_and_use_local_separator():
    source = "在 30 天内完成 3 项检查；合计 25,000,000 VND。"
    target = "Hoàn thành 3 hạng mục kiểm tra trong 30 ngày; tổng cộng 25.000.000 VND."
    assert critical_content_issues(source, target, "vi") == ()
    TranslationClient._validate_translation(target, source, "vi")


def test_roles_with_same_unit_and_range_endpoints_are_checked():
    source = "额定压力 0.60 MPa；允许压降不得超过 0.03 MPa。"
    bad = "The rated pressure is 0.03 MPa; the pressure drop shall not exceed 0.60 MPa."
    assert critical_content_issues(source, bad, "en") == ("quantity:mpa",)
    assert critical_content_issues(
        "合格区间 0.45–0.55 MPa。", "Khoảng đạt 0,45 đến 0,55 MPa.", "vi",
    ) == ()
    assert critical_content_issues(
        "合格区间 0.45–0.55 MPa。", "Khoảng đạt 0,40 đến 0,55 MPa.", "vi",
    ) == ("quantity:mpa",)


def test_working_days_dates_and_document_ids_are_not_interchangeable():
    source = "报告 QAR-042 须在 2026-12-15 前提交，剩余 10 个工作日。"
    target = "Submit report QAR-420 by 2026-12-05; 10 days remain."
    assert critical_content_issues(source, target, "en") == ("identifier", "ISO date", "quantity:working_days")
    assert critical_content_issues("设备在 2026 年上线。", "The machine will be in service in 2026.", "en") == ()


def test_real_percent_is_not_treated_as_a_printf_placeholder():
    text = "95% of batches pass; retry %(ITEMS) - d times."
    assert _canonicalize_technical_placeholders(text) == "95% of batches pass; retry %(ITEMS)d times."
    assert _technical_placeholders(text) == ["%(ITEMS)d"]


def test_provider_tokens_pin_iso_date_ids_and_engineering_units():
    source = "记录 QAR-042 截止 2026-12-15；OEE 95% of capacity；额定压力 0.60 MPa。"
    masked, mapping = _mask_protected_tokens(source)
    assert list(mapping.values()) == ["QAR-042", "2026-12-15", "95%", "0.60 MPa"]
    assert " of capacity" in masked
    assert _restore_protected_tokens(masked, mapping) == source


def test_bilingual_labels_are_translated_without_model_invention():
    source = "1. KPI 1-1: OEE 70% | 中文说明 | Mô tả tiếng Việt"
    assert _prelocalize_labels(source, "en") == (
        "1. KPI 1-1: OEE 70% | Chinese explanation | Vietnamese description"
    )
    masked, mapping = _mask_prelocalized_tokens(source, "en")
    assert "OEE 70%" not in masked
    assert "Chinese explanation" not in masked
    assert "Vietnamese description" not in masked
    assert "Chinese explanation" in mapping.values()
    assert "Vietnamese description" in mapping.values()
    assert _restore_protected_tokens(masked, mapping) == (
        "1. KPI 1-1: OEE 70% | Chinese explanation | Vietnamese description"
    )
    assert _prelocalize_labels(source, "vi") == source


def test_vietnamese_terms_are_prelocalized_before_the_provider():
    source = "中文：设备编号 EQ-001，验收标准包含精度、节拍、安全联锁与追溯。"
    prepared = _prelocalize_labels(source, "vi")
    for term in ("mã thiết bị", "tiêu chuẩn nghiệm thu", "độ chính xác", "nhịp sản xuất", "liên động an toàn", "truy xuất nguồn gốc"):
        assert term in prepared
    assert not any(term in prepared for term in ("设备编号", "验收标准", "精度", "节拍", "安全联锁", "追溯"))


def test_inspection_sheet_terms_are_prelocalized_for_vietnamese():
    source = "来料检验表 / 模拟数据 / 序号 / 检查项目 / 抽检数 / 合格数 / 合格率 / 外观检查 / 尺寸检验"
    prepared = _prelocalize_labels(source, "vi")
    for term in (
        "Bảng kiểm tra nguyên liệu đầu vào", "dữ liệu mô phỏng", "số thứ tự",
        "hạng mục kiểm tra", "số lượng mẫu kiểm tra", "số lượng đạt", "tỷ lệ đạt",
        "kiểm tra ngoại quan", "kiểm tra kích thước",
    ):
        assert term in prepared
    assert not re.search(r"[\u3400-\u9fff]", prepared)


def test_latin_targets_replace_source_sentence_punctuation():
    assert _normalize_target_punctuation("Đã xong，báo cáo。", "vi") == "Đã xong, báo cáo."
    assert _normalize_target_punctuation("Giá 12,500 VND,đã gồm thuế。", "vi") == "Giá 12,500 VND, đã gồm thuế."
    assert _normalize_target_punctuation("完成，报告。", "zh") == "完成，报告。"


def test_weak_ocr_is_blocked_and_split_separators_are_repaired():
    assert is_unreliable(OcrReading("garbage text", "eng", 10, 10, 42.0, tuple(range(1, 11)), 100))
    assert is_unreliable(OcrReading(languages="eng"))
    assert is_unreliable(OcrReading("noisy text", "eng", 10, 10, 64.0, tuple(range(1, 5)), 100))
    assert is_unreliable(OcrReading("noisy text", "eng", 10, 10, 69.0, tuple(range(1, 8)), 100))
    assert not is_unreliable(OcrReading("recognized text", "eng", 10, 3, 88.0, (), 500))
    assert not is_unreliable(OcrReading("clear scan", "eng", 10, 10, 69.0, tuple(range(1, 6)), 500))
    assert _normalize_ocr_punctuation("value=102.,7; range 100.0-103.0") == "value=102.7; range 100.0-103.0"


def test_excel_does_not_deliver_source_when_translation_batches_fail(tmp_path):
    class BatchFailure:
        target_language_code = "vi"
        last_batch_stats = {"failed_batches": 1}

        def translate_many(self, texts):
            return texts

    source, output = tmp_path / "source.xlsx", tmp_path / "output.xlsx"
    workbook = Workbook()
    workbook.active["A1"] = "设备编号"
    workbook.save(source)
    with pytest.raises(RuntimeError, match="Excel translation is incomplete"):
        _translate_xlsx(source, output, BatchFailure(), None, {"language_mode": "bilingual"})
    assert not output.exists()
