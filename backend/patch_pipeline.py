"""
One-click patch for AsariyaForum backend.

Run from the `backend` folder:
    python patch_pipeline.py

It edits (after making a .bak backup of each):
    app/services/pipeline.py
    app/api/routes.py   (path auto-detected; pass it as 2nd argument if different)
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

PIPELINE = Path(sys.argv[1] if len(sys.argv) > 1 else "app/services/pipeline.py")


def find_routes() -> Path | None:
    if len(sys.argv) > 2:
        return Path(sys.argv[2])
    for candidate in Path("app").rglob("*.py"):
        try:
            text = candidate.read_text(encoding="utf-8")
        except Exception:
            continue
        if "router = APIRouter()" in text and "inspect_pdf" in text:
            return candidate
    return None


def backup(path: Path) -> None:
    target = path.with_suffix(path.suffix + ".bak")
    if not target.exists():
        shutil.copy2(path, target)


def patch_pipeline(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    original = text
    print(f"\n[pipeline] {path}")

    # 1. import
    imp = "from app.services.metadata_extractor import extract_book_metadata"
    if imp not in text:
        text = text.replace("import pytesseract\n", "import pytesseract\n" + imp + "\n", 1)
        print("  + import added")
    else:
        print("  = import already present")

    # 2. call inside inspect_pdf
    new_text, n = re.subn(r"(?<![\w])_extract_book_metadata\(\s*\n(\s+)doc,", r"extract_book_metadata(\n\1doc,", text)
    if n == 0:
        new_text, n = re.subn(r"extracted\s*=\s*_extract_book_metadata\(", "extracted = extract_book_metadata(", text)
    text = new_text
    print("  + inspect_pdf now calls extract_book_metadata" if n else "  = call already updated (or not found)")

    # 3. review message also for 'suggested'
    old = 'elif field_status.get(field) == "needs_review":'
    new = 'elif field_status.get(field) in ("needs_review", "suggested"):'
    if old in text:
        text = text.replace(old, new)
        print("  + 'suggested' fields now flagged for review")
    else:
        print("  = review condition already updated (or not found)")

    # 4. visible marker so you can confirm the new code is running
    marker_old = '"pdf_metadata_native_text_and_first_8_pages_ocr"'
    if marker_old in text:
        text = text.replace(marker_old, '"cover_layout_v2"')
        print("  + extraction_method marker set to cover_layout_v2")

    if text != original:
        backup(path)
        path.write_text(text, encoding="utf-8")
        print("  saved (backup: .bak)")
    else:
        print("  no changes needed")


def patch_routes(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    original = text
    print(f"\n[routes] {path}")

    imp = "from fastapi.concurrency import run_in_threadpool"
    if imp not in text:
        text = text.replace(
            "from fastapi.responses import FileResponse\n",
            "from fastapi.responses import FileResponse\n" + imp + "\n",
            1,
        )
        print("  + import added")

    pattern = re.compile(
        r"result\s*=\s*inspect_pdf\(\s*destination,\s*original_filename=safe_filename,?\s*\)"
    )
    text, n = pattern.subn(
        "result = await run_in_threadpool(\n"
        "                        inspect_pdf,\n"
        "                        destination,\n"
        "                        original_filename=safe_filename,\n"
        "                    )",
        text,
    )
    print("  + inspect_pdf now runs in a thread (server no longer freezes)" if n
          else "  = inspect_pdf call already patched (or not found)")

    if text != original:
        backup(path)
        path.write_text(text, encoding="utf-8")
        print("  saved (backup: .bak)")
    else:
        print("  no changes needed")


if __name__ == "__main__":
    if not PIPELINE.is_file():
        sys.exit(f"Not found: {PIPELINE}. Run this from the backend folder.")
    patch_pipeline(PIPELINE)

    routes = find_routes()
    if routes and routes.is_file():
        patch_routes(routes)
    else:
        print("\n[routes] routes file not found - skipped (pipeline.py patch is the important one).")

    print("\nDone. Now restart the backend, delete the old job and upload the PDF again.")