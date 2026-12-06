"""API routes for AsariyaForum PDF Bulk Migration Utility."""

import json
import uuid
import logging
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings, storage_path
from app.core.database import get_db
from app.models.db_models import MigrationJobRecord
from app.services.pipeline import inspect_pdf, process_pdf


router = APIRouter()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------
# REQUEST MODELS
# ---------------------------------------------------------

class MetadataReview(BaseModel):
    title: str = ""
    author: str = ""
    publisher: str = ""
    category: str = ""


# ---------------------------------------------------------
# HELPER FUNCTIONS
# ---------------------------------------------------------

def safe_metadata_json(metadata: dict) -> str:
    """Serialize metadata while preserving Urdu and Arabic."""

    return json.dumps(
        metadata,
        ensure_ascii=False,
    )


def parse_metadata(metadata_json: str | None) -> dict:
    """Safely parse job metadata JSON."""

    try:
        result = json.loads(metadata_json or "{}")

        if isinstance(result, dict):
            return result

    except (json.JSONDecodeError, TypeError):
        logger.exception(
            "Could not parse job metadata JSON."
        )

    return {}


def is_meaningful_metadata_value(value: str) -> bool:
    """
    Reject blank values and numeric/symbol-only OCR garbage.
    Supports Urdu, Arabic, English and other Unicode letters.
    """

    cleaned = (value or "").strip()

    return bool(cleaned) and any(
        character.isalpha()
        for character in cleaned
    )


def serialize(job: MigrationJobRecord) -> dict:
    """Convert a database job record into an API response."""

    metadata = parse_metadata(job.metadata_json)

    output_available = bool(
        job.output_path
        and Path(job.output_path).is_file()
    )

    return {
        "id": job.id,
        "filename": job.filename,
        "size_bytes": job.size_bytes,
        "status": job.status,
        "stage": job.stage,
        "progress": int(job.progress or 0),
        "message": job.message,
        "metadata": metadata,
        "output_available": output_available,
        "created_at": (
            job.created_at.isoformat()
            if job.created_at
            else None
        ),
    }


def get_job_or_404(
    job_id: str,
    db: Session,
) -> MigrationJobRecord:
    """Retrieve a job or raise HTTP 404."""

    job = db.get(
        MigrationJobRecord,
        job_id,
    )

    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Job not found.",
        )

    return job


def get_safe_filename(filename: str) -> str:
    """Remove directory components from an uploaded filename."""

    normalized = filename.replace("\\", "/")

    return Path(normalized).name[:200]


def get_upload_limit_bytes() -> int:
    """Return configured maximum upload size in bytes."""

    try:
        limit_mb = int(settings.max_upload_mb)
    except (TypeError, ValueError):
        limit_mb = 100

    if limit_mb <= 0:
        limit_mb = 100

    return limit_mb * 1024 * 1024


# ---------------------------------------------------------
# HEALTH CHECK
# ---------------------------------------------------------

@router.get("/health")
def health():
    return {
        "status": "ok",
        "service": "AsariyaForum PDF Migration API",
    }


# ---------------------------------------------------------
# LIST MIGRATION JOBS
# ---------------------------------------------------------

@router.get("/jobs")
def list_jobs(
    db: Session = Depends(get_db),
):
    """Return the latest migration jobs with progress."""

    try:

        jobs = (
            db.query(MigrationJobRecord)
            .order_by(
                MigrationJobRecord.created_at.desc()
            )
            .limit(500)
            .all()
        )

        return [
            serialize(job)
            for job in jobs
        ]

    except SQLAlchemyError:

        logger.exception(
            "Could not retrieve migration jobs."
        )

        raise HTTPException(
            status_code=500,
            detail="Could not retrieve migration jobs.",
        )


# ---------------------------------------------------------
# BULK PDF UPLOAD
# ---------------------------------------------------------

@router.post("/jobs/upload")
async def upload_files(
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
):
    """Upload multiple PDFs and inspect their metadata."""

    if not files:
        raise HTTPException(
            status_code=400,
            detail="Please select at least one PDF.",
        )

    root = storage_path()
    staging = root / "staging"

    staging.mkdir(
        parents=True,
        exist_ok=True,
    )

    created_jobs = []
    created_paths = []

    max_upload_bytes = get_upload_limit_bytes()

    try:

        for file in files:

            original_name = file.filename or ""

            safe_filename = get_safe_filename(
                original_name
            )

            if not safe_filename:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "An uploaded file has no valid filename."
                    ),
                )

            if not safe_filename.lower().endswith(".pdf"):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{safe_filename} is not a PDF file. "
                        "Only PDF files are accepted."
                    ),
                )

            job_id = str(uuid.uuid4())

            destination = staging / f"{job_id}.pdf"

            created_paths.append(destination)

            size = 0

            try:

                with destination.open("wb") as output:

                    while True:

                        chunk = await file.read(
                            1024 * 1024
                        )

                        if not chunk:
                            break

                        size += len(chunk)

                        if size > max_upload_bytes:

                            limit_mb = (
                                max_upload_bytes
                                // (1024 * 1024)
                            )

                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    f"{safe_filename} exceeds "
                                    f"the {limit_mb} MB upload limit."
                                ),
                            )

                        output.write(chunk)

                if size == 0:
                    raise HTTPException(
                        status_code=400,
                        detail=f"{safe_filename} is empty.",
                    )

                # -----------------------------------------
                # PDF INSPECTION AND METADATA EXTRACTION
                # -----------------------------------------

                try:

                    result = inspect_pdf(
                        destination,
                        original_filename=safe_filename,
                    )

                except Exception as exc:

                    logger.exception(
                        "PDF inspection failed: %s",
                        safe_filename,
                    )

                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"Could not inspect {safe_filename}. "
                            f"Inspection error: {str(exc)}"
                        ),
                    )

                if not isinstance(result, dict):
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"PDF inspection returned an invalid "
                            f"response for {safe_filename}."
                        ),
                    )

                if result.get("status") == "failed":
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"Could not inspect {safe_filename}: "
                            f"{result.get('message') or 'Invalid PDF.'}"
                        ),
                    )

                # -----------------------------------------
                # NORMALIZE FOUR METADATA FIELDS
                # -----------------------------------------

                metadata = result.get("metadata")

                if not isinstance(metadata, dict):
                    metadata = {}

                metadata = dict(metadata)

                for field in (
                    "title",
                    "author",
                    "publisher",
                    "category",
                ):
                    metadata.setdefault(field, "")

                metadata.setdefault(
                    "review_required",
                    True,
                )

                metadata.setdefault(
                    "review_reasons",
                    [],
                )

                if not isinstance(
                    metadata.get("review_reasons"),
                    list,
                ):
                    metadata["review_reasons"] = []

                # -----------------------------------------
                # FIELD-LEVEL EXTRACTION INFORMATION
                # -----------------------------------------

                for key in (
                    "field_status",
                    "field_confidence",
                    "field_sources",
                ):
                    if not isinstance(metadata.get(key), dict):
                        metadata[key] = {}

                for field in (
                    "title",
                    "author",
                    "publisher",
                    "category",
                ):

                    if not metadata["field_status"].get(field):
                        metadata["field_status"][field] = (
                            "detected"
                            if metadata.get(field)
                            else "needs_review"
                        )

                    if field not in metadata["field_confidence"]:
                        metadata["field_confidence"][field] = (
                            0.5 if metadata.get(field) else 0.0
                        )

                    if not metadata["field_sources"].get(field):
                        metadata["field_sources"][field] = (
                            "unknown"
                            if metadata.get(field)
                            else "not_found"
                        )

                # -----------------------------------------
                # CREATE DATABASE RECORD
                # -----------------------------------------

                job = MigrationJobRecord(
                    id=job_id,
                    filename=safe_filename,
                    size_bytes=size,
                    status=result.get(
                        "status",
                        "needs_review",
                    ),
                    stage=result.get(
                        "stage",
                        "metadata_review",
                    ),
                    progress=0,
                    message=result.get(
                        "message",
                        "PDF uploaded and inspected.",
                    ),
                    input_path=str(
                        destination.resolve()
                    ),
                    metadata_json=safe_metadata_json(
                        metadata
                    ),
                )

                db.add(job)
                db.flush()

                logger.info(
                    "UPLOAD job=%s file=%s size=%d bytes | "
                    "title=%r author=%r publisher=%r category=%r status=%s",
                    job_id,
                    safe_filename,
                    size,
                    metadata.get("title", ""),
                    metadata.get("author", ""),
                    metadata.get("publisher", ""),
                    metadata.get("category", ""),
                    job.status,
                )

                created_jobs.append(
                    serialize(job)
                )

            finally:
                await file.close()

        if not created_jobs:
            raise HTTPException(
                status_code=400,
                detail="Upload one or more valid PDF files.",
            )

        db.commit()

        for job_data in created_jobs:

            saved_job = db.get(
                MigrationJobRecord,
                job_data["id"],
            )

            if saved_job:
                job_data.update(
                    serialize(saved_job)
                )

        return {
            "jobs": created_jobs,
            "count": len(created_jobs),
            "message": (
                "PDF upload and inspection completed."
            ),
        }

    except HTTPException:

        db.rollback()

        for path in created_paths:
            path.unlink(missing_ok=True)

        raise

    except Exception as exc:

        db.rollback()

        logger.exception(
            "Bulk PDF upload failed."
        )

        for path in created_paths:
            path.unlink(missing_ok=True)

        raise HTTPException(
            status_code=500,
            detail=(
                "Bulk PDF upload failed. "
                f"Error: {str(exc)}"
            ),
        )

    finally:

        for file in files:

            try:
                await file.close()
            except Exception:
                pass


# ---------------------------------------------------------
# SAVE / REVIEW METADATA
# ---------------------------------------------------------

@router.put("/jobs/{job_id}/metadata")
def save_metadata(
    job_id: str,
    data: MetadataReview,
    db: Session = Depends(get_db),
):
    """Save manually reviewed book metadata."""

    job = get_job_or_404(
        job_id,
        db,
    )

    if job.status == "processing":
        raise HTTPException(
            status_code=409,
            detail=(
                "Metadata cannot be changed while "
                "this PDF is processing."
            ),
        )

    metadata = parse_metadata(
        job.metadata_json
    )

    metadata["title"] = data.title.strip()
    metadata["author"] = data.author.strip()
    metadata["publisher"] = data.publisher.strip()
    metadata["category"] = data.category.strip()

    metadata["metadata_reviewed"] = True

    field_labels = {
        "title": "Title",
        "author": "Author",
        "publisher": "Publisher",
        "category": "Category",
    }

    reasons = metadata.get(
        "review_reasons",
        [],
    )

    if not isinstance(reasons, list):
        reasons = []

    field_reason_prefixes = (
        "Title ",
        "Author ",
        "Publisher ",
        "Category ",
        "Confirm title",
        "Confirm category",
    )

    reasons = [
        item
        for item in reasons
        if not (
            isinstance(item, str)
            and item.startswith(
                field_reason_prefixes
            )
        )
    ]

    invalid_fields = []

    # ---------------------------------------------
    # VALIDATE THE FOUR REQUIRED FIELDS
    # ---------------------------------------------

    for field, label in field_labels.items():

        value = metadata.get(field, "")

        if not is_meaningful_metadata_value(value):

            invalid_fields.append(field)

            if not value.strip():
                reasons.append(
                    f"{label} is missing; please enter it."
                )
            else:
                reasons.append(
                    f"{label} appears to contain numeric "
                    "or invalid OCR text; please correct it."
                )

    # ---------------------------------------------
    # FIELD-LEVEL MANUAL REVIEW STATUS
    # ---------------------------------------------

    field_status = metadata.get(
        "field_status",
        {},
    )

    field_confidence = metadata.get(
        "field_confidence",
        {},
    )

    field_sources = metadata.get(
        "field_sources",
        {},
    )

    if not isinstance(field_status, dict):
        field_status = {}

    if not isinstance(field_confidence, dict):
        field_confidence = {}

    if not isinstance(field_sources, dict):
        field_sources = {}

    for field in field_labels:

        value = metadata.get(field, "")

        if is_meaningful_metadata_value(value):

            field_status[field] = "manually_reviewed"
            field_confidence[field] = 1.0
            field_sources[field] = "manual_review"

        else:

            field_status[field] = "needs_review"
            field_confidence[field] = 0.0
            field_sources[field] = "not_confirmed"

    metadata["field_status"] = field_status
    metadata["field_confidence"] = field_confidence
    metadata["field_sources"] = field_sources

    # ---------------------------------------------
    # FINAL REVIEW VALIDATION
    # ---------------------------------------------

    metadata["review_required"] = bool(
        invalid_fields
    )

    metadata["review_reasons"] = list(
        dict.fromkeys(reasons)
    )

    job.metadata_json = safe_metadata_json(
        metadata
    )

    job.progress = 0

    if metadata["review_required"]:

        job.stage = "metadata_review"

        job.message = (
            "Metadata saved, but one or more fields are blank "
            "or invalid. Please correct them before processing."
        )

    else:

        job.stage = "ready_to_process"

        job.message = (
            "Metadata saved and required fields passed basic "
            "validation. Please verify the book details before processing."
        )

    try:

        db.commit()
        db.refresh(job)

    except SQLAlchemyError:

        db.rollback()

        logger.exception(
            "Metadata save failed for job %s",
            job_id,
        )

        raise HTTPException(
            status_code=500,
            detail="Could not save metadata.",
        )

    return serialize(job)


# ---------------------------------------------------------
# PROCESS PDF
# ---------------------------------------------------------

@router.post("/jobs/{job_id}/process")
def process_job(
    job_id: str,
    db: Session = Depends(get_db),
):
    """Process a reviewed PDF and save live progress."""

    job = get_job_or_404(
        job_id,
        db,
    )

    input_path = Path(job.input_path)

    if not input_path.is_file():
        raise HTTPException(
            status_code=404,
            detail=(
                "The original uploaded PDF could not be found."
            ),
        )

    metadata = parse_metadata(
        job.metadata_json
    )

    if metadata.get("review_required", True):
        raise HTTPException(
            status_code=409,
            detail=(
                "Metadata review is required before processing. "
                "Please review the title, author, publisher "
                "and category."
            ),
        )

    if job.status == "processing":
        raise HTTPException(
            status_code=409,
            detail="This PDF is already being processed.",
        )

    # ---------------------------------------------
    # INITIALIZE PROCESSING STATE
    # ---------------------------------------------

    job.status = "processing"
    job.stage = "initialization"
    job.progress = 0

    job.message = (
        "PDF processing started. Preparing OCR and branding."
    )

    logger.info(
        "PROCESS START job=%s file=%s | "
        "title=%r author=%r publisher=%r category=%r",
        job_id,
        job.filename,
        metadata.get("title", ""),
        metadata.get("author", ""),
        metadata.get("publisher", ""),
        metadata.get("category", ""),
    )

    try:

        db.commit()
        db.refresh(job)

    except SQLAlchemyError:

        db.rollback()

        raise HTTPException(
            status_code=500,
            detail="Could not update processing status.",
        )

    output_directory = storage_path() / "output"

    output_directory.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_path = (
        output_directory
        / f"{job.id}_asariyaforum.pdf"
    )

    # ---------------------------------------------
    # REAL-TIME DATABASE PROGRESS CALLBACK
    # ---------------------------------------------

    def update_progress(
        progress: int,
        stage: str,
        message: str,
    ) -> None:
        """
        Called by pipeline.py after processing milestones
        and after each PDF page.
        """

        safe_progress = max(
            0,
            min(100, int(progress)),
        )

        try:

            db.query(
                MigrationJobRecord
            ).filter(
                MigrationJobRecord.id == job_id
            ).update(
                {
                    MigrationJobRecord.progress: safe_progress,
                    MigrationJobRecord.stage: stage,
                    MigrationJobRecord.message: message,
                },
                synchronize_session=False,
            )

            db.commit()

        except SQLAlchemyError:

            db.rollback()

            logger.exception(
                "Could not save progress for job %s",
                job_id,
            )

    # ---------------------------------------------
    # PROCESS PDF
    # ---------------------------------------------

    try:

        logger.info(
            "Starting PDF pipeline for job %s (%s)",
            job_id,
            job.filename,
        )

        result = process_pdf(
            input_path,
            output_path,
            progress_callback=update_progress,
        )

        if not isinstance(result, dict):
            raise RuntimeError(
                "PDF pipeline returned an invalid result."
            )

    except Exception as exc:

        logger.exception(
            "PDF processing failed for job %s",
            job_id,
        )

        job = get_job_or_404(
            job_id,
            db,
        )

        job.status = "failed"
        job.stage = "failed"

        job.message = (
            f"PDF processing failed: {str(exc)}"
        )

        try:
            db.commit()
            db.refresh(job)
        except SQLAlchemyError:
            db.rollback()

        raise HTTPException(
            status_code=500,
            detail=job.message,
        )

    # ---------------------------------------------
    # SAVE FINAL PROCESSING RESULT
    # ---------------------------------------------

    logger.info(
        "PDF pipeline finished for job %s "
        "with status=%s stage=%s",
        job_id,
        result.get("status"),
        result.get("stage"),
    )

    job = get_job_or_404(
        job_id,
        db,
    )

    job.status = result.get(
        "status",
        "failed",
    )

    job.stage = result.get(
        "stage",
        "processing",
    )

    job.message = result.get(
        "message",
        "",
    )

    reported_progress = result.get(
        "progress",
        job.progress or 0,
    )

    job.progress = max(
        0,
        min(100, int(reported_progress)),
    )

    if job.status == "completed":

        result_output_path = result.get(
            "output_path"
        )

        if result_output_path:
            final_path = Path(result_output_path)
        else:
            final_path = output_path

        if final_path.is_file():

            job.output_path = str(
                final_path.resolve()
            )

            job.progress = 100

        else:

            job.status = "failed"
            job.stage = "storage"

            job.message = (
                "Processing reported completion, "
                "but the output PDF could not be found."
            )

            job.progress = min(
                job.progress,
                99,
            )

    metadata["processing_result"] = result

    job.metadata_json = safe_metadata_json(
        metadata
    )

    try:

        db.commit()
        db.refresh(job)

    except SQLAlchemyError:

        db.rollback()

        logger.exception(
            "Could not save processing result for %s",
            job_id,
        )

        raise HTTPException(
            status_code=500,
            detail="Could not save the processing result.",
        )

    logger.info(
        "PROCESS END job=%s file=%s | final_status=%s output=%s",
        job_id,
        job.filename,
        job.status,
        job.output_path or "none",
    )

    return serialize(job)


# ---------------------------------------------------------
# DOWNLOAD PROCESSED PDF
# ---------------------------------------------------------

@router.get("/jobs/{job_id}/download")
def download_job(
    job_id: str,
    db: Session = Depends(get_db),
):
    """Download completed processed PDF."""

    job = get_job_or_404(
        job_id,
        db,
    )

    if (
        job.status != "completed"
        or not job.output_path
        or not Path(job.output_path).is_file()
    ):
        raise HTTPException(
            status_code=404,
            detail=(
                "Verified output PDF is not available."
            ),
        )

    logger.info(
        "DOWNLOAD job=%s file=%s output=%s",
        job_id,
        job.filename,
        Path(job.output_path).name,
    )

    return FileResponse(
        path=job.output_path,
        filename=Path(job.output_path).name,
        media_type="application/pdf",
    )