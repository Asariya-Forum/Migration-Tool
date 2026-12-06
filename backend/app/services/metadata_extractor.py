"""
AsariyaForum - book metadata extractor (Title / Author / Publisher / Category).

Drop-in replacement for pipeline._extract_book_metadata.
Place this file next to pipeline.py (app/services/metadata_extractor.py).

Strategy
1. Read pages 1-10 natively (PyMuPDF) with font sizes.
       If a page has no usable text (scanned / garbled legacy font) -> OCR it.
2. TITLE    : clean PDF filename (removing URL encoding leftovers like 20, 28, 29),
              with fallback to embedded/layout/filename text.
3. AUTHOR   : real PDF author -> label (مصنف / تالیف / مرتب / مترجم / از ...)
              -> honorific / name line -> nearby/related name line in pages 1-10.
4. PUBLISHER: label (ناشر ...) -> publisher house line (مکتبہ, دار, ادارہ, پبلی کیشنز ...)
              -> nearby/related publisher/imprint line in pages 1-10, cleaning noise.
5. CATEGORY : match title words first (Roman + Urdu/Arabic), then pages 1-10.
"""

from __future__ import annotations

import difflib
import logging
import re
import statistics
import unicodedata
from dataclasses import dataclass
from typing import Any

import pymupdf
import pytesseract
from PIL import Image
from pytesseract import Output

logger = logging.getLogger("asariyaforum.metadata")

METADATA_FIELDS = ("title", "author", "publisher", "category")

MAX_SCAN_PAGES = 10     # scan pages 1-10 for title / author / publisher / category
MAX_OCR_PAGES = 7       # at most this many pages are OCR-ed per book
TITLE_PAGES = 4         # the book title is searched on pages 1-4 only (cover / title page)
SKIP_PAGES = {1}        # page 2 = KitaboSunnat notice page (the pipeline replaces it anyway)
# OCR order (page indexes 0..9 = pages 1..10): copyright, title, cover, then pages 4..10
OCR_ORDER = (3, 2, 0, 4, 5, 6, 7, 8, 9)
OCR_ZOOM = 2.5
OCR_MIN_WORD_CONF = 25
TITLE_MIN_OCR_CONF = 60


# ------------------------------------------------------------
# Rules you can edit
# ------------------------------------------------------------

AUTHOR_LABELS = [
    # English
    ("author", False), ("translator", False), ("writer", False),
    ("written by", False), ("compiled by", False), ("by", True),
    # Urdu compound labels (must come before single-word labels so they match first)
    ("تالیف کردہ", False), ("تالیف و ترتیب", False), ("تصنیف و تالیف", False),
    ("نام مصنف", False), ("مؤلف کتاب", False), ("مصنف کتاب", False),
    # Urdu single-word labels
    ("مصنف", False), ("مولف", False), ("مؤلف", False), ("تالیف", False),
    ("تصنیف", False), ("تحریر", False), ("مرتب", False), ("مترجم", False),
    ("قلمکار", False), ("لکھاری", False),
    ("از", True), ("بقلم", False),
]
PUBLISHER_LABELS = [
    ("publisher", False), ("published by", False), ("ناشر", False),
    ("شائع کردہ", False), ("زیر اہتمام", False), ("اشاعت", True),
    ("طابع و ناشر", False), ("ناشر و طابع", False), ("ناشرین", False),
]
CATEGORY_LABELS = [
    ("category", False), ("subject", True), ("classification", False),
    ("موضوع", True), ("موضوعات", True), ("فن", True),
]
TITLE_LABELS = [
    ("book title", False), ("title", True), ("نام کتاب", False), ("کتاب کا نام", False),
]

GENERIC_CATEGORY = ""

CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    # Seerat listed first so it wins over Hadees on tied scores (سیرت/شمائل are exclusive).
    # نبی removed from Hadees — it appears in every Seerat book and causes false positives.
    ("Seerat", ("سیرت", "سیرة", "شمائل", "خصائص", "معراج", "ہجرت", "غزوہ", "غزوات",
                "seerat", "seerah", "sirat", "نبوت", "بعثت", "meeraj")),
    ("Hadees", ("حدیث", "احادیث", "صحیح بخاری", "صحیح مسلم", "تکاثر", "takasur",
                "خطبات", "khutbat", "رسول", "rasool", "saw",
                "hadith", "hadees", "sunnat", "سنت", "مسند", "موطا")),
    ("Fiqh", ("احکام", "مسائل", "فتاوی", "فقہ", "طلاق", "عدت", "نکاح", "ستر",
              "وراثت", "زکوۃ", "روزہ", "نماز", "عمرہ", "قصاص", "دیت", "فوجداری",
              "حدود", "تعزیرات", "حفاظت", "طہارت", "وضو", "غسل", "تیمم", "قربانی",
              "hifazat", "ahkam", "fiqh", "masail", "fatawa", "taharat", "qurbani",
              "ibadat", "ibadaat", "عبادات", "عبادت", "hajj", "حج", "zakat", "zakaat")),
    ("Aqeeda", ("عقیدہ", "عقائد", "توحید", "شرک", "بدعت", "جادو", "ایمان",
                "شیطان", "جن", "تعویذ", "کرامت", "ولی", "بزرگ",
                "shaitan", "aqeeda", "aqeedah", "tawheed", "shirk", "bidat")),
    ("History", ("تاریخ", "خلافت", "خلفاء", "صحابہ", "سلف", "salaf",
                 "فتوحات", "آثار", "اثر", "اسلاف", "aslaaf", "asar",
                 "tareekh", "history", "sahaba", "khulafa", "khilafat")),
    ("Adyan", ("فرقہ", "فرقے", "فرقۃ", "خارجی", "خوارج", "شیعہ", "رافضی", "روافض", "رافضیوں",
               "قادیانی", "مرزائی", "عیسائی", "عیسائیت", "ہندو", "یہود", "مستشرق",
               "ادیان", "مذاہب", "منکرین", "اخوانیت", "گمراہ", "گمراہی",
               "adyan", "rawafid", "rafizi", "rafiziyon", "rafiziyat", "khawarij", "ikhwaniat")),
    ("Dawat", ("دعوت", "تبلیغ", "اصلاح", "سلفی", "منہج", "صراط", "راہ",
               "dawat", "tabligh", "islah", "salafi", "manhaj")),
    # Niswaan before Aadab: حجاب/پردہ score higher here than in generic morals
    ("Niswaan", ("عورت", "خواتین", "نسوان", "پردہ", "حجاب", "بے پردگی",
                 "niswaan", "aurat", "khawateen", "parda", "pardgi", "pardghi", "bepardgi",
                 "hijab", "bepardgi")),
    ("Aadab", ("آداب", "اخلاق", "ادب", "غیبت", "گالی", "گالم", "بدزبانی", "zubani",
               "فحاشی", "fahashi", "انسداد", "insidad", "تجاویز", "tajaweez",
               "رفاہی", "گناہ", "گناہوں", "گناہون", "gunah", "gunahon",
               "دلدل", "daldal", "حسد", "تکبر", "جھوٹ", "نصیحت", "نصیحتیں",
               "naseehat", "naseehatain", "nasiha", "gaali", "galoch",
               "بدزبان", "bad zubani", "آبرو", "aabru", "akhlaq", "adab")),
    ("Aadat", ("عادات", "عادت", "بچوں", "تربیت", "طریقے", "کامیابی", "شخصیت", "aadat")),
]


# ------------------------------------------------------------
# Regex helpers
# ------------------------------------------------------------

_DIACRITICS = re.compile(r"[\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_PUA = re.compile(r"[\ue000-\uf8ff\ufffd]")
_URL = re.compile(r"(?:https?://|www\.|\b[\w-]+\.(?:com|net|org|pk|in|info)\b)", re.I)
_BRAND = re.compile(
    r"kitab[o0]?\s*[-_. ]?\s*(?:o\s*)?sunnat|کتاب\s*و\s*سنت|"
    r"مفت\s*آن\s*لائن\s*مکتبہ|محکم\s*دلائل|متنوع\s*و\s*منفرد|براہین\s*سے\s*مزین",
    re.I,
)
_BLURB_NOISE = re.compile(
    r"(دلائل\s*سے\s*مزین|مشتمل|مرتب\s*کردہ|نظر\s*ثانی\s*شدہ|بمعہ|مع\s*حاشیہ|ماہنامہ|ادارے)",
    re.I,
)
_NAME_TOKEN = re.compile(
    r"(?<!\w)(عبد\w*|\w*الرحمن|\w*اللہ|\w*الحق|\w*الدین|محمد|احمد|علی|حسن|حسین|ابو|ام|بن|بنت|"
    r"ندوی|مدنی|اثری|سلفی|فیضی|مباکپوری|زئی|کیلانی|رحمانی|حنیف|عمر|عثمان|صالح|خالد|سعد|"
    r"مولانا|مولوی|شیخ|ڈاکٹر|علامہ|مفتی|حافظ|قاری|پروفیسر|dr\.?|shaykh|sheikh|maulana|mufti|"
    r"abu|abdul|muhammad|ahmad|usman|omar|saleh)(?!\w)",
    re.I,
)
_JUNK_META = re.compile(
    r"(microsoft|adobe|acrobat|indesign|inpage|libreoffice|openoffice|photoshop|"
    r"camscanner|scanner|scanned|\.(?:docx?|pdf|indd|pmd|psd)\b|"
    r"^untitled|^(?:admin|administrator|user|owner|windows user|unknown|author|none)$)",
    re.I,
)
_HONORIFIC = re.compile(
    r"(?<!\w)(مولانا|مولوی|شیخ|ڈاکٹر|علامہ|مفتی|حافظ|قاری|پروفیسر|dr\.?|shaykh|sheikh|maulana|mufti)(?!\w)",
    re.I,
)
_ROLE_EXCLUDE = re.compile(r"(ترجمہ|translat|تحقیق|تخریج|نظر ثانی|تقدیم|پیش لفظ|مقدمہ|نام\s*کتاب)", re.I)
_PUBLISHER_KW = re.compile(
    r"(?<!\w)(مکتبہ|مکتبۃ|مکتبه|دار\s*ال\w+|بیت\s*ال\w+|پبلی\s?کیشن\w*|پبلشر\w*|\bpub\b|اکادمی|اکیڈمی|"
    r"ادارہ|تنظیم|لائبریری|مشربہ|کتب\s*خانہ|انٹرنیشنل|سوسائٹی|مجلس|نشریات|ٹرسٹ|مطبوعات|"
    r"وزارة|وزارت|جامعة|جامعہ|جامعت|جمعیت|جمعية|مؤسسة|مؤسسہ|مؤسسه|مرکز|رابطہ|"
    r"publications?|publishers?|maktaba\w*|darul\w*|academy|library|press|institute)(?!\w)",
    re.I,
)
_PUB_SUFFIX = re.compile(r"\s*(?:\bpublisher\b|\bpub\b|پبلشر)\s*$", re.I)
_DELIM = r"[:：\-–—]"
_ARABIC_OR_URDU_CHAR = re.compile(r"[\u0600-\u06FF]")
_URDU_BROKEN_MOHAMMAD = re.compile(r"(?<!\w)حممد\w*(?!\w)")

# InPage / legacy-font PDFs sometimes have RTL text extracted in reversed character
# order by PyMuPDF (each line's bytes are in visual LTR order rather than logical order).
# These tokens are common words written in reverse — they never appear naturally in Urdu.
#   خیش  = شیخ reversed       دمحم = محمد reversed
#   انالوم = مولانا reversed   فنصم = مصنف reversed
#   ہعبط = طبعہ reversed       رشان = ناشر reversed
_REVERSED_MARKER = re.compile(
    r"(?<!\w)(خیش|انالوم|دمحم|دمحا|فنصم|ہعبط|یطفم|زافح|یراق)(?!\w)",
    re.I,
)


def _maybe_reverse(raw: str) -> str:
    """Reverse character order when InPage-style reversed RTL text is detected."""
    if _REVERSED_MARKER.search(_m(raw)):
        return raw[::-1]
    return raw


@dataclass
class Line:
    text: str
    size: float
    page: int
    source: str  # "native" | "ocr"
    conf: float = 100.0  # average OCR word confidence (native text = 100)


def _clean(value: str) -> str:
    """Display form: NFKC (fixes Arabic presentation forms), no diacritics/tatweel."""
    value = unicodedata.normalize("NFKC", value or "")
    value = _DIACRITICS.sub("", value)
    return re.sub(r"\s+", " ", value).strip()


def _m(value: str) -> str:
    """Matching form: unify Arabic/Urdu yeh & kaf, lowercase."""
    return _clean(value).replace("ي", "ی").replace("ك", "ک").lower()


def _is_blurb_line(text: str) -> bool:
    return bool(_BLURB_NOISE.search(_m(text)))


def _has_obvious_ocr_garbage(text: str) -> bool:
    """Reject clearly broken OCR strings (both Latin and Urdu OCR noise)."""
    cleaned = _clean(text)
    if not cleaned:
        return True
    if _URDU_BROKEN_MOHAMMAD.search(cleaned):
        return True
    if _ARABIC_OR_URDU_CHAR.search(cleaned):
        if re.search(r"(?<![A-Za-z])[A-Za-z]{1,2}(?![A-Za-z])", cleaned):
            return True
        if re.search(r"(?:\s|^)[\u0600-\u06FF]\s+[\u0600-\u06FF]$", cleaned):
            return True
    else:
        words = [re.sub(r"[^A-Za-z]", "", w) for w in cleaned.split()]
        words = [w for w in words if w]
        if words and sum(1 for w in words if len(w) <= 2) >= max(2, len(words) // 2 + 1):
            return True
    return False


def _valid(value: str, check_junk: bool = False) -> str:
    value = _clean(value).strip(" :؛،|.-_–—")
    if len(value) < 2 or len(value) > 240:
        return ""
    if sum(ch.isalpha() for ch in value) < 2:
        return ""
    if _URL.search(value) or _BRAND.search(_m(value)):
        return ""
    if check_junk and _JUNK_META.search(value):
        return ""
    return value


def _clean_publisher_suffix(name: str) -> str:
    """Remove trailing 'pub' / 'publisher' / 'پبلشر' and clean noisy publisher lines."""
    cleaned = _clean(name)
    if not cleaned or _is_blurb_line(cleaned):
        return ""
    cleaned = re.split(r"[|()]", cleaned)[0].strip()
    if len(cleaned) < 3 or len(cleaned) > 70:
        return ""
    if _has_obvious_ocr_garbage(cleaned):
        m = re.search(
            r"((?:مکتبہ|دار\s*ال\w+|ادارہ|اکادمی|اکیڈمی|لائبریری|پبلی\s?کیشن\w*|مطبوعات)[\s\u0600-\u06FF]{2,40})",
            _clean(name),
        )
        if m:
            cleaned = _clean(m.group(1))
        else:
            return ""
    cleaned = re.sub(r"\s*&\s*", " ", cleaned)
    cleaned = _PUB_SUFFIX.sub("", cleaned)
    cleaned = re.sub(r"[\d\u0660-\u0669\u06F0-\u06F9]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :؛،|.-_–—&")
    if len(cleaned) < 3 or sum(ch.isalpha() for ch in cleaned) < 3:
        return ""
    return cleaned


def _is_garbled(text: str) -> bool:
    return bool(text) and len(_PUA.findall(text)) / len(text) > 0.03


# ------------------------------------------------------------
# Brand / boilerplate handling
# ------------------------------------------------------------

def _is_brand(text: str) -> bool:
    """KitaboSunnat URL / tagline (also when the PDF stores it reversed)."""
    m = _m(text)
    return bool(_URL.search(text) or _BRAND.search(m) or _BRAND.search(m[::-1]))


def _drop_repeated(pages: list[list[Line]]) -> list[list[Line]]:
    """Lines that repeat on 3+ pages are running headers/footers/branding."""
    counts: dict[str, int] = {}
    for page_lines in pages:
        for key in {_m(line.text) for line in page_lines}:
            counts[key] = counts.get(key, 0) + 1
    return [[ln for ln in page_lines if counts[_m(ln.text)] < 3] for page_lines in pages]


# ------------------------------------------------------------
# Page reading (native first, OCR lazily and only when needed)
# ------------------------------------------------------------

def _native_lines(page: pymupdf.Page, page_no: int) -> list[Line]:
    lines: list[Line] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for ln in block.get("lines", []):
            spans = ln.get("spans", [])
            raw = "".join(s.get("text", "") for s in spans)
            # Correct InPage-style reversed RTL character order before cleaning.
            raw = _maybe_reverse(raw)
            text = _clean(raw)
            if text and not _is_brand(text):
                size = max(float(s.get("size", 0)) for s in spans)
                lines.append(Line(text, size, page_no, "native"))
    return lines


def _ocr_lines(page: pymupdf.Page, page_no: int, lang: str) -> list[Line]:
    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(OCR_ZOOM, OCR_ZOOM),
        colorspace=pymupdf.csRGB,
        alpha=False,
    )
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    data = pytesseract.image_to_data(
        image, lang=lang, config="--oem 3 --psm 3",
        output_type=Output.DICT, timeout=60,
    )

    grouped: dict[tuple[int, int, int], list[tuple[str, int, float]]] = {}
    for i, raw in enumerate(data["text"]):
        word = (raw or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        if not word or conf < OCR_MIN_WORD_CONF:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        grouped.setdefault(key, []).append((word, int(data["height"][i]), conf))

    lines: list[Line] = []
    for words in grouped.values():
        text = _clean(" ".join(w for w, _, _ in words))
        if text and not _is_brand(text):
            size = float(statistics.median(h for _, h, _ in words))
            avg_conf = float(statistics.mean(c for _, _, c in words))
            lines.append(Line(text, size, page_no, "ocr", avg_conf))
    return lines


# ------------------------------------------------------------
# Field finders
# ------------------------------------------------------------

def _find_label(
    flat: list[Line],
    labels: list[tuple[str, bool]],
    max_len: int = 100,
) -> tuple[str, Line] | None:
    """Find 'Label: value' (or Label on one line, value on the next).

    Two passes per line:
    1. re.match — label at start (delimiter optional for Urdu labels).
    2. re.search — label mid-line, but only when a delimiter follows (guards
       against matching stray occurrences of label words inside sentences).
    """
    for idx, line in enumerate(flat):
        display = _clean(line.text)
        matched = _m(display)

        for label, needs_delim in labels:
            lab = re.escape(_m(label))
            delim_opt = rf"\s*{_DELIM}?\s*"
            delim_req = rf"\s*{_DELIM}\s*"
            delim = delim_req if needs_delim else delim_opt

            # Pass 1: label at start of line (original behaviour)
            hit = re.match(rf"^(?:\S{{1,2}}\s+)?\W*?{lab}(?!\w){delim}", matched)

            # Pass 2: label mid-line — always require a delimiter here to
            # avoid false positives such as "کتاب کی تالیف بہت عمدہ ہے"
            if not hit:
                hit = re.search(rf"(?:(?<=\s)|^){lab}(?!\w){delim_req}", matched)

            if not hit:
                continue

            value = _valid(display[hit.end():])

            if not value and idx + 1 < len(flat) and flat[idx + 1].page == line.page:
                value = _valid(flat[idx + 1].text)

            if value and len(value) <= max_len and not _has_obvious_ocr_garbage(value):
                return value, line
    return None


def _is_label_line(text: str) -> bool:
    matched = _m(text)
    for labels in (AUTHOR_LABELS, PUBLISHER_LABELS, CATEGORY_LABELS, TITLE_LABELS):
        for label, _ in labels:
            lab = re.escape(_m(label))
            # Start-of-line with delimiter (original check)
            if re.match(rf"^\W*?{lab}(?!\w)\s*{_DELIM}", matched):
                return True
            # Mid-line with delimiter (mirrors the new _find_label pass 2)
            if re.search(rf"(?:(?<=\s)|^){lab}(?!\w)\s*{_DELIM}", matched):
                return True
    return False


def _is_title_line(line: Line) -> bool:
    text = line.text
    if sum(ch.isalpha() for ch in text) < 3 or len(text) > 120:
        return False
    if line.source == "ocr" and line.conf < TITLE_MIN_OCR_CONF:
        return False
    if _is_brand(text) or _is_blurb_line(text):
        return False
    if _is_label_line(text) or _PUBLISHER_KW.search(_m(text)):
        return False
    return True


def _title_from_layout(pages: list[list[Line]]) -> tuple[str, str] | None:
    """Biggest text on the first pages that have a clearly dominant size."""
    for page_lines in pages[:TITLE_PAGES]:
        cands = [ln for ln in page_lines if _is_title_line(ln)]
        sizes = [ln.size for ln in page_lines if ln.size > 0]
        if not cands or not sizes:
            continue

        top = max(ln.size for ln in cands)
        if len(sizes) > 1 and top < statistics.median(sizes) * 1.2:
            continue

        cand_ids = {id(ln) for ln in cands}
        runs: list[list[Line]] = []
        current: list[Line] = []
        for ln in page_lines:
            if id(ln) in cand_ids and ln.size >= 0.8 * top:
                current.append(ln)
            else:
                if current:
                    runs.append(current)
                    current = []
        if current:
            runs.append(current)
        if not runs:
            continue

        best = max(runs, key=lambda r: (max(x.size for x in r), len(r)))
        text = _valid(" ".join(x.text for x in best))
        if text and len(text) <= 150:
            return text, best[0].source
    return None


def _guess_author(flat: list[Line], title: str) -> str:
    """Clean name-like line (honorific or strong name token) across pages 1-10."""
    title_m = _m(title)
    for line in flat:
        if line.page >= MAX_SCAN_PAGES:
            break
        # Strip blessing suffixes before word-count check so names like
        # "مولانا X رحمہ اللہ تعالی" are not rejected for being too long.
        text = _strip_blessing(_clean(line.text))
        words = text.split()
        if not (2 <= len(words) <= 7) or len(text) > 65:
            continue
        if title_m and _m(text) in title_m:
            continue
        matched = _m(text)
        if (
            _ROLE_EXCLUDE.search(matched)
            or _PUBLISHER_KW.search(matched)
            or _is_blurb_line(text)
            or _is_label_line(text)
            or _has_obvious_ocr_garbage(text)
            or any(ch.isdigit() for ch in text)
        ):
            continue
        if line.source == "ocr" and line.conf < 40:
            continue
        if _HONORIFIC.search(matched) or _NAME_TOKEN.search(matched):
            value = _valid(text)
            if value:
                return value
    return ""


def _fallback_nearby_author(flat: list[Line], title: str) -> str:
    """Nearest clean name-like line in pages 1-10 when exact author is not found."""
    title_words = {w for w in _m(title).split() if len(w) > 2}
    for line in flat:
        if line.page >= MAX_SCAN_PAGES:
            break
        text = _strip_blessing(_clean(line.text))
        words = text.split()
        if not (2 <= len(words) <= 5) or len(text) > 45:
            continue
        matched = _m(text)
        if (
            _PUBLISHER_KW.search(matched)
            or _is_blurb_line(text)
            or _is_label_line(text)
            or _has_obvious_ocr_garbage(text)
            or any(ch.isdigit() for ch in text)
        ):
            continue
        if any(tw in matched for tw in title_words):
            continue
        if sum(ch.isalpha() for ch in text) >= 5:
            value = _valid(text)
            if value:
                return value
    return ""


def _guess_publisher(flat: list[Line], title: str) -> str:
    title_m = _m(title)
    for line in flat:
        text = _clean(line.text)
        max_len = 70 if line.page < 6 else 55
        if len(text) > max_len or (title_m and _m(text) in title_m):
            continue
        if _is_blurb_line(text) or "&" in text or _has_obvious_ocr_garbage(text):
            continue
        if line.source == "ocr" and line.conf < 40:
            continue
        if _PUBLISHER_KW.search(_m(text)) and not _is_label_line(text):
            value = _valid(_clean_publisher_suffix(text))
            if value:
                return value
    return ""


def _fallback_nearby_publisher(flat: list[Line], title: str, author: str) -> str:
    """Nearest publisher/city/imprint line in pages 1-10 when exact house is not found."""
    title_m = _m(title)
    author_m = _m(author)
    for line in flat:
        if line.page >= MAX_SCAN_PAGES:
            break
        text = _clean(line.text)
        if len(text) < 4 or len(text) > 55:
            continue
        matched = _m(text)
        if (title_m and matched in title_m) or (author_m and matched in author_m):
            continue
        if _is_blurb_line(text) or _is_label_line(text) or _has_obvious_ocr_garbage(text):
            continue
        if re.search(
            r"(مکتبہ|دار|ادارہ|اکادمی|اکیڈمی|لائبریری|پریس|مطبوعات|وزارة|وزارت|جامعہ|جامعة|"
            r"مؤسسة|مؤسسہ|مرکز|رابطہ|جمعیت|"
            r"لاہور|کراچی|ملتان|دہلی|پشاور|اسلام\s*آباد|ریاض|مدینہ|مکہ|جدہ|دمشق|قاہرہ)",
            matched,
        ):
            value = _valid(_clean_publisher_suffix(text))
            if value:
                return value
    return ""


def _pick_publisher(flat: list[Line], title: str, author: str = "") -> tuple[str, str, float, str]:
    """
    Publisher = clean publishing HOUSE across pages 1-10.
    1. house line on pages 1-6
    2. "ناشر:" / "Publisher:" label
    3. house line anywhere on pages 1-10
    4. nearby publisher/city/imprint line on pages 1-10
    """
    front = [ln for ln in flat if ln.page < 6]
    house = _guess_publisher(front, title)
    if house:
        return house, "publisher_house_line", 0.70, "suggested"

    hit = _find_label(flat, PUBLISHER_LABELS, 80)
    if hit:
        cleaned_hit = _clean_publisher_suffix(hit[0])
        if cleaned_hit:
            return cleaned_hit, "opening_page_label", 0.85, "detected"

    house = _guess_publisher(flat, title)
    if house:
        return house, "publisher_keyword_line", 0.55, "suggested"

    nearby_pub = _fallback_nearby_publisher(flat, title, author)
    if nearby_pub:
        return nearby_pub, "nearby_publisher_line", 0.45, "suggested"

    return "", "not_found", 0.0, "needs_review"


def _kw_in(kw_norm: str, text_norm: str) -> bool:
    """Word-boundary–aware keyword match for Arabic/Urdu text."""
    return bool(re.search(rf"(?<!\w){re.escape(kw_norm)}(?!\w)", text_norm))


def _infer_category(title: str, text: str) -> str:
    """Match category primarily from title words first, then from pages 1-10 text."""
    title_norm = re.sub(r"[-_]+", " ", _m(title))
    body_norm = re.sub(r"[-_]+", " ", _m(text))

    title_matches: dict[str, int] = {}
    for category, keywords in CATEGORY_RULES:
        t_score = 0
        for kw in keywords:
            kw_norm = re.sub(r"[-_]+", " ", _m(kw))
            if kw_norm and _kw_in(kw_norm, title_norm):
                t_score += 3
        if t_score >= 3:
            title_matches[category] = t_score

    if title_matches:
        return max(title_matches, key=title_matches.get)

    scores: dict[str, int] = {}
    for category, keywords in CATEGORY_RULES:
        score = 0
        for kw in keywords:
            kw_norm = re.sub(r"[-_]+", " ", _m(kw))
            if kw_norm and _kw_in(kw_norm, title_norm):
                score += 3
            if kw_norm and _kw_in(kw_norm, body_norm):
                score += 1
        scores[category] = score

    specific = {c: v for c, v in scores.items() if c != GENERIC_CATEGORY and v >= 3}
    if specific:
        return max(specific, key=specific.get)
    return GENERIC_CATEGORY if GENERIC_CATEGORY and scores.get(GENERIC_CATEGORY, 0) >= 3 else ""


def _fix_filename(name: str) -> str:
    """Clean URL-encoding artifacts ('20', '28', '29', '%20'), '.pdf', and trailing '(1)'."""
    name = re.sub(r"(?:\.pdf)+$", "", name or "", flags=re.I)
    name = name.replace("%20", " ").replace("%28", "(").replace("%29", ")")
    name = re.sub(r"(?:^|[\s_-])+20(?=[\s_-]|$)", " ", name)
    name = re.sub(r"(?:^|[\s_-])+28(?=[\s_-]|$)", " (", name)
    name = re.sub(r"(?:^|[\s_-])+29(?=[\s_-]|$)", ") ", name)
    name = re.sub(r"\b20(?=[A-Z])", "", name)
    name = re.sub(r"\b28(?=[A-Za-z])", "(", name)
    name = re.sub(r"(?<=[A-Za-z.])29\b", ")", name)
    name = re.sub(r"\s*\(\d+\)\s*$", "", name)
    name = re.sub(r"\(\s+", "(", name)
    name = re.sub(r"\s+\)", ")", name)
    return re.sub(r"\s+", " ", name).strip(" -_")


_BLESSING = re.compile(
    r"\s*(?:حفظہ|حفظه|رحمہ|رحمه|رحمۃ|رحمة)\s*(?:اللہ|الله)(?:\s*تعال[یى])?\s*$"
)
_JUNK_TOKEN = re.compile(r"[0-9%#@*|_~^<>\[\]{}\\/=+$&]")


def _strip_blessing(name: str) -> str:
    """Remove du'a phrases (حفظہ اللہ / رحمہ اللہ ...) from the end of a name."""
    return _BLESSING.sub("", _clean(name)).strip()


def _tidy_author(name: str, trim: bool = False) -> str:
    """Clean an author value: no du'a, no OCR junk tokens; trim=True cuts text before the honorific."""
    name = _strip_blessing(name)
    if not name:
        return ""
    if trim:
        display = _clean(name)
        hit = _HONORIFIC.search(_m(display))
        if hit:
            name = display[hit.start():]
    tokens = [t for t in name.split() if not _JUNK_TOKEN.search(t)]
    cleaned = " ".join(tokens).strip()
    if _has_obvious_ocr_garbage(cleaned):
        return ""
    return cleaned


def _looks_like_filename(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_.\-]+", value or "")) and ("-" in value or "_" in value)


def _looks_like_title(value: str) -> bool:
    """Categories are short (1-4 words). Longer text is almost always the book title."""
    return len(value) > 40 or len(value.split()) > 4


def _field(value: str, source: str, confidence: float, status: str) -> dict[str, Any]:
    cleaned = _valid(value)
    if not cleaned:
        return {"value": "", "status": "needs_review", "confidence": 0.0, "source": "not_found"}
    return {
        "value": cleaned,
        "status": status,
        "confidence": round(max(0.0, min(1.0, confidence)), 2),
        "source": source,
    }


# ------------------------------------------------------------
# Decision (runs again after every OCR page)
# ------------------------------------------------------------

def _decide(
    raw_pages: list[list[Line]],
    info: dict[str, Any],
    filename_title: str,
) -> dict[str, dict[str, Any]]:
    pages = _drop_repeated(raw_pages)
    flat = [line for page in pages for line in page]
    body_text = " ".join(line.text for line in flat)
    fields: dict[str, dict[str, Any]] = {}

    def similar(a: str, b: str) -> float:
        return difflib.SequenceMatcher(None, _m(a), _m(b)).ratio()

    cat_hit = _find_label(flat, CATEGORY_LABELS, 150)
    subject_clean = _valid(info.get("subject") or "", check_junk=True)
    subject_category = (
        _infer_category(subject_clean, "")
        if subject_clean and len(subject_clean.split()) <= 3
        else ""
    )
    subject_title = subject_clean if subject_clean and not subject_category else ""
    label_long = cat_hit[0] if cat_hit and _looks_like_title(cat_hit[0]) else ""

    # ---------------- TITLE (PDF filename first, with clean fallbacks) ----------------
    clean_fname = _valid(_fix_filename(filename_title))
    embedded = _valid(info.get("title") or "", check_junk=True)
    label_hit = _find_label(flat, TITLE_LABELS, 150)
    layout_hit = _title_from_layout(pages)

    if clean_fname:
        fields["title"] = _field(clean_fname, "pdf_filename", 0.90, "detected")
    elif embedded:
        fields["title"] = _field(embedded, "pdf_metadata", 0.85, "detected")
    elif subject_title:
        fields["title"] = _field(subject_title, "pdf_subject_as_title", 0.65, "suggested")
    elif label_hit:
        fields["title"] = _field(label_hit[0], "opening_page_label", 0.80, "detected")
    elif label_long:
        fields["title"] = _field(label_long, "page_label_as_title", 0.55, "suggested")
    elif layout_hit:
        conf = 0.60 if layout_hit[1] == "ocr" else 0.70
        fields["title"] = _field(layout_hit[0], "cover_page_layout", conf, "suggested")
    else:
        fields["title"] = _field("", "not_found", 0.0, "needs_review")

    title_value = fields["title"]["value"]

    # ---------------- AUTHOR ----------------
    author = _valid(info.get("author") or "", check_junk=True)
    if author and (_looks_like_filename(author) or similar(author, clean_fname or filename_title) >= 0.8):
        author = ""
    author = _tidy_author(author) if author else ""
    hit = _find_label(flat, AUTHOR_LABELS, 80)
    if hit:
        hit = (_tidy_author(hit[0]), hit[1])

    if author:
        fields["author"] = _field(author, "pdf_metadata", 0.90, "detected")
    elif hit and hit[0]:
        fields["author"] = _field(hit[0], "opening_page_label", 0.85, "detected")
    else:
        guess = _tidy_author(_guess_author(flat, title_value), trim=True)
        if guess:
            fields["author"] = _field(guess, "name_like_line", 0.60, "suggested")
        else:
            nearby_author = _tidy_author(_fallback_nearby_author(flat, title_value), trim=True)
            fields["author"] = (
                _field(nearby_author, "nearby_author_line", 0.45, "suggested")
                if nearby_author else _field("", "not_found", 0.0, "needs_review")
            )

    author_value = fields["author"]["value"]

    # ---------------- PUBLISHER ----------------
    pub_value, pub_source, pub_conf, pub_status = _pick_publisher(flat, title_value, author_value)
    fields["publisher"] = _field(_clean_publisher_suffix(pub_value), pub_source, pub_conf, pub_status)

    # ---------------- CATEGORY (title word match first, then pages 1-10) ----------------
    combined_cat_context = f"{clean_fname} {body_text}".strip()
    title_inferred = _infer_category(clean_fname or title_value, "")
    if title_inferred:
        fields["category"] = _field(title_inferred, "title_word_match", 0.80, "detected")
    elif cat_hit and not _looks_like_title(cat_hit[0]) and _m(cat_hit[0]) not in _m(title_value):
        fields["category"] = _field(cat_hit[0], "opening_page_label", 0.85, "detected")
    elif subject_category:
        fields["category"] = _field(subject_category, "pdf_subject", 0.70, "suggested")
    else:
        inferred = _infer_category(clean_fname or title_value, combined_cat_context)
        fields["category"] = (
            _field(inferred, "page_keyword_inference", 0.65, "suggested")
            if inferred else _field("", "not_found", 0.0, "needs_review")
        )
    return fields


def _is_complete(fields: dict[str, dict[str, Any]]) -> bool:
    return (
        bool(fields["title"]["value"])
        and bool(fields["author"]["value"])
        and bool(fields["publisher"]["value"])
    )


def check_metadata_fields(
    doc: pymupdf.Document,
    info: dict[str, Any],
    filename_title: str,
) -> dict[str, Any]:
    """Check Title (PDF filename), Author, Publisher, and Category together."""
    return extract_book_metadata(doc, info, filename_title)


# ------------------------------------------------------------
# Public entry point
# ------------------------------------------------------------

def extract_book_metadata(
    doc: pymupdf.Document,
    info: dict[str, Any],
    filename_title: str,
    _debug: list | None = None,
) -> dict[str, Any]:
    """Same return shape as the old pipeline._extract_book_metadata."""

    info = info or {}
    filename_title = _fix_filename(filename_title)
    n_pages = min(MAX_SCAN_PAGES, len(doc))

    # 1) native text (brand / tagline removed). Pages without real text need OCR.
    pages: list[list[Line]] = []
    for n in range(n_pages):
        try:
            pages.append([] if n in SKIP_PAGES else _native_lines(doc[n], n))
        except Exception:
            logger.exception("Native text failed on page %s", n + 1)
            pages.append([])
    pages = _drop_repeated(pages)

    def letters(page_lines: list[Line]) -> int:
        return sum(ch.isalpha() for ln in page_lines for ch in ln.text)

    needs_ocr = [n for n in OCR_ORDER if n < n_pages and n not in SKIP_PAGES and letters(pages[n]) < 25]

    fields = _decide(pages, info, filename_title)

    # 2) OCR lazily, most useful pages first, stop as soon as everything is found
    if needs_ocr:
        from app.services.pipeline import _configure_metadata_ocr

        installed = _configure_metadata_ocr()
        lang = "+".join(code for code in ("urd", "eng") if code in installed)
        done = 0
        for n in needs_ocr:
            if not lang or done >= MAX_OCR_PAGES or _is_complete(fields):
                break
            try:
                pages[n] = _ocr_lines(doc[n], n, lang)
            except Exception as exc:
                logger.warning("Metadata OCR failed on page %s: %s", n + 1, exc)
                pages[n] = []
            done += 1
            fields = _decide(pages, info, filename_title)

    if _debug is not None:
        _debug.extend(_drop_repeated(pages))

    return {name: fields[name]["value"] for name in METADATA_FIELDS} | {
        "field_status": {n: fields[n]["status"] for n in METADATA_FIELDS},
        "field_confidence": {n: fields[n]["confidence"] for n in METADATA_FIELDS},
        "field_sources": {n: fields[n]["source"] for n in METADATA_FIELDS},
    }