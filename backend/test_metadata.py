"""
Diagnostic: shows what the extractor reads from the LATEST uploaded PDF.
No path needed - it picks the newest file from the storage/staging folder.

Run from the backend folder:
    python test_metadata.py

(Optional) test a specific file:
    python test_metadata.py "D:\\books\\book.pdf"
"""
import json
import sys
from pathlib import Path

import pymupdf

from app.services.metadata_extractor import _native_lines, extract_book_metadata


def newest_uploaded_pdf() -> Path:
    folders = []
    try:
        from app.core.config import storage_path
        folders.append(Path(storage_path()) / "staging")
    except Exception:
        pass
    folders += [Path("storage") / "staging", Path("app") / "storage" / "staging"]

    for folder in folders:
        if folder.is_dir():
            pdfs = sorted(folder.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
            if pdfs:
                print(f"Using latest upload: {pdfs[0]}\n")
                return pdfs[0]
    sys.exit("No uploaded PDF found in storage\\staging. Upload a PDF in the tool first.")


path = Path(sys.argv[1]) if len(sys.argv) > 1 else newest_uploaded_pdf()
filename_title = path.stem.replace("_", " ").replace("-", " ")

with pymupdf.open(path) as doc:
    meta = doc.metadata or {}
    print("PDF embedded metadata:", {k: meta.get(k) for k in ("title", "author", "subject")})
    print("\n=== LINES READ FROM FIRST PAGES ===")
    for n in range(min(10, len(doc))):
        lines = _native_lines(doc[n], n)
        print(f"\n-- page {n + 1}: {len(lines)} native lines")
        for line in lines[:25]:
            print(f"   [{line.source} size={line.size:.1f} conf={line.conf:.0f}] {line.text[:90]}")
    print("\n=== RESULT ===")
    print(json.dumps(extract_book_metadata(doc, meta, filename_title), ensure_ascii=False, indent=2))
