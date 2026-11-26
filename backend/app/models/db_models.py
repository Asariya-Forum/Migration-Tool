
from datetime import datetime, timezone

from sqlalchemy import String, Integer, DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class MigrationJobRecord(Base):
    __tablename__ = "migration_jobs"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
    )

    filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(32),
        default="uploaded",
    )

    stage: Mapped[str] = mapped_column(
        String(64),
        default="upload",
    )

    # Individual PDF processing progress: 0 to 100
    progress: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )

    message: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    input_path: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    output_path: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    metadata_json: Mapped[str] = mapped_column(
        Text,
        default="{}",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
