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
from PIL import Image

logger = logging.getLogger("asariyaforum.metadata")

METADATA_FIELDS = ("title", "author", "publisher", "category")

MAX_SCAN_PAGES = 10     # scan pages 1-10 for title / author / publisher / category
MAX_OCR_PAGES = 7       # at most this many pages are OCR-ed per book
TITLE_PAGES = 4         # the book title is searched on pages 1-4 only (cover / title page)
SKIP_PAGES = {1}        # page 2 = KitaboSunnat notice page (the pipeline replaces it anyway)
# OCR order (page indexes 0..9 = pages 1..10): copyright, title, cover, then pages 4..10
OCR_ORDER = (3, 2, 0, 4, 5, 6, 7, 8, 9)
OCR_ZOOM = 2.5
EASYOCR_MIN_CONF = 0.15
TITLE_MIN_OCR_CONF = 60
AUTHOR_MIN_OCR_CONF = 65  # high confidence for author names (stored as percent: 0-100)
PUBLISHER_MIN_OCR_CONF = 60  # medium-high confidence for publisher names (stored as percent: 0-100)
DIRECT_AUTHOR_MIN_CONF = 70  # slightly lower threshold for direct names (no prefix, stored as percent)

_EASYOCR_READER_CACHE: dict[tuple[str, ...], Any] = {}


# ------------------------------------------------------------
# Rules you can edit
# ------------------------------------------------------------

AUTHOR_LABELS = [
    # English labels
    ("author", False), ("translator", False), ("writer", False),
    ("written by", False), ("compiled by", False), ("translated by", False),
    ("edited by", False), ("by", True),
    # Urdu compound labels (must come before single-word labels)
    ("تالیف کردہ", False), ("تالیف و ترتیب", False), ("تصنیف و تالیف", False),
    ("نام مصنف", False), ("مؤلف کتاب", False), ("مصنف کتاب", False),
    # Urdu single-word labels
    ("مصنف", False), ("مولف", False), ("مؤلف", False), ("تالیف", False),
    ("تصنیف", False), ("تحریر", False), ("مرتب", False), ("مترجم", False),
    ("قلمکار", False), ("لکھاری", False), ("از", True), ("بقلم", False),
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
                "خطبات", "khutbat", "رسول", "rasool", "saw", "اعمال", "عمل",
                "hadith", "hadees", "sunnat", "سنت", "مسند", "موطا", "جاری", "ثواب")),
    ("Fiqh", ("احکام", "مسائل", "فتاوی", "فقہ", "طلاق", "عدت", "نکاح", "ستر",
              "وراثت", "زکوۃ", "روزہ", "نماز", "عمرہ", "قصاص", "دیت", "فوجداری",
              "حدود", "تعزیرات", "حفاظت", "طہارت", "وضو", "غسل", "تیمم", "قربانی",
              "hifazat", "ahkam", "fiqh", "masail", "fatawa", "taharat", "qurbani",
              "ibadat", "ibadaat", "عبادات", "عبادت", "hajj", "حج", "zakat", "zakaat")),
    ("Aqeeda", ("عقیدہ", "عقائد", "توحید", "شرک", "بدعت", "جادو", "ایمان", "الممات",
                "شیطان", "جن", "تعویذ", "کرامت", "ولی", "بزرگ", "برزخ", "حساب", "نزع",
                "ملک", "قبر", "جہنم", "جنت", "صراط", "میزان", "دوزخ",
                "shaitan", "aqeeda", "aqeedah", "tawheed", "shirk", "bidat", "aakhirah")),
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
# Proper publisher institution keywords — used in both publisher detection AND
# to block these words from appearing in author results.
_PUBLISHER_KW = re.compile(
    r"(?<!\w)(مکتبہ|مکتبۃ|مکتبه|دار\s*ال\w+|بیت\s*ال\w+|پبلی\s?کیشن\w*|پبلشر\w*|\bpub\b|اکادمی|اکیڈمی|"
    r"ادارہ|تنظیم|لائبریری|مشربہ|کتب\s*خانہ|انٹرنیشنل|سوسائٹی|مجلس|نشریات|ٹرسٹ|مطبوعات|"
    r"وزارة|وزارت|جامعة|جامعہ|جامعت|جمعیت|جمعية|مؤسسة|مؤسسہ|مؤسسه|مرکز|رابطہ|"
    r"publications?|publishers?|maktaba\w*|darul\w*|academy|library|press|institute)(?!\w)",
    re.I,
)
# Institutional adjective prefixes (اسلامک, اسلامی) that signal a non-author line
# when used as an author candidate check, but are NOT strong enough on their own
# to identify a publisher name (they always precede a proper noun like بک کمپنی).
_INST_ADJECTIVE = re.compile(r"(?<!\w)(اسلامک|اسلامی)(?!\w)", re.I)
# Urdu/Arabic TOC bullet marker ٭ (U+066D Arabic Five Pointed Star) that starts
# table-of-contents entries — these lines must never be mistaken for author names.
_TOC_BULLET = re.compile(r"^[\u066D\u2022\u25AA\u25E6*]+", re.U)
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
        # Isolated 1–3 Latin chars (but NOT "Dr" / "al" / "Dr." style honorifics)
        # mixed into Arabic/Urdu text = OCR noise. 3-char words like "Tol", "orl",
        # "Jig" are common OCR artifacts on bidi/scanned pages.
        if re.search(r"(?<![A-Za-z])[A-Za-z]{1,3}(?![A-Za-z])", cleaned):
            # Allow known honorific abbreviations
            if not re.match(r"^(Dr|Al|al)[\s.]", cleaned, re.I):
                return True
        # 3+ UPPERCASE Latin chars at the start + separator + Arabic/Urdu =
        # reversed URL/email fragment (e.g. "EAR-ابداع" from a reversed .com URL)
        if re.match(r"^[A-Z]{3,}[-:\s]", cleaned):
            return True
        if re.search(r"(?:\s|^)[\u0600-\u06FF]\s+[\u0600-\u06FF]$", cleaned):
            return True
        # Unicode bidirectional control characters in OCR output = broken text
        if re.search(r"[\u200E\u200F\u202A-\u202E\u2066-\u2069]", cleaned):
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
    # Split on 2+ spaces BEFORE cleaning: OCR column gaps produce extra spaces that
    # separate the publisher name from unrelated text on the same visual line.
    # e.g. "دارالسلام  شود مور پکیٔ لف را" → "دارالسلام"
    name = re.split(r"\s{2,}", (name or ""))[0].strip()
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
    # Hard word-count cap: publisher names are ≤ 6 words; trims any remaining OCR tail.
    words = cleaned.split()
    if len(words) > 6:
        cleaned = " ".join(words[:6])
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
            corrected = _maybe_reverse(raw)
            if corrected != raw:
                logger.debug(
                    "NATIVE pg%d | reversed text corrected: %r → %r",
                    page_no + 1,
                    raw[:50],
                    corrected[:50],
                )
            text = _clean(corrected)
            if text and not _is_brand(text):
                size = max(float(s.get("size", 0)) for s in spans)
                lines.append(Line(text, size, page_no, "native"))
    return lines


def _mask_blue_watermark(image: Image.Image) -> Image.Image:
    """Replace blue-dominant pixels (KitaboSunnat.com watermark baked into scans) with white.

    The URL watermark is printed in solid blue ink (R<130, G<165, B>140).
    Removing it before OCR exposes the Urdu author/title text underneath.
    PIL-only — no numpy dependency required.
    """
    from PIL import ImageChops  # already a project dependency

    if image.mode != "RGB":
        image = image.convert("RGB")
    r, g, b = image.split()
    # Build per-channel masks: 255 where condition is met, 0 elsewhere (L-mode).
    # Use ImageChops.multiply for the intersection — multiply(a, b) = (a*b)//255
    # which gives 255 only when BOTH a=255 AND b=255 (logical AND for binary images).
    r_low  = r.point(lambda x: 255 if x < 130 else 0)   # R is low (not warm)
    g_low  = g.point(lambda x: 255 if x < 165 else 0)   # G is not elevated
    b_high = b.point(lambda x: 255 if x > 140 else 0)   # B is high
    blue_mask = ImageChops.multiply(r_low, ImageChops.multiply(g_low, b_high))
    # Where blue_mask = 255, replace with white; where 0, keep original pixel.
    white = Image.new("RGB", image.size, (255, 255, 255))
    return Image.composite(white, image, blue_mask)


def _easyocr_langs_from_tesseract(lang: str) -> list[str]:
    """Map Tesseract-style language codes to EasyOCR codes."""
    mapping = {
        "urd": "ur",
        "ara": "ar",
        "eng": "en",
        "ur": "ur",
        "ar": "ar",
        "en": "en",
    }

    requested = [
        mapping.get(code.strip().lower())
        for code in (lang or "urd+eng").split("+")
        if code.strip()
    ]

    resolved: list[str] = []

    for code in requested:
        if code and code not in resolved:
            resolved.append(code)

    if "en" not in resolved:
        resolved.append("en")

    if "ur" not in resolved:
        resolved.insert(0, "ur")

    return resolved


def _get_easyocr_reader(lang: str):
    """Lazily initialize and cache EasyOCR readers by language tuple."""
    langs = tuple(_easyocr_langs_from_tesseract(lang))

    reader = _EASYOCR_READER_CACHE.get(langs)

    if reader is not None:
        return reader

    import easyocr

    logger.info(
        "Initializing EasyOCR reader for metadata extraction with languages=%s",
        "+".join(langs),
    )

    reader = easyocr.Reader(list(langs), gpu=False, verbose=False)
    _EASYOCR_READER_CACHE[langs] = reader

    return reader


def _easyocr_lines_from_image(
    image: Image.Image,
    page_no: int,
    lang: str,
    *,
    size_floor: float = 0.0,
) -> list[Line]:
    """Extract line-like OCR output from an image using EasyOCR."""
    import numpy as np

    reader = _get_easyocr_reader(lang)

    if image.mode != "RGB":
        image = image.convert("RGB")

    result = reader.readtext(
        np.array(image),
        detail=1,
        paragraph=False,
    )

    lines: list[Line] = []

    for item in result:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue

        bbox, raw_text, conf = item

        try:
            confidence = float(conf)
        except (TypeError, ValueError):
            continue

        if confidence < EASYOCR_MIN_CONF:
            continue

        text = _clean(str(raw_text or ""))

        if not text or _is_brand(text):
            continue

        bbox_points = [
            point for point in (bbox or [])
            if isinstance(point, (list, tuple)) and len(point) >= 2
        ]

        if len(bbox_points) >= 2:
            ys = [float(point[1]) for point in bbox_points]
            height = max(ys) - min(ys)
        else:
            height = 0.0

        size = max(float(size_floor), float(height))

        lines.append(
            Line(
                text=text,
                size=size if size > 0 else 12.0,
                page=page_no,
                source="ocr",
                conf=round(confidence * 100.0, 2),
            )
        )

    return lines


def _ocr_cover_author_strip(
    page: pymupdf.Page,
    page_no: int,
    lang: str,
) -> list[Line]:
    """OCR a cropped horizontal strip of the cover to find the author name.

    On KitaboSunnat.com books the cover layout is consistent:
      0–20%  : title banner (large coloured block)
      20–45% : author name (the text we want)
      45–55% : URL watermark (filtered anyway)
      55–100%: decorative circles / publisher

    By cropping just the author band, we avoid confusion from the decorative
    image elements that break PSM 3/4 page segmentation on the full cover.
    After cropping, OCR with PSM 6 (assume a uniform block of text) which
    works best when there is a single short text in the region.
    """
    zoom = max(OCR_ZOOM, 3.0)   # higher zoom for a small crop
    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(zoom, zoom),
        colorspace=pymupdf.csRGB,
        alpha=False,
    )
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    image = _mask_blue_watermark(image)

    # Crop: rows 18% – 44% of total height; full width
    h = image.height
    top    = int(h * 0.18)
    bottom = int(h * 0.44)
    strip = image.crop((0, top, image.width, bottom))
    logger.debug(
        "OCR pg%d | cover author strip crop top=%d bottom=%d (h=%d)",
        page_no + 1, top, bottom, h,
    )

    lines = _easyocr_lines_from_image(
        strip,
        page_no,
        lang,
        size_floor=24.0,
    )

    logger.debug(
        "EasyOCR pg%d | cover strip → %d lines: %s",
        page_no + 1,
        len(lines),
        [ln.text[:40] for ln in lines],
    )
    return lines


def _ocr_lines(
    page: pymupdf.Page,
    page_no: int,
    lang: str,
    *,
    psm: int = 3,
    remove_blue: bool = False,
) -> list[Line]:
    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(OCR_ZOOM, OCR_ZOOM),
        colorspace=pymupdf.csRGB,
        alpha=False,
    )
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    if remove_blue:
        image = _mask_blue_watermark(image)
        logger.debug("OCR pg%d | blue watermark mask applied", page_no + 1)
    lines = _easyocr_lines_from_image(
        image,
        page_no,
        lang,
    )

    logger.debug(
        "EasyOCR pg%d | extracted %d lines",
        page_no + 1,
        len(lines),
    )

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
        # Bookseller-list lines always contain phone numbers/digits; skip them
        # entirely so they don't contribute garbled publisher fragments.
        if any(ch.isdigit() for ch in text):
            continue
        if _PUBLISHER_KW.search(_m(text)) and not _is_label_line(text):
            # Reject all-Latin single-word hits like bare "LIBRARY" or "PRESS" —
            # these are OCR fragments from bookseller ads, not the publisher name.
            if not _ARABIC_OR_URDU_CHAR.search(text) and len(text.split()) <= 2:
                continue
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
            r"(?<!\w)(مکتبہ|مکتبۃ|دار\s*ال\w*|بیت\s*ال\w*|ادارہ|اکادمی|اکیڈمی|لائبریری|پریس|مطبوعات|"
            r"وزارة|وزارت|جامعہ|جامعة|مؤسسة|مؤسسہ|مرکز|رابطہ|جمعیت|"
            r"لاہور|کراچی|ملتان|دہلی|پشاور|اسلام\s*آباد|ریاض|مدینہ|مکہ|جدہ|دمشق|قاہرہ)(?!\w)",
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


def _extract_author_from_honorific(flat: list[Line]) -> tuple[str, str, float] | None:
    """
    Extract author by looking for honorific titles (Sheikh, Maulana, Dr., حافظ) followed by a name.
    Returns (author_name, source, confidence) or None.
    
    This is effective when PDFs don't have explicit "مصنف:" labels but do have author
    names preceded by honorifics on the cover or title page.
    """
    # Scan pages 1-6 (cover + early pages) with high OCR confidence lines
    high_conf_lines = [
        ln for ln in flat 
        if ln.page < 6 and ln.source == "ocr" and ln.conf >= AUTHOR_MIN_OCR_CONF
    ]
    
    for line in high_conf_lines:
        display = _clean(line.text)
        matched = _m(display)
        
        # Look for honorific patterns (Sheikh, Maulana, Dr., etc.)
        # Capture text after the honorific as the author name
        honorific_match = _HONORIFIC.search(matched)
        if honorific_match:
            # Extract text after honorific
            after_honorific = display[honorific_match.end():].strip()
            if not after_honorific or len(after_honorific) > 60:
                continue
            
            # Clean up du'a phrases and validate
            author_candidate = _tidy_author(after_honorific)
            if author_candidate and not _PUBLISHER_KW.search(_m(author_candidate)):
                logger.debug(
                    "AUTHOR | found via honorific on pg%d conf=%.0f | %r",
                    line.page + 1, line.conf * 100, author_candidate
                )
                # Higher confidence if OCR confidence is very high (>80%)
                conf = 0.80 if line.conf >= 0.80 else 0.72
                return author_candidate, "honorific_prefix_ocr", conf
    
    return None


def _extract_author_direct_name(flat: list[Line]) -> tuple[str, str, float] | None:
    """
    Extract author by looking for high-confidence single-name lines on the cover.
    Some PDFs have author names WITHOUT honorifics (just 'Abdul Razaq' or 'عبد الرزاق').
    
    This fallback catches names with OCR confidence >= 0.70 that:
    - Appear on pages 1-6 (cover area)
    - Are 2-5 words (typical name length)
    - Are NOT publisher keywords
    - Are NOT du'a phrases or labels
    - Have 2+ Arabic or Urdu characters
    """
    cover_lines = [
        ln for ln in flat 
        if ln.page < 6 and ln.source == "ocr" and DIRECT_AUTHOR_MIN_CONF <= ln.conf <= 100
        and 2 <= len(ln.text.split()) <= 5
    ]
    
    logger.debug(
        "AUTHOR direct_name | scanning %d cover OCR lines (conf >= %.2f, 2-5 words)",
        len(cover_lines), DIRECT_AUTHOR_MIN_CONF
    )
    
    for line in cover_lines:
        display = _clean(line.text)
        matched = _m(display)
        
        # Skip labels, publishers, and other noise
        if _is_label_line(display) or _PUBLISHER_KW.search(matched):
            logger.debug("AUTHOR direct_name | skip (label/publisher): %r", display)
            continue
        if _ROLE_EXCLUDE.search(matched):
            logger.debug("AUTHOR direct_name | skip (role): %r", display)
            continue
        if _has_obvious_ocr_garbage(display):
            logger.debug("AUTHOR direct_name | skip (garbage): %r", display)
            continue
        
        # Must have at least 2 Urdu/Arabic characters (excludes pure Latin)
        urdu_count = sum(1 for ch in display if '\u0600' <= ch <= '\u06FF')
        if urdu_count < 2:
            logger.debug("AUTHOR direct_name | skip (urdu_count=%d): %r", urdu_count, display)
            continue
        
        author_candidate = _tidy_author(display)
        if author_candidate and len(author_candidate) > 2:
            logger.debug(
                "AUTHOR | found via direct name on pg%d conf=%.1f | %r → %r",
                line.page + 1, line.conf, display, author_candidate
            )
            # Medium confidence for direct name without honorific
            conf = 0.75 if line.conf >= 0.80 else 0.70
            return author_candidate, "direct_name_ocr", conf
        else:
            logger.debug("AUTHOR direct_name | fail tidy: %r → %r", display, author_candidate)
    
    return None


def _extract_publisher_from_keywords(flat: list[Line], title: str, author: str) -> tuple[str, str, float] | None:
    """
    Extract publisher by looking for publisher-house keywords (مکتبہ, دار, پریس) in prominent lines.
    Returns (publisher_name, source, confidence) or None.
    """
    title_m = _m(title)
    author_m = _m(author)
    
    # Scan pages 1-7 for publisher keywords with medium-high OCR confidence
    candidate_lines = [
        ln for ln in flat 
        if ln.page < 7 and ln.conf >= PUBLISHER_MIN_OCR_CONF and 3 < len(ln.text) < 70
    ]
    
    for line in candidate_lines:
        display = _clean(line.text)
        matched = _m(display)
        
        # Skip if this line is the title or author
        if title_m and matched in title_m:
            continue
        if author_m and matched in author_m:
            continue
        if _is_label_line(display) or _ROLE_EXCLUDE.search(matched):
            continue
        
        # Check for publisher keywords
        if _PUBLISHER_KW.search(matched):
            pub_candidate = _clean_publisher_suffix(_valid(display))
            if pub_candidate and len(pub_candidate) > 2:
                logger.debug(
                    "PUBLISHER | found via keyword on pg%d conf=%.0f | %r",
                    line.page + 1, line.conf * 100, pub_candidate
                )
                # Medium confidence for keyword-based detection
                conf = 0.68 if line.conf >= 0.75 else 0.60
                return pub_candidate, "publisher_keyword_ocr", conf
    
    return None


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
    if re.fullmatch(
        r"[0-9a-fA-F]{8}[-_\s][0-9a-fA-F]{4}[-_\s][0-9a-fA-F]{4}"
        r"[-_\s][0-9a-fA-F]{4}[-_\s][0-9a-fA-F]{12}",
        clean_fname,
    ):
        clean_fname = ""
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
    logger.debug(
        "AUTHOR SEARCH | flat_lines=%d title=%r",
        len(flat),
        title_value,
    )

    author = _valid(info.get("author") or "", check_junk=True)
    if author and (_looks_like_filename(author) or similar(author, clean_fname or filename_title) >= 0.8):
        logger.debug("AUTHOR | PDF metadata %r discarded (junk/filename-like)", author)
        author = ""
    author = _tidy_author(author) if author else ""

    logger.debug(
        "AUTHOR | step=pdf_metadata raw=%r cleaned=%r",
        info.get("author", ""),
        author,
    )

    if author:
        logger.debug("AUTHOR | RESULT source=pdf_metadata value=%r", author)
        fields["author"] = _field(author, "pdf_metadata", 0.90, "detected")
    else:
        # Fallback 1: search for author label + following text (مصنف: / تالیف:)
        hit = _find_label(flat, AUTHOR_LABELS, 80)
        if hit:
            hit_value = _tidy_author(hit[0])
            if hit_value:
                logger.debug("AUTHOR | RESULT source=opening_page_label value=%r", hit_value)
                fields["author"] = _field(hit_value, "opening_page_label", 0.75, "suggested")
            else:
                logger.debug("AUTHOR | label found but value invalid/empty")
                fields["author"] = _field("", "not_found", 0.0, "needs_review")
        else:
            # Fallback 2: search for honorific + name pattern (Sheikh/Maulana/Dr. + Name)
            # This catches cases where PDFs have author names without explicit labels
            honorific_result = _extract_author_from_honorific(flat)
            if honorific_result:
                author_value_new, source, conf = honorific_result
                logger.debug("AUTHOR | RESULT source=%s value=%r conf=%.2f", source, author_value_new, conf)
                fields["author"] = _field(author_value_new, source, conf, "suggested")
            else:
                # Fallback 3: search for high-confidence bare names (no prefix needed)
                # This catches 'Abdul Razaq bin Abdul' type author names
                direct_result = _extract_author_direct_name(flat)
                if direct_result:
                    author_value_new, source, conf = direct_result
                    logger.debug("AUTHOR | RESULT source=%s value=%r conf=%.2f", source, author_value_new, conf)
                    fields["author"] = _field(author_value_new, source, conf, "suggested")
                else:
                    logger.debug("AUTHOR | RESULT source=not_found (no PDF metadata, label, honorific, or direct name match)")
                    fields["author"] = _field("", "not_found", 0.0, "needs_review")

    author_value = fields["author"]["value"]

    # ---------------- PUBLISHER ----------------
    logger.debug(
        "PUBLISHER SEARCH | flat_lines=%d title=%r author=%r",
        len(flat),
        title_value,
        author_value,
    )
    
    # Try improved publisher detection first (keyword-based OCR)
    pub_result = _extract_publisher_from_keywords(flat, title_value, author_value)
    if pub_result:
        pub_value, pub_source, pub_conf = pub_result
        cleaned_pub = _clean_publisher_suffix(pub_value)
        logger.debug(
            "PUBLISHER | RESULT source=%s raw=%r cleaned=%r conf=%.2f (from keywords)",
            pub_source,
            pub_value,
            cleaned_pub,
            pub_conf,
        )
        fields["publisher"] = _field(cleaned_pub, pub_source, pub_conf, "suggested")
    else:
        # Fallback to original multi-strategy publisher detection
        pub_value, pub_source, pub_conf, pub_status = _pick_publisher(flat, title_value, author_value)
        cleaned_pub = _clean_publisher_suffix(pub_value)
        logger.debug(
            "PUBLISHER | RESULT source=%s raw=%r cleaned=%r conf=%.2f",
            pub_source,
            pub_value,
            cleaned_pub,
            pub_conf,
        )
        fields["publisher"] = _field(cleaned_pub, pub_source, pub_conf, pub_status)

    # ---------------- CATEGORY (title word match first, then pages 1-10) ----------------
    logger.debug("CATEGORY SEARCH | filename=%r title=%r", clean_fname, title_value)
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

    logger.debug(
        "CATEGORY | RESULT source=%s value=%r",
        fields["category"]["source"],
        fields["category"]["value"],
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

    logger.info(
        "METADATA START | file=%r pages_to_scan=%d pdf_author=%r pdf_subject=%r",
        filename_title,
        n_pages,
        info.get("author", ""),
        info.get("subject", ""),
    )

    # 1) native text (brand / tagline removed). Pages without real text need OCR.
    pages: list[list[Line]] = []
    for n in range(n_pages):
        try:
            page_lines = [] if n in SKIP_PAGES else _native_lines(doc[n], n)
            usable = len(page_lines)
            if usable:
                logger.debug(
                    "NATIVE pg%d | %d usable lines (first: %r)",
                    n + 1,
                    usable,
                    page_lines[0].text[:60] if page_lines else "",
                )
            else:
                logger.debug("NATIVE pg%d | skipped/empty", n + 1)
            pages.append(page_lines)
        except Exception:
            logger.exception("Native text failed on page %s", n + 1)
            pages.append([])
    pages = _drop_repeated(pages)

    def letters(page_lines: list[Line]) -> int:
        return sum(ch.isalpha() for ln in page_lines for ch in ln.text)

    needs_ocr = [n for n in OCR_ORDER if n < n_pages and n not in SKIP_PAGES and letters(pages[n]) < 25]

    logger.debug(
        "NATIVE pass complete | total_lines=%d needs_ocr_pages=%s",
        sum(len(p) for p in pages),
        [n + 1 for n in needs_ocr],
    )

    fields = _decide(pages, info, filename_title)

    # 2) OCR lazily (EasyOCR), most useful pages first, stop as soon as everything is found
    if needs_ocr:
        lang = "urd+eng"
        done = 0
        for n in needs_ocr:
            if not lang or done >= MAX_OCR_PAGES or _is_complete(fields):
                break
            is_cover = (n == 0)
            logger.debug(
                "OCR pg%d | lang=%s%s (attempt %d/%d)",
                n + 1, lang,
                " +cover_strip" if is_cover else "",
                done + 1, MAX_OCR_PAGES,
            )
            try:
                if is_cover:
                    # Cover page: crop the author-name band (18–44% of height) and
                    # remove the blue URL watermark before OCR. The decorative circles
                    # fill the lower half and confuse full-page segmentation.
                    cover_lines = _ocr_cover_author_strip(doc[n], n, lang)
                    # Merge cover strip results on top of whatever normal OCR returns
                    # (normal OCR may still find publisher/footer text at bottom).
                    normal_lines = _ocr_lines(doc[n], n, lang, remove_blue=True)
                    pages[n] = cover_lines + [
                        ln for ln in normal_lines
                        if not any(_m(ln.text) == _m(cl.text) for cl in cover_lines)
                    ]
                else:
                    pages[n] = _ocr_lines(doc[n], n, lang)
                logger.debug(
                    "OCR pg%d | %d lines extracted",
                    n + 1,
                    len(pages[n]),
                )
                # Log each OCR line so the content is visible in debug log
                for i, ln in enumerate(pages[n]):
                    logger.debug(
                        "OCR pg%d line[%d] conf=%.0f src=%s | %r",
                        n + 1, i, ln.conf, ln.source, ln.text[:80],
                    )
            except Exception as exc:
                logger.warning("Metadata OCR failed on page %s: %s", n + 1, exc)
                pages[n] = []
            done += 1
            fields = _decide(pages, info, filename_title)
            logger.debug(
                "OCR pg%d | after re-decide: author=%r publisher=%r",
                n + 1,
                fields.get("author", {}).get("value", ""),
                fields.get("publisher", {}).get("value", ""),
            )

    if _debug is not None:
        _debug.extend(_drop_repeated(pages))

    result = {name: fields[name]["value"] for name in METADATA_FIELDS} | {
        "field_status": {n: fields[n]["status"] for n in METADATA_FIELDS},
        "field_confidence": {n: fields[n]["confidence"] for n in METADATA_FIELDS},
        "field_sources": {n: fields[n]["source"] for n in METADATA_FIELDS},
    }

    logger.info(
        "METADATA END | file=%r → "
        "title=%r(src=%s) author=%r(src=%s) publisher=%r(src=%s) category=%r(src=%s)",
        filename_title,
        result["title"], result["field_sources"]["title"],
        result["author"], result["field_sources"]["author"],
        result["publisher"], result["field_sources"]["publisher"],
        result["category"], result["field_sources"]["category"],
    )

    return result