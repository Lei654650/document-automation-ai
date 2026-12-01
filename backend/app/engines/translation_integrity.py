"""Conservative checks for numeric and identifier integrity in delivery text."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation


# Match unambiguous equipment/document identifiers, not ordinary hyphenated
# words or numerical ranges. The exact source spelling must remain intact.
_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_-])[A-Z]{2,12}[-_]\d[A-Z0-9]*(?:[-_.][A-Z0-9]+)*(?![A-Za-z0-9_-])")
_ISO_DATE = re.compile(r"(?<![A-Za-z0-9])(?:19|20)\d{2}-\d{2}-\d{2}(?![A-Za-z0-9])")

_UNITS = {
    "working_days": ("个工作日", "工作日", "ngày làm việc", "working days", "working day", "business days", "business day"),
    "days": ("天", "ngày", "days", "day"),
    "months": ("个月", "tháng", "months", "month"),
    "years": ("年", "năm", "years", "year"),
    "hours": ("小时", "giờ", "hours", "hour"),
    "minutes": ("分钟", "phút", "minutes", "minute"),
    "items": (
        "项", "hạng mục", "lần kiểm tra", "lần nghiệm thu", "mục", "items", "item",
        "checks", "check", "tests", "test",
    ),
    "machines": (
        "台", "máy", "thiết bị", "cái", "động cơ", "mô tơ", "mô-tơ", "chiếc động cơ",
        "chiếc máy", "chiếc mô tơ", "chiếc", "units", "unit", "machines", "machine", "motors", "motor",
    ),
    "pieces": ("件", "sản phẩm", "pieces", "piece", "pcs"),
    "percent": ("%", "phần trăm", "percent", "per cent"),
    "vnd": ("vnd", "vnđ", "越南盾", "đồng", "₫"),
    "usd": ("usd", "美元", "us dollars", "us dollar", "đô la mỹ"),
    "cny": ("cny", "rmb", "人民币"),
    "mpa": ("mpa",),
    "kpa": ("kpa",),
    "mm": ("mm", "毫米"),
    "cm": ("cm", "厘米"),
    "kg": ("kg", "千克", "公斤"),
    "torque_nm": ("n·m", "n⋅m", "n*m"),
    "celsius": ("°c", "° c"),
}
_ALIAS = {alias: kind for kind, aliases in _UNITS.items() for alias in aliases}
_UNIT_PATTERN = "|".join(map(re.escape, sorted(_ALIAS, key=lambda value: (-len(value), value))))
_NUMBER = r"[+−-]?\d+(?:[.,]\d+| \d{3}(?!\d))*"
_QUANTITY = re.compile(
    rf"(?<![a-z0-9_.])(?P<first>{_NUMBER})"
    rf"(?:\s*(?:[–—~至到-]|(?:to|đến|and|và)\b)\s*(?P<last>{_NUMBER}))?"
    rf"\s*(?P<unit>{_UNIT_PATTERN})(?![a-z\u00c0-\u024f])"
)
# Literal values in stable formats can be hidden from the model entirely. Do
# not mask natural-language classifiers, since they still need translation.
_LITERAL_UNIT = r"%|vnd|usd|cny|rmb|mpa|kpa|mm|cm|kg|n[·⋅*]m|°\s*c"
LITERAL_TOKEN_PATTERN = (
    rf"(?-i:{_IDENTIFIER.pattern})|{_ISO_DATE.pattern}"
    rf"|(?<![a-z0-9_.]){_NUMBER}[ \t]*(?:{_LITERAL_UNIT})(?![a-z\u00c0-\u024f])"
)


def _number_value(raw: str, unit: str) -> Decimal | str:
    value = raw.replace("−", "-").replace(" ", "")
    if "." in value and "," in value:
        # The last separator is decimal if the preceding separators group
        # thousands. Do not rescue malformed or ambiguous mixed separators.
        separator = "." if value.rfind(".") > value.rfind(",") else ","
        grouping = "," if separator == "." else "."
        whole, decimal = value.rsplit(separator, 1)
        if not re.fullmatch(rf"[+-]?\d{{1,3}}(?:{re.escape(grouping)}\d{{3}})+", whole):
            return raw
        value = whole.replace(grouping, "") + "." + decimal
    elif "," in value or "." in value:
        separator = "," if "," in value else "."
        parts = value.lstrip("+-").split(separator)
        grouped = (
            1 <= len(parts[0]) <= 3 and parts[0] != "0"
            and all(len(part) == 3 for part in parts[1:])
        )
        if grouped and (len(parts) > 2 or unit in {"vnd", "usd", "cny"}):
            value = value.replace(separator, "")
        else:
            value = value.replace(",", ".")
    try:
        return Decimal(value)
    except InvalidOperation:
        return raw


def _quantities(text: str) -> dict[str, list[Decimal | str]]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = re.sub(r"[^\S\n]+", " ", normalized)
    values: dict[str, list[Decimal | str]] = defaultdict(list)
    for match in _QUANTITY.finditer(normalized):
        unit = _ALIAS[match["unit"]]
        for number in (match["first"], match["last"]):
            if number:
                value = _number_value(number, unit)
                if match["unit"] == "年" and isinstance(value, Decimal) and 1900 <= value <= 2100:
                    continue  # A calendar year, not the duration “2 年”.
                values[unit].append(value)
    return values


def critical_content_issues(source: str, translated: str, target_code: str) -> tuple[str, ...]:
    """Check a limited vocabulary of amounts/units, ISO dates and fixed IDs.

    Different units may change position in natural prose; values for the same
    unit must stay in source order. This catches common swaps, but does not
    establish the meaning or completeness of an entire sentence.
    """
    issues: list[str] = []
    for label, pattern in (("identifier", _IDENTIFIER), ("ISO date", _ISO_DATE)):
        expected = Counter(pattern.findall(source))
        if expected and expected != Counter(value for value in pattern.findall(translated) if value in expected):
            issues.append(label)
    if str(target_code or "").lower() in {"vi", "vn", "en"}:
        expected = _quantities(source)
        if expected:
            actual = _quantities(translated)
            issues.extend(f"quantity:{unit}" for unit in sorted(expected) if expected[unit] != actual.get(unit))
    return tuple(issues)
