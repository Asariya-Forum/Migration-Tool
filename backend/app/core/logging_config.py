"""
Logging configuration for AsariyaForum Digital Library backend.

Writes structured log lines to a rotating file alongside console output.
Call setup_logging() once at application startup (from main.py).

Log file location:  <LOG_DIR>/asariyaforum.log   (default: ../logs/)
Rotation:           10 MB per file, 5 backups kept
Console level:      driven by LOG_LEVEL setting (default INFO)
File level:         always DEBUG — full detail is preserved on disk
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path


LOG_FORMAT = "%(asctime)s [%(levelname)-8s] %(name)s - %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_configured = False


def setup_logging(log_dir: str | Path, log_level: str = "INFO") -> None:
    """Configure root logger with a rotating file handler and a console handler.

    Safe to call multiple times — subsequent calls are no-ops.
    """
    global _configured
    if _configured:
        return
    _configured = True

    root = logging.getLogger()
    # Only set the root level to DEBUG so all handlers can filter independently.
    root.setLevel(logging.DEBUG)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    # ── Console handler ──────────────────────────────────────────────────────
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    console.setFormatter(formatter)
    root.addHandler(console)

    # ── Rotating file handler ────────────────────────────────────────────────
    log_path = Path(log_dir)
    try:
        log_path.mkdir(parents=True, exist_ok=True)
        log_file = log_path / "asariyaforum.log"
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=10 * 1024 * 1024,  # 10 MB
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)  # capture everything to file
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
        logging.getLogger("asariyaforum").info(
            "File logging started → %s", log_file
        )
    except OSError as exc:
        logging.getLogger("asariyaforum").warning(
            "Could not create log file in %s: %s — logging to console only.",
            log_dir,
            exc,
        )

    # Quiet noisy third-party loggers
    for noisy in ("uvicorn.access", "httpx", "multipart"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
