"""
AsariyaForum PDF Processing Engine
==================================

Features:
    - English, Urdu and Arabic OCR.
    - Tesseract automatic configuration.
    - Page-wide selectable-text and scanned URL detection.
    - Old KitaboSunnat URL replacement.
    - Centered footer branding.
    - Disclaimer page replacement.
    - Page-wise processing progress callback.
    - Temporary output and final PDF verification.
    - Bibliographic metadata extraction:
      Title, Author, Publisher and Category.

Metadata extraction:
    - Uses app.services.metadata_extractor exclusively.
    - Scans the opening pages through the metadata extractor.
    - Passes the original uploaded filename as fallback.
    - Does not duplicate or override metadata extraction rules.
"""

from __future__ import annotations

import logging
import math
import difflib
import os
import re
import shutil

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Callable
from urllib.parse import unquote

import pymupdf
import pytesseract

from PIL import Image, ImageOps
from pytesseract import Output

from app.core.config import settings
from app.services.metadata_extractor import extract_book_metadata


logger = logging.getLogger("asariyaforum.pdf")


# ============================================================
# 1. CONFIGURATION
# ============================================================

DEFAULT_TESSERACT_PATH = settings.tesseract_exe

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TESSDATA_PATH = PROJECT_ROOT / "tessdata"


@dataclass
class PipelineConfig:

    website_text: str = "www.AsariyaForum.com"
    footer_text: str = "www.asariyaforum.com"

    old_domain_pattern: str = (
        r"kitab[o0]?\s*o?\s*sunnat|"
        r"kitab[o0]?\s*[-_.]?\s*sunnat"
    )

    ocr_languages: str = "eng+urd+ara"
    url_ocr_language: str = "eng"

    ocr_dpi: int = 180

    ocr_angles: tuple[int, ...] = (
        0, 30, 60, 90, 120, 150,
        180, 210, 240, 270, 300, 330,
    )

    min_ocr_confidence: float = 25.0
    url_fuzzy_threshold: float = 0.80
    url_padding_points: float = 3.0

    replace_footer_band: bool = True
    footer_band_fraction: float = 0.075
    insert_footer_url: bool = True
    replace_old_header_url: bool = True

    tesseract_cmd: Optional[str] = field(
        default_factory=lambda: DEFAULT_TESSERACT_PATH
    )


# ============================================================
# 2. PATH HELPERS
# ============================================================

def _default_disclaimer_path() -> Path:
    return (
        Path(__file__).resolve().parents[1]
        / "assets"
        / "disclaimer_page.png"
    )


# ============================================================
# 3. TEXT HELPERS
# ============================================================

def _normalise(value: str) -> str:
    value = (value or "").lower().replace("0", "o")
    return re.sub(r"[^a-z]", "", value)


def _is_old_url(value: str, cfg: PipelineConfig) -> bool:

    compact = _normalise(value)

    if "kitabosunnat" in compact:
        return True

    return bool(
        re.search(
            cfg.old_domain_pattern,
            value or "",
            re.IGNORECASE,
        )
    )


def _json_rect(rect: pymupdf.Rect) -> list[float]:
    return [round(float(value), 2) for value in rect]


def _rects_overlap(
    first: pymupdf.Rect,
    second: pymupdf.Rect,
) -> bool:

    if not first.intersects(second):
        return False

    intersection = first & second
    smaller_area = min(
        first.get_area(),
        second.get_area(),
    )

    if smaller_area <= 0:
        return False

    return (
        intersection.get_area() / smaller_area
    ) > 0.45


# ============================================================
# 4. FILENAME CLEANING FOR METADATA FALLBACK
# ============================================================

def _clean_original_filename(
    original_filename: Optional[str],
    fallback_path: Path,
) -> str:
    """
    Clean the original uploaded filename.

    This is only a filename suggestion.
    The metadata extractor controls its confidence/status.
    """

    raw_filename = (
        original_filename
        if original_filename
        else fallback_path.name
    )

    filename = Path(str(raw_filename)).name
    filename = Path(filename).stem

    filename = unquote(filename)

    filename = re.sub(
        r"_20(?=[A-Za-z])",
        " ",
        filename,
        flags=re.IGNORECASE,
    )

    filename = re.sub(
        r"[_-]+",
        " ",
        filename,
    )

    filename = re.sub(
        r"\s+",
        " ",
        filename,
    ).strip()

    return filename


# ============================================================
# 5. TESSERACT VALIDATION
# ============================================================

def _check_tesseract(
    cfg: PipelineConfig,
) -> dict[str, Any]:
    """
    Validate Tesseract.

    Required:
        cfg.url_ocr_language

    Optional:
        Other languages configured in cfg.ocr_languages.

    Missing Urdu/Arabic traineddata must not stop PDF processing
    when English OCR is available.
    """

    configured_path = (
        cfg.tesseract_cmd
        or pytesseract.pytesseract.tesseract_cmd
        or DEFAULT_TESSERACT_PATH
    )

    executable_path = Path(configured_path)

    if executable_path.is_file():

        pytesseract.pytesseract.tesseract_cmd = str(
            executable_path.resolve()
        )

    elif shutil.which(str(configured_path)):

        pytesseract.pytesseract.tesseract_cmd = str(
            configured_path
        )

    else:

        raise RuntimeError(
            "Tesseract OCR executable not found. "
            f"Checked: {configured_path}. "
            "Verify the installation path."
        )

    executable = Path(
        pytesseract.pytesseract.tesseract_cmd
    )

    if not executable.is_file():

        raise RuntimeError(
            f"Configured Tesseract executable is missing: "
            f"{executable}"
        )

    tessdata_path = DEFAULT_TESSDATA_PATH.resolve()

    if not tessdata_path.is_dir():

        raise RuntimeError(
            f"Project tessdata folder not found: "
            f"{tessdata_path}"
        )

    os.environ["TESSDATA_PREFIX"] = str(
        tessdata_path
    )

    required_languages = {
        language.strip()
        for language in cfg.url_ocr_language.split("+")
        if language.strip()
    }

    configured_languages = {
        language.strip()
        for language in cfg.ocr_languages.split("+")
        if language.strip()
    }

    try:

        version = pytesseract.get_tesseract_version()

        installed_languages = set(
            pytesseract.get_languages(config="")
        )

    except Exception as exc:

        raise RuntimeError(
            f"Tesseract verification failed: {exc}"
        ) from exc

    missing_required = (
        required_languages - installed_languages
    )

    if missing_required:

        raise RuntimeError(
            "Required Tesseract OCR language data missing: "
            + ", ".join(sorted(missing_required))
        )

    missing_optional = (
        configured_languages - installed_languages
    )

    available_languages = (
        configured_languages & installed_languages
    )

    if missing_optional:

        logger.warning(
            "Optional Tesseract languages are not installed: %s. "
            "Processing will continue with available languages.",
            ", ".join(sorted(missing_optional)),
        )

    # Ensure the required URL OCR language is available.
    available_languages.update(
        required_languages
    )

    result = {
        "executable": str(executable),
        "version": str(version),
        "languages": sorted(available_languages),
        "required_languages": sorted(required_languages),
        "missing_optional_languages": sorted(
            missing_optional
        ),
        "tessdata_path": str(tessdata_path),
    }

    logger.info(
        "Tesseract ready: %s",
        result,
    )

    return result


def _configure_metadata_ocr() -> set[str]:
    """Configure Tesseract for metadata OCR and return installed language codes."""
    try:
        info = _check_tesseract(PipelineConfig())
        installed = set(info.get("languages") or [])
        extra = {
            lang.strip()
            for lang in pytesseract.get_languages(config="")
            if lang and lang.strip()
        }
        return installed | extra
    except Exception as exc:
        logger.warning("Metadata OCR configuration failed: %s", exc)
        return {"eng"}


# ============================================================
# 6. OCR ROTATION GEOMETRY
# ============================================================

def _rotate_image(
    image: Image.Image,
    angle: int,
):

    width, height = image.size

    rotated = image.rotate(
        angle,
        expand=True,
        fillcolor="white",
    )

    geometry = (
        width,
        height,
        rotated.width,
        rotated.height,
        angle,
    )

    return rotated, geometry


def _rotated_to_original(
    x: float,
    y: float,
    geometry,
):

    width, height, rw, rh, angle = geometry

    original_cx = width / 2
    original_cy = height / 2

    rotated_cx = rw / 2
    rotated_cy = rh / 2

    dx = x - rotated_cx
    dy = y - rotated_cy

    theta = math.radians(angle)

    ox = (
        math.cos(theta) * dx
        - math.sin(theta) * dy
        + original_cx
    )

    oy = (
        math.sin(theta) * dx
        + math.cos(theta) * dy
        + original_cy
    )

    return ox, oy


# ============================================================
# 7. OCR URL DETECTION
# ============================================================

def _ocr_url_candidate(
    value: str,
    cfg: PipelineConfig,
) -> bool:

    if _is_old_url(value, cfg):
        return True

    compact = _normalise(value)

    if compact.startswith("www"):
        compact = compact[3:]

    if compact.endswith("com"):
        compact = compact[:-3]

    if len(compact) < 9:
        return False

    score = difflib.SequenceMatcher(
        None,
        compact,
        "kitabosunnat",
    ).ratio()

    return score >= cfg.url_fuzzy_threshold


def _ocr_url_boxes(
    page: pymupdf.Page,
    cfg: PipelineConfig,
) -> list[dict[str, Any]]:

    scale = cfg.ocr_dpi / 72.0

    pix = page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale),
        alpha=False,
    )

    source = Image.frombytes(
        "RGB",
        (pix.width, pix.height),
        pix.samples,
    )

    gray = ImageOps.autocontrast(
        ImageOps.grayscale(source)
    )

    threshold = gray.point(
        lambda value: 255 if value >= 175 else 0
    )

    image_variants = (
        ("gray", gray),
        ("threshold", threshold),
    )

    detections: list[dict[str, Any]] = []

    seen: set[tuple[int, ...]] = set()

    cardinal_angles = {
        0, 90, 180, 270
    }

    for variant_name, base_image in image_variants:

        for angle in cfg.ocr_angles:

            if (
                variant_name == "threshold"
                and angle not in cardinal_angles
            ):
                continue

            rotated, geometry = _rotate_image(
                base_image,
                angle,
            )

            psm_modes = (
                (11, 6)
                if (
                    angle == 0
                    and variant_name == "gray"
                )
                else (11,)
            )

            for psm in psm_modes:

                data = pytesseract.image_to_data(
                    rotated,
                    lang=cfg.url_ocr_language,
                    config=f"--oem 3 --psm {psm}",
                    output_type=Output.DICT,
                )

                lines: dict[
                    tuple[int, int, int],
                    list[int]
                ] = {}

                for index, raw in enumerate(
                    data["text"]
                ):

                    word = (raw or "").strip()

                    try:

                        confidence = float(
                            data["conf"][index]
                        )

                    except (
                        TypeError,
                        ValueError,
                        KeyError,
                    ):

                        confidence = -1.0

                    if (
                        not word
                        or confidence
                        < cfg.min_ocr_confidence
                    ):
                        continue

                    key = (
                        int(data["block_num"][index]),
                        int(data["par_num"][index]),
                        int(data["line_num"][index]),
                    )

                    lines.setdefault(
                        key,
                        [],
                    ).append(index)

                for indexes in lines.values():

                    max_window = min(
                        8,
                        len(indexes),
                    )

                    for window_size in range(
                        1,
                        max_window + 1,
                    ):

                        for offset in range(
                            len(indexes) - window_size + 1
                        ):

                            candidate_indexes = indexes[
                                offset:
                                offset + window_size
                            ]

                            candidate_text = " ".join(
                                (
                                    data["text"][i] or ""
                                ).strip()
                                for i in candidate_indexes
                            )

                            if not _ocr_url_candidate(
                                candidate_text,
                                cfg,
                            ):
                                continue

                            left = min(
                                int(data["left"][i])
                                for i in candidate_indexes
                            )

                            top = min(
                                int(data["top"][i])
                                for i in candidate_indexes
                            )

                            right = max(
                                int(data["left"][i])
                                + int(data["width"][i])
                                for i in candidate_indexes
                            )

                            bottom = max(
                                int(data["top"][i])
                                + int(data["height"][i])
                                for i in candidate_indexes
                            )

                            corners = (
                                _rotated_to_original(
                                    left,
                                    top,
                                    geometry,
                                ),
                                _rotated_to_original(
                                    right,
                                    top,
                                    geometry,
                                ),
                                _rotated_to_original(
                                    right,
                                    bottom,
                                    geometry,
                                ),
                                _rotated_to_original(
                                    left,
                                    bottom,
                                    geometry,
                                ),
                            )

                            x0 = min(
                                point[0]
                                for point in corners
                            ) / scale

                            y0 = min(
                                point[1]
                                for point in corners
                            ) / scale

                            x1 = max(
                                point[0]
                                for point in corners
                            ) / scale

                            y1 = max(
                                point[1]
                                for point in corners
                            ) / scale

                            rect = (
                                pymupdf.Rect(
                                    x0,
                                    y0,
                                    x1,
                                    y1,
                                )
                                & page.rect
                            )

                            if (
                                rect.is_empty
                                or rect.width < 5
                                or rect.height < 3
                            ):
                                continue

                            rect_key = tuple(
                                round(value / 3)
                                for value in (
                                    rect.x0,
                                    rect.y0,
                                    rect.x1,
                                    rect.y1,
                                )
                            )

                            if rect_key in seen:
                                continue

                            seen.add(rect_key)

                            detections.append({
                                "rect": rect,
                                "angle": angle,
                                "ocr_text": candidate_text,
                                "method": (
                                    "ocr"
                                    if _is_old_url(
                                        candidate_text,
                                        cfg,
                                    )
                                    else "ocr_fuzzy"
                                ),
                                "ocr_variant": variant_name,
                                "psm": psm,
                            })

    unique: list[dict[str, Any]] = []

    for item in detections:

        if not any(
            _rects_overlap(
                item["rect"],
                existing["rect"],
            )
            for existing in unique
        ):

            unique.append(item)

    return unique


# ============================================================
# 8. SELECTABLE TEXT DETECTION
# ============================================================

def _native_text_url_boxes(
    page: pymupdf.Page,
    cfg: PipelineConfig,
) -> list[dict[str, Any]]:

    results = []

    raw = page.get_text("dict")

    for block in raw.get("blocks", []):

        for line in block.get("lines", []):

            for span in line.get("spans", []):

                text = span.get("text", "")

                if not _is_old_url(text, cfg):
                    continue

                rect = (
                    pymupdf.Rect(span["bbox"])
                    & page.rect
                )

                if rect.is_empty:
                    continue

                direction = span.get(
                    "dir",
                    (1, 0),
                )

                angle = 0

                if direction and len(direction) >= 2:

                    angle = round(
                        math.degrees(
                            math.atan2(
                                direction[1],
                                direction[0],
                            )
                        )
                    )

                results.append({
                    "rect": rect,
                    "angle": angle,
                    "ocr_text": text,
                    "method": "native_text",
                })

    return results


# ============================================================
# 9. URL REPLACEMENT
# ============================================================

def _replacement_rect(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    cfg: PipelineConfig,
) -> pymupdf.Rect:

    pad = cfg.url_padding_points

    return pymupdf.Rect(
        max(
            page.rect.x0,
            rect.x0 - pad,
        ),
        max(
            page.rect.y0,
            rect.y0 - pad,
        ),
        min(
            page.rect.x1,
            rect.x1 + pad,
        ),
        min(
            page.rect.y1,
            rect.y1 + pad,
        ),
    )


def _replace_detected_urls(
    page: pymupdf.Page,
    detections: list[dict[str, Any]],
    cfg: PipelineConfig,
) -> list[dict[str, Any]]:

    unique = []

    for item in detections:

        if not any(
            _rects_overlap(
                item["rect"],
                old["rect"],
            )
            for old in unique
        ):

            unique.append(item)

    prepared = []

    for item in unique:

        target = _replacement_rect(
            page,
            item["rect"],
            cfg,
        )

        page.add_redact_annot(
            target,
            fill=(1, 1, 1),
        )

        prepared.append(
            (item, target)
        )

    if prepared:

        page.apply_redactions(
            images=0,
            graphics=0,
            text=0,
        )

    for item, target in prepared:

        page.draw_rect(
            target,
            color=None,
            fill=(1, 1, 1),
            overlay=True,
        )

    results = []

    for item, target in prepared:

        detected_angle = int(
            item.get("angle", 0)
        ) % 360

        vertical_stamp = (
            detected_angle in (90, 270)
        )

        available_width = (
            target.height
            if vertical_stamp
            else target.width
        )

        available_height = (
            target.width
            if vertical_stamp
            else target.height
        )

        fontsize = min(
            10.0,
            max(
                4.5,
                available_height * 0.78,
            ),
        )

        width_based_size = (
            available_width
            / max(
                len(cfg.website_text) * 0.58,
                1,
            )
        )

        fontsize = max(
            4.0,
            min(
                fontsize,
                width_based_size,
            ),
        )

        inserted = page.insert_textbox(
            target,
            cfg.website_text,
            fontsize=fontsize,
            fontname="helv",
            color=(0.02, 0.20, 0.15),
            align=pymupdf.TEXT_ALIGN_CENTER,
            rotate=(
                detected_angle
                if detected_angle in (
                    90, 180, 270
                )
                else 0
            ),
            overlay=True,
        )

        success = inserted >= 0

        results.append({
            "method": item["method"],
            "old_text": item["ocr_text"],
            "bbox": _json_rect(item["rect"]),
            "old_url_erased": True,
            "replacement_inserted": success,
            "replacement": (
                cfg.website_text
                if success
                else None
            ),
            "manual_review_required": not success,
            "angle_search": item.get(
                "angle",
                0,
            ),
            "note": (
                "Replacement inserted."
                if success
                else (
                    "Old URL covered, but replacement "
                    "did not fit. Manual review required."
                )
            ),
        })

    return results


# ============================================================
# 10. FOOTER REPLACEMENT
# ============================================================

def _replace_footer_band(
    page: pymupdf.Page,
    cfg: PipelineConfig,
) -> dict[str, Any]:

    if not cfg.replace_footer_band:

        return {
            "cleared": False,
            "url_inserted": False,
        }

    band_height = (
        page.rect.height
        * cfg.footer_band_fraction
    )

    footer_band = pymupdf.Rect(
        page.rect.x0,
        page.rect.y1 - band_height,
        page.rect.x1,
        page.rect.y1,
    )

    page.draw_rect(
        footer_band,
        color=None,
        fill=(1, 1, 1),
        overlay=True,
    )

    inserted = False

    if cfg.insert_footer_url:

        text_rect = pymupdf.Rect(
            page.rect.x0 + 20,
            page.rect.y1 - min(
                24,
                band_height * 0.70,
            ),
            page.rect.x1 - 20,
            page.rect.y1 - 6,
        )

        result = page.insert_textbox(
            text_rect,
            cfg.footer_text,
            fontsize=8,
            fontname="helv",
            color=(0.02, 0.20, 0.15),
            align=pymupdf.TEXT_ALIGN_CENTER,
            overlay=True,
        )

        inserted = result >= 0

    return {
        "cleared": True,
        "url_inserted": inserted,
        "band_bbox": _json_rect(footer_band),
        "note": (
            "The configured bottom band was covered. "
            "Page numbers and body content inside this band "
            "may also be covered."
        ),
    }


# ============================================================
# 11. HEADER REPORT
# ============================================================

def _header_report(
    page: pymupdf.Page,
    detections: list[dict[str, Any]],
    cfg: PipelineConfig,
) -> dict[str, Any]:

    if not cfg.replace_old_header_url:

        return {
            "old_header_found": False,
            "replacement_handled": False,
        }

    header_limit = (
        page.rect.y0
        + page.rect.height * 0.15
    )

    found = any(
        item["rect"].y0 <= header_limit
        for item in detections
    )

    return {
        "old_header_found": found,
        "replacement_handled": found,
        "note": (
            "Header URL replacement is handled by "
            "the page URL replacement routine."
            if found
            else "No old header URL detected."
        ),
    }


# ============================================================
# 12. DISCLAIMER PAGE REPLACEMENT
# ============================================================

def _insert_disclaimer(
    doc: pymupdf.Document,
    image_path: Path,
) -> dict[str, Any]:

    if not image_path.exists():

        raise FileNotFoundError(
            f"Disclaimer image not found: {image_path}"
        )

    with Image.open(image_path) as image:

        image_width, image_height = image.size

    if (
        image_width <= 0
        or image_height <= 0
    ):

        raise ValueError(
            "Disclaimer image dimensions are invalid."
        )

    if len(doc) >= 2:

        old_page = doc[1]

        page_width = old_page.rect.width
        page_height = old_page.rect.height
        rotation = old_page.rotation

        doc.delete_page(1)

        replaced_existing_page = True

    else:

        first_page = doc[0]

        page_width = first_page.rect.width
        page_height = first_page.rect.height

        rotation = 0

        replaced_existing_page = False

    new_page = doc.new_page(
        pno=1,
        width=page_width,
        height=page_height,
    )

    image_ratio = (
        image_width / image_height
    )

    page_ratio = (
        page_width / page_height
    )

    if image_ratio > page_ratio:

        draw_width = page_width
        draw_height = draw_width / image_ratio

    else:

        draw_height = page_height
        draw_width = draw_height * image_ratio

    x0 = (
        page_width - draw_width
    ) / 2

    y0 = (
        page_height - draw_height
    ) / 2

    target = pymupdf.Rect(
        x0,
        y0,
        x0 + draw_width,
        y0 + draw_height,
    )

    new_page.insert_image(
        target,
        filename=str(image_path),
        keep_proportion=True,
        overlay=True,
    )

    if rotation:
        new_page.set_rotation(rotation)

    return {
        "page": 2,
        "image": str(image_path),
        "page_size": [
            round(page_width, 2),
            round(page_height, 2),
        ],
        "image_bbox": _json_rect(target),
        "replaced_existing_page": replaced_existing_page,
        "fit": "contain",
    }


# ============================================================
# 13. PDF INSPECTION / METADATA EXTRACTION
# ============================================================

METADATA_FIELDS = (
    "title",
    "author",
    "publisher",
    "category",
)

METADATA_LABELS = {
    "title": "Title",
    "author": "Author",
    "publisher": "Publisher",
    "category": "Category",
}


def _normalise_metadata_result(
    extracted: dict[str, Any],
) -> dict[str, Any]:
    """
    Keep the metadata result consistent.

    Exactly four bibliographic fields are maintained.
    Missing field status/confidence/source values receive
    safe defaults instead of being treated as verified.
    """

    metadata = {}

    raw_status = extracted.get(
        "field_status",
        {},
    ) or {}

    raw_confidence = extracted.get(
        "field_confidence",
        {},
    ) or {}

    raw_sources = extracted.get(
        "field_sources",
        {},
    ) or {}

    field_status = {}
    field_confidence = {}
    field_sources = {}

    for field in METADATA_FIELDS:

        value = extracted.get(field, "")

        if value is None:
            value = ""

        if not isinstance(value, str):
            value = str(value).strip()

        metadata[field] = value.strip()

        status = raw_status.get(field)

        if not status:
            status = (
                "needs_review"
                if metadata[field]
                else "not_set"
            )

        field_status[field] = str(status).lower()

        try:

            confidence = float(
                raw_confidence.get(field, 0.0)
            )

        except (
            TypeError,
            ValueError,
        ):

            confidence = 0.0

        field_confidence[field] = max(
            0.0,
            min(1.0, confidence),
        )

        source = raw_sources.get(field)

        field_sources[field] = (
            str(source)
            if source
            else "not_found"
        )

    metadata["field_status"] = field_status
    metadata["field_confidence"] = field_confidence
    metadata["field_sources"] = field_sources

    return metadata


def inspect_pdf(
    pdf_path: str | Path,
    original_filename: Optional[str] = None,
) -> dict[str, Any]:
    """
    Inspect a PDF and extract exactly four metadata fields.

    Metadata extractor:
        app.services.metadata_extractor.extract_book_metadata

    Fields:
        title
        author
        publisher
        category

    The original uploaded filename is passed as a fallback
    suggestion. The metadata extractor controls extraction
    confidence and status.
    """

    path = Path(pdf_path)

    empty_metadata = {
        "title": "",
        "author": "",
        "publisher": "",
        "category": "",

        "field_status": {
            "title": "needs_review",
            "author": "needs_review",
            "publisher": "needs_review",
            "category": "needs_review",
        },

        "field_confidence": {
            "title": 0.0,
            "author": 0.0,
            "publisher": 0.0,
            "category": 0.0,
        },

        "field_sources": {
            "title": "not_found",
            "author": "not_found",
            "publisher": "not_found",
            "category": "not_found",
        },

        "review_required": True,
        "review_reasons": [
            "PDF metadata could not be extracted."
        ],
    }

    if not path.exists():

        return {
            "status": "failed",
            "stage": "inspection",
            "message": f"PDF not found: {path}",
            "metadata": {
                **empty_metadata,
                "review_reasons": [
                    "PDF file not found."
                ],
            },
        }

    reasons: list[str] = []

    try:

        with pymupdf.open(path) as doc:

            if not doc.is_pdf or len(doc) == 0:

                raise ValueError(
                    "Invalid or empty PDF."
                )

            filename_title = _clean_original_filename(
                original_filename,
                path,
            )

            extracted = extract_book_metadata(
                doc,
                doc.metadata or {},
                filename_title,
            )

            if not isinstance(extracted, dict):

                raise TypeError(
                    "Metadata extractor must return a dictionary."
                )

            metadata = _normalise_metadata_result(
                extracted
            )

            field_status = metadata["field_status"]
            field_sources = metadata["field_sources"]

            for field in METADATA_FIELDS:

                label = METADATA_LABELS[field]
                value = metadata[field]
                status = field_status[field]
                source = field_sources[field]

                if not value:

                    reasons.append(
                        f"{label} could not be extracted. "
                        "Please enter it."
                    )

                    continue

                if status in (
                    "needs_review",
                    "suggested",
                    "not_set",
                    "unknown",
                ):

                    reasons.append(
                        f"{label} requires verification."
                    )

                # Filename-derived title is always a suggestion.
                if (
                    field == "title"
                    and source in (
                        "filename_fallback",
                        "filename_suggestion",
                    )
                ):

                    reasons.append(
                        "Title was suggested from the uploaded "
                        "filename; please verify it."
                    )

            # Remove duplicate reasons while preserving order.
            reasons = list(
                dict.fromkeys(reasons)
            )

            metadata.update({
                "page_count": len(doc),
                "metadata_reviewed": False,

                "extraction_method": (
                    "dedicated_metadata_extractor_"
                    "native_text_and_first_pages_ocr"
                ),

                "review_required": bool(reasons),
                "review_reasons": reasons,
            })

            return {
                "status": (
                    "needs_review"
                    if reasons
                    else "ready"
                ),

                "stage": (
                    "metadata_review"
                    if reasons
                    else "metadata_extracted"
                ),

                "message": (
                    "PDF inspected. Please verify the four "
                    "bibliographic fields before processing."
                    if reasons
                    else "PDF metadata extracted successfully."
                ),

                "metadata": metadata,
            }

    except Exception as exc:

        logger.exception(
            "PDF inspection failed."
        )

        return {
            "status": "failed",
            "stage": "inspection",
            "message": str(exc),
            "metadata": {
                **empty_metadata,
                "review_reasons": [
                    str(exc)
                ],
            },
        }


# ============================================================
# 14. MAIN PROCESSING FUNCTION WITH LIVE PROGRESS
# ============================================================

def process_pdf(
    input_pdf: str | Path,
    output_pdf: str | Path,
    disclaimer_image_path: str | Path | None = None,
    config: Optional[PipelineConfig] = None,
    progress_callback: Optional[
        Callable[[int, str, str], None]
    ] = None,
) -> dict[str, Any]:
    """
    Process one PDF and report live progress.

    Callback:
        progress_callback(progress, stage, message)
    """

    cfg = config or PipelineConfig()

    input_path = Path(input_pdf)
    output_path = Path(output_pdf)

    disclaimer_path = (
        Path(disclaimer_image_path)
        if disclaimer_image_path
        else _default_disclaimer_path()
    )

    report: dict[str, Any] = {
        "status": "failed",
        "stage": "initialization",
        "progress": 0,
        "message": "",
        "input": str(input_path),
        "output_path": str(output_path),
        "original_pages": 0,
        "final_pages": 0,
        "disclaimer": None,
        "pages": [],
        "warnings": [],
        "manual_review_required": False,
        "ocr_engine": None,
    }

    doc = None

    temp_output = output_path.with_name(
        output_path.stem
        + ".processing.tmp.pdf"
    )

    def notify(
        progress: int,
        stage: str,
        message: str,
    ) -> None:

        safe_progress = max(
            0,
            min(100, int(progress)),
        )

        report["progress"] = safe_progress
        report["stage"] = stage
        report["message"] = message

        logger.info(
            "PDF progress: %s%% | stage=%s | %s",
            safe_progress,
            stage,
            message,
        )

        if progress_callback is None:
            return

        try:

            progress_callback(
                safe_progress,
                stage,
                message,
            )

        except Exception:

            logger.exception(
                "Progress callback failed at %s%%.",
                safe_progress,
            )

    try:

        notify(
            0,
            "initialization",
            "Initializing PDF processing.",
        )

        if not input_path.exists():

            raise FileNotFoundError(
                f"Input PDF not found: {input_path}"
            )

        if input_path.resolve() == output_path.resolve():

            raise ValueError(
                "Input and output paths must be different."
            )

        if not disclaimer_path.exists():

            raise FileNotFoundError(
                f"Disclaimer image not found: "
                f"{disclaimer_path}"
            )

        notify(
            5,
            "ocr_validation",
            "Validating Tesseract OCR and available language data.",
        )

        report["ocr_engine"] = _check_tesseract(cfg)

        missing_optional = report["ocr_engine"].get(
            "missing_optional_languages",
            [],
        )

        if missing_optional:

            report["warnings"].append(
                "Optional OCR languages unavailable: "
                + ", ".join(missing_optional)
            )

        output_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        notify(
            10,
            "opening_pdf",
            "Opening original PDF.",
        )

        doc = pymupdf.open(input_path)

        if not doc.is_pdf or len(doc) == 0:

            raise ValueError(
                "Input PDF is invalid or empty."
            )

        report["original_pages"] = len(doc)

        notify(
            15,
            "disclaimer_replacement",
            "Replacing or inserting the disclaimer page.",
        )

        report["disclaimer"] = _insert_disclaimer(
            doc,
            disclaimer_path,
        )

        total_pages = len(doc)

        notify(
            20,
            "branding_and_ocr",
            (
                "Starting OCR and branding for "
                f"{total_pages} pages."
            ),
        )

        for page_index in range(total_pages):

            page = doc[page_index]

            page_number = page_index + 1

            page_start_progress = (
                20
                + int(
                    60
                    * page_index
                    / max(total_pages, 1)
                )
            )

            notify(
                page_start_progress,
                "branding_and_ocr",
                (
                    f"Processing page {page_number} "
                    f"of {total_pages}."
                ),
            )

            if page_number == 2:

                report["pages"].append({
                    "page": 2,
                    "role": "disclaimer",
                    "old_urls_replaced": 0,
                    "footer": {
                        "cleared": False,
                        "note": (
                            "Supplied disclaimer design preserved."
                        ),
                    },
                    "manual_review_required": False,
                })

                page_progress = (
                    20
                    + int(
                        60
                        * (page_index + 1)
                        / max(total_pages, 1)
                    )
                )

                notify(
                    page_progress,
                    "branding_and_ocr",
                    (
                        "Disclaimer page preserved. "
                        f"Completed page {page_number} "
                        f"of {total_pages}."
                    ),
                )

                continue

            page_report: dict[str, Any] = {
                "page": page_number,
                "role": (
                    "first_page"
                    if page_number == 1
                    else "book_content"
                ),
            }

            native = _native_text_url_boxes(
                page,
                cfg,
            )

            try:

                ocr = _ocr_url_boxes(
                    page,
                    cfg,
                )

            except Exception as exc:

                ocr = []

                page_report["ocr_error"] = str(exc)

                page_report[
                    "manual_review_required"
                ] = True

                report["warnings"].append(
                    f"Page {page_number}: OCR failed: {exc}"
                )

                logger.exception(
                    "OCR failed on page %s",
                    page_number,
                )

            detections = native + ocr

            replacements = _replace_detected_urls(
                page,
                detections,
                cfg,
            )

            header = _header_report(
                page,
                detections,
                cfg,
            )

            footer = _replace_footer_band(
                page,
                cfg,
            )

            manual_review = (
                any(
                    item["manual_review_required"]
                    for item in replacements
                )
                or bool(
                    page_report.get("ocr_error")
                )
                or (
                    cfg.insert_footer_url
                    and not footer.get(
                        "url_inserted",
                        False,
                    )
                )
            )

            page_report.update({
                "old_urls_replaced": len(replacements),
                "detections": replacements,
                "header": header,
                "footer": footer,
                "manual_review_required": manual_review,
            })

            if manual_review:

                report[
                    "manual_review_required"
                ] = True

            report["pages"].append(
                page_report
            )

            page_progress = (
                20
                + int(
                    60
                    * (page_index + 1)
                    / max(total_pages, 1)
                )
            )

            notify(
                page_progress,
                "branding_and_ocr",
                (
                    f"Completed page {page_number} "
                    f"of {total_pages}. "
                    f"Old URLs replaced: "
                    f"{len(replacements)}."
                ),
            )

        notify(
            85,
            "saving",
            "Saving processed PDF.",
        )

        if temp_output.exists():
            temp_output.unlink()

        doc.save(
            temp_output,
            garbage=4,
            deflate=True,
            clean=True,
        )

        doc.close()
        doc = None

        # Replace final output only after temporary save succeeds.
        temp_output.replace(output_path)

        notify(
            95,
            "verification",
            "Verifying generated PDF and disclaimer page.",
        )

        with pymupdf.open(output_path) as verify_doc:

            report["final_pages"] = len(verify_doc)

            if len(verify_doc) < 2:

                raise RuntimeError(
                    "Output verification failed: "
                    "disclaimer page is missing."
                )

            if (
                len(verify_doc)
                != report["original_pages"]
            ):

                report["warnings"].append(
                    "Final page count differs from original."
                )

            if verify_doc[1].rect.is_empty:

                raise RuntimeError(
                    "Output verification failed: "
                    "disclaimer page is invalid."
                )

        report["status"] = "completed"

        report["output_path"] = str(
            output_path
        )

        notify(
            100,
            "completed",
            (
                "PDF processing completed. "
                "Review the generated PDF and page-wise report."
            ),
        )

        return report

    except Exception as exc:

        logger.exception(
            "PDF processing failed: %s",
            input_path,
        )

        report["status"] = "failed"

        report["manual_review_required"] = True

        notify(
            report.get("progress", 0),
            "failed",
            str(exc),
        )

        try:

            if temp_output.exists():
                temp_output.unlink()

        except OSError:

            logger.warning(
                "Could not remove temporary output: %s",
                temp_output,
            )

        return report

    finally:

        if doc is not None:
            doc.close()