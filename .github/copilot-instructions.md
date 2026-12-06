# AsariyaForum Migration Tool — Copilot Instructions

## Architecture

Full-stack local tool for bulk PDF processing of Islamic library books (Urdu/Arabic/English content).

```
backend/   FastAPI + SQLAlchemy + PyMuPDF + Tesseract OCR
frontend/  Next.js 14 (App Router) — single-page admin dashboard
storage/
  staging/   uploaded originals (never modified)
  output/    processed PDFs
tessdata/  Urdu trained OCR data (urd.traineddata)
```

**Data flow:**
1. User uploads PDF(s) via dashboard → backend saves to `storage/staging/<uuid>.pdf`
2. `inspect_pdf()` extracts metadata (title/author/publisher/category) immediately on upload
3. User reviews metadata in the UI, then triggers processing
4. `process_pdf()` runs the pipeline: disclaimer insertion → old-brand detection → footer watermark → verification
5. Job status tracked in DB: `uploaded → processing → completed / needs_review / failed / timeout`

**All API routes** are under `/api/v1` (prefix set in `app/main.py`).

**Metadata** is stored as a JSON blob in `MigrationJobRecord.metadata_json` (TEXT column) and parsed/serialized via `parse_metadata()` / `safe_metadata_json()` in `routes.py`.

## Dev Commands

### Backend (run from `backend/`)
```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload
```
API docs: http://127.0.0.1:8000/docs

### Frontend (run from `frontend/`)
```powershell
npm install
npm run dev      # http://localhost:3000
npm run build
npm run lint
```

### Diagnostic / test scripts (run from `backend/`)
```powershell
# Test metadata extraction on the latest uploaded PDF
python test_metadata.py

# Test on a specific file
python test_metadata.py "path\to\book.pdf"
```

### Environment
- Copy `backend/.env.example` → `backend/.env`; set `DATABASE_URL`
- Copy `frontend/.env.local.example` → `frontend/.env.local`
- SQLite fallback: `DATABASE_URL=sqlite:///./asariya_local.db`
- Tesseract must be installed at `C:\Program Files\Tesseract-OCR\tesseract.exe` (Windows default); override via `TESSERACT_EXE` in `.env`

## Key Conventions

### Backend

- **Service separation**: `metadata_extractor.py` owns all metadata extraction logic. `pipeline.py` calls `extract_book_metadata()` from it and must not duplicate that logic.
- **Metadata validation**: Use `is_meaningful_metadata_value()` in `routes.py` to test any user-supplied or extracted metadata string — it accepts Unicode alpha chars (Urdu/Arabic/Latin) and rejects OCR garbage.
- **Job serialization**: Always go through the `serialize()` helper in `routes.py` when returning job data to the frontend. Never expose `MigrationJobRecord` fields directly.
- **Storage paths**: Always derive the storage root via `storage_path()` from `app.core.config` — never hardcode a path relative to CWD.
- **Non-destructive processing**: Old KitaboSunnat branding on scanned/image-only pages is **flagged** (`needs_review`), not automatically replaced. Disclaimer insertion is skipped when a disclaimer is already detected.
- **Watermark deadline**: Controlled by `WATERMARK_TIMEOUT_SECONDS` (default 20s in `.env.example`). A timeout sets status to `timeout` and leaves no output file.
- **OCR languages**: Pipeline uses `eng+urd+ara`; URL-specific OCR uses `eng` only. The Urdu traineddata lives in `tessdata/urd.traineddata` (project root) and `backend/tessdata/`.
- **Config**: All settings come from `app/core/config.py` (`Settings` via pydantic-settings). Add new env vars there before using them anywhere else.
- **Logging**: `setup_logging()` in `app/core/logging_config.py` is called once at startup from `main.py`. Logs rotate at 10 MB, 5 backups, written to `../logs/asariyaforum.log` (configurable via `LOG_DIR` / `LOG_LEVEL` in `.env`). Console level = `LOG_LEVEL`, file level = always DEBUG. Use the `asariyaforum.*` logger hierarchy; never configure logging in individual modules.

### Frontend

- **Single page app**: The entire UI lives in `frontend/app/page.tsx` as a client component (`"use client"`). There is no routing beyond the root page.
- **API base URL**: Read from `process.env.NEXT_PUBLIC_API_BASE_URL`, defaulting to `http://127.0.0.1:8000/api/v1`.
- **Job normalization**: All API responses pass through `normalizeJobs()` to clamp progress (0–100) and ensure `metadata` and `output_available` fields exist before use.
- **TypeScript types**: `Job`, `Metadata`, and `MetadataForm` are defined at the top of `page.tsx`; extend them when adding new API fields.

### Urdu/Arabic content
- Use `json.dumps(..., ensure_ascii=False)` whenever serializing strings that may contain Urdu or Arabic — see `safe_metadata_json()`.
- Regex patterns for old-brand detection use `re.IGNORECASE` and account for OCR noise (e.g., `0` → `o` substitution via `_normalise()`).
