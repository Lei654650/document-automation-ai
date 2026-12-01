from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

try:
    import pytesseract
except Exception:  # pragma: no cover - optional runtime dependency
    pytesseract = None


@dataclass(frozen=True)
class OcrCapability:
    available: bool
    engine: str
    message: str
    languages: tuple[str, ...] = ()


LOW_CONFIDENCE = 70
_CORE_LANGUAGES = ("chi_sim", "chi_tra", "vie", "eng")
_LANGUAGE_PACKS = {
    "zh": "chi_sim", "zh_cn": "chi_sim", "zh-cn": "chi_sim",
    "zh_tw": "chi_tra", "zh-tw": "chi_tra",
    "vi": "vie", "en": "eng", "ja": "jpn", "ko": "kor",
    "de": "deu", "fr": "fra", "es": "spa", "it": "ita", "pt": "por",
    "ru": "rus", "th": "tha", "ar": "ara", "id": "ind", "ms": "msa",
    "nl": "nld", "pl": "pol",
}


@dataclass(frozen=True)
class OcrReading:
    text: str = ""
    languages: str = ""
    word_count: int = 0
    line_count: int = 0
    mean_confidence: float = 0.0
    low_confidence_lines: tuple[int, ...] = ()
    evidence: float = 0.0

    def report(self) -> dict:
        return {
            "languages": self.languages.split("+") if self.languages else [],
            "words": self.word_count,
            "lines": self.line_count,
            "mean_confidence": self.mean_confidence,
            "low_confidence_lines": list(self.low_confidence_lines),
        }


def _find_tesseract() -> str | None:
    configured = os.getenv("TESSERACT_CMD", "").strip()
    if configured:
        return shutil.which(configured) or (configured if Path(configured).is_file() else None)
    executable = shutil.which("tesseract")
    if executable:
        return executable
    candidates = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        str(Path.home() / "AppData" / "Local" / "Programs" / "Tesseract-OCR" / "tesseract.exe"),
    ]
    return next((value for value in candidates if value and Path(value).exists()), None)


@lru_cache(maxsize=8)
def _installed_languages(executable: str, tessdata_prefix: str | None) -> tuple[str, ...]:
    env = os.environ.copy()
    if tessdata_prefix is not None:
        env["TESSDATA_PREFIX"] = tessdata_prefix
    try:
        result = subprocess.run(
            [executable, "--list-langs"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if result.returncode != 0:
        return ()
    packs = (line.strip() for line in result.stdout.splitlines())
    return tuple(sorted({
        pack for pack in packs
        if re.fullmatch(r"[\w-]+(?:/[\w-]+)*", pack) and pack not in {"osd", "equ"}
    }))


def capability() -> OcrCapability:
    executable = _find_tesseract()
    if not executable:
        return OcrCapability(False, "none", "Tesseract OCR is not installed or is not available in PATH.")
    if pytesseract is None:
        return OcrCapability(False, "none", "The pytesseract Python package is not installed.")
    languages = _installed_languages(executable, os.getenv("TESSDATA_PREFIX"))
    if not languages:
        return OcrCapability(False, "tesseract", "Tesseract has no readable OCR language packs configured.")
    pytesseract.pytesseract.tesseract_cmd = executable
    return OcrCapability(True, "tesseract", f"{executable} · language packs: {', '.join(languages)}", languages)


def _resize_to_max_side(image: Image.Image, size: int) -> Image.Image:
    scale = size / max(image.size)
    return image.resize(
        (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
        Image.Resampling.LANCZOS,
    )


def _prepare_image(image: Image.Image) -> Image.Image:
    """Return an OCR-friendly image without destroying the original source."""
    working = ImageOps.exif_transpose(image)
    if "A" in working.getbands() or "transparency" in working.info:
        rgba = working.convert("RGBA")
        working = Image.new("RGB", rgba.size, "white")
        working.paste(rgba, mask=rgba.getchannel("A"))
    gray = working.convert("L")
    longest = max(gray.size)
    if longest < 1800:
        gray = _resize_to_max_side(gray, min(1800, longest * 3))
    elif longest > 4000:
        gray = _resize_to_max_side(gray, 4000)
    return ImageEnhance.Contrast(gray).enhance(1.6)


def _select_languages(preferred: str | Sequence[str], installed: Sequence[str]) -> str:
    values = [preferred] if isinstance(preferred, str) else preferred
    codes = (str(item or "").strip().lower() for item in values)
    requested = list(dict.fromkeys(_LANGUAGE_PACKS.get(code, code) for code in codes if code not in {"", "auto"}))
    if requested:
        missing = [pack for pack in requested if pack not in installed]
        if missing:
            raise RuntimeError(f"OCR language packs not installed: {', '.join(missing)}.")
        if "eng" in installed and "eng" not in requested:
            requested.append("eng")
        return "+".join(requested)
    return "+".join(pack for pack in _CORE_LANGUAGES if pack in installed) or installed[0]


def _deskew(image: Image.Image) -> Image.Image:
    """Correct small scan rotations when horizontal text alignment clearly improves."""
    preview = image.copy()
    preview.thumbnail((900, 1200), Image.Resampling.BILINEAR)
    preview = ImageOps.autocontrast(preview).point(lambda value: 0 if value < 200 else 255)
    width, height = preview.size
    if width < 64 or height < 64:
        return image
    crop = (width // 12, height // 14, width * 5 // 6, height * 13 // 14)

    def alignment(angle: float) -> int:
        rotated = preview.rotate(angle, fillcolor=255)
        rows = rotated.crop(crop).resize((1, crop[3] - crop[1]), Image.Resampling.BOX).tobytes()
        return sum((a - b) ** 2 for a, b in zip(rows, rows[1:]))

    angle = max(range(-8, 9), key=alignment)
    angle = max((angle - 0.5, angle, angle + 0.5), key=alignment)
    if not angle or alignment(angle) <= alignment(0) * 1.15:
        return image
    return image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)


def _normalize_ocr_punctuation(text: str) -> str:
    """Repair separators split by low-resolution OCR without changing ranges."""
    value = re.sub(r"(?<=\d[.,])[.,](?=\d)", "", text)
    value = re.sub(r"(?<=[.,]\d)[.,](?=\d)", "", value)
    return re.sub(r"(?<=\d)[.,](?=[.,]\d)", "", value)


def _reading_from_tsv(data: dict, languages: str) -> OcrReading:
    lines: dict[tuple[int, ...], list[tuple[str, float]]] = {}
    for index, raw_word in enumerate(data["text"]):
        word = raw_word.strip()
        confidence = float(data["conf"][index])
        if word and confidence >= 0:
            key = tuple(data[column][index] for column in ("page_num", "block_num", "par_num", "line_num"))
            lines.setdefault(key, []).append((word, confidence))
    output: list[str] = []
    weak: list[int] = []
    confidences: list[float] = []
    previous_group = None
    for number, (key, words) in enumerate(lines.items(), start=1):
        if previous_group is not None and key[:-1] != previous_group:
            output.append("")
        previous_group = key[:-1]
        output.append(" ".join(word for word, _ in words))
        scores = [confidence for _, confidence in words]
        confidences.extend(scores)
        if sum(scores) / len(scores) < LOW_CONFIDENCE:
            weak.append(number)
    text = _normalize_ocr_punctuation(_normalize_text("\n".join(output)))
    if not confidences or not any(char.isalnum() for char in text):
        return OcrReading(languages=languages)
    evidence = sum(max(0.0, score - 45) for score in confidences)
    return OcrReading(
        text, languages, len(confidences), len(lines),
        round(sum(confidences) / len(confidences), 1), tuple(weak), evidence,
    )


def _read_by_lines(image: Image.Image, languages: str) -> OcrReading:
    """Read separated text bands when whole-page OCR is dominated by noise.

    Small scan text is often recognised much more reliably one line at a time.
    This is a recovery path only: it skips dense layouts and pages with too many
    bands, where per-line calls would be slow or merge columns incorrectly.
    """
    working = image
    if max(working.size) < 2600:
        # 3300 px keeps small print legible without introducing the artefacts
        # seen when a 1654 px scan is stretched all the way to 4000 px.
        working = _resize_to_max_side(working, 3300)
    binary = working.point(lambda value: 0 if value < 180 else 255)
    width, height = binary.size
    pixels = binary.load()
    check_x0, check_x1 = int(width * 0.20), int(width * 0.80)
    crop_x0, crop_x1 = int(width * 0.04), int(width * 0.93)
    step = max(1, width // 900)
    dark_rows = [
        sum(1 for x in range(check_x0, check_x1, step) if pixels[x, y] == 0)
        for y in range(height)
    ]
    bands: list[tuple[int, int]] = []
    start: int | None = None
    for y, count in enumerate(dark_rows + [0]):
        if count >= 4 and start is None:
            start = y
        elif count < 4 and start is not None:
            if 8 <= y - start <= 120:
                bands.append((start, y))
            start = None
    if not 4 <= len(bands) <= 160:
        return OcrReading(languages=languages)

    data: dict[str, list] = {
        "text": [], "conf": [], "page_num": [], "block_num": [], "par_num": [], "line_num": [],
    }
    for number, (top, bottom) in enumerate(bands, start=1):
        crop = working.crop((crop_x0, max(0, top - 5), crop_x1, min(height, bottom + 5)))
        try:
            row = pytesseract.image_to_data(
                crop, lang=languages, config="--oem 3 --psm 7",
                output_type=pytesseract.Output.DICT, timeout=10,
            )
        except RuntimeError:
            continue
        for index, word in enumerate(row.get("text", [])):
            confidence = float(row["conf"][index])
            if str(word).strip() and confidence >= 0:
                data["text"].append(str(word).strip())
                data["conf"].append(confidence)
                data["page_num"].append(1)
                data["block_num"].append(1)
                data["par_num"].append(1)
                data["line_num"].append(number)
    return _reading_from_tsv(data, languages)



def recognize_image(path: str | Path, preferred_language: str | Sequence[str] = "auto") -> OcrReading:
    cap = capability()
    if not cap.available:
        raise RuntimeError(cap.message)
    source = Path(path)
    languages = _select_languages(preferred_language, cap.languages)

    def read(image: Image.Image) -> OcrReading:
        data = pytesseract.image_to_data(
            image, lang=languages, config="--oem 3 --psm 6",
            output_type=pytesseract.Output.DICT, timeout=25,
        )
        return _reading_from_tsv(data, languages)

    with Image.open(source) as image:
        prepared = _prepare_image(image)
    try:
        first = read(prepared)
        best = first
        weak_ratio = len(first.low_confidence_lines) / max(1, first.line_count)
        if first.mean_confidence < LOW_CONFIDENCE or weak_ratio >= 0.5:
            line_reading = _read_by_lines(prepared, languages)
            if line_reading.text and line_reading.evidence > best.evidence:
                best = line_reading
        if best.mean_confidence < LOW_CONFIDENCE:
            retry = _deskew(prepared)
            longest = max(retry.size)
            if longest < 3200:
                retry = _resize_to_max_side(retry, min(3200, longest * 2))
            retry = ImageOps.autocontrast(retry).filter(ImageFilter.UnsharpMask(radius=2, percent=180, threshold=2))
            try:
                second = read(retry)
            except RuntimeError:
                if not best.text:
                    raise
            else:
                if second.text and (not best.text or second.evidence > best.evidence):
                    best = second
        return best
    except RuntimeError as exc:
        raise RuntimeError(f"OCR failed for {source.name}: {exc}") from exc


def extract_text_from_image(path: str | Path, preferred_language: str | Sequence[str] = "auto") -> str:
    return recognize_image(path, preferred_language).text


def is_unreliable(reading: OcrReading) -> bool:
    """Block very weak OCR instead of publishing confident-looking garbage.

    A clear synthetic trilingual page scores above 90. Rotated or heavily blurred
    scans can still produce thousands of characters while most words are wrong,
    so non-empty text alone is not evidence of a usable document.
    """
    if not reading.text.strip() or reading.line_count <= 0:
        return True
    weak_ratio = len(reading.low_confidence_lines) / max(1, reading.line_count)
    # A clear 300-dpi scan scores about 69/100 with roughly half the lines just
    # under 70. Rotated or blurred pages that still emit thousands of wrong
    # characters score lower, or have nearly every line below the threshold.
    return reading.mean_confidence < 65 or (weak_ratio >= 0.65 and reading.mean_confidence < 70)


def _normalize_text(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.replace("\x0c", "").splitlines()]
    # Keep paragraph separation while removing long runs of empty OCR lines.
    result: list[str] = []
    blank = False
    for line in lines:
        if line:
            result.append(line)
            blank = False
        elif result and not blank:
            result.append("")
            blank = True
    return "\n".join(result).strip()
