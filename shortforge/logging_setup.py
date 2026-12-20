"""Logging setup: rich console + rotating files, with secret redaction."""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

from rich.console import Console
from rich.logging import RichHandler

from .config import Config, redact

_FMT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_configured = False


class RedactingFilter(logging.Filter):
    """Strip credential shapes from every record before it is emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - never break logging
            return True
        redacted = redact(msg)
        if redacted != msg:
            record.msg = redacted
            record.args = ()
        return True


def setup_logging(cfg: Config, *, console: bool = True,
                  name: str = "shortforge") -> logging.Logger:
    """Configure root 'shortforge' logger once; return it."""
    global _configured
    logger = logging.getLogger(name)
    if _configured:
        return logger

    logger.setLevel(getattr(logging, cfg.log_level, logging.INFO))
    logger.propagate = False

    redactor = RedactingFilter()

    if console:
        rich_handler = RichHandler(
            console=Console(stderr=True),
            show_path=False,
            rich_tracebacks=True,
            markup=False,
        )
        rich_handler.setFormatter(logging.Formatter("%(message)s"))
        rich_handler.addFilter(redactor)
        logger.addHandler(rich_handler)

    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        cfg.log_dir / "shortforge.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter(_FMT))
    file_handler.addFilter(redactor)
    logger.addHandler(file_handler)

    # Route noisy third-party loggers through our redactor too.
    for noisy in ("urllib3", "requests", "playwright", "PIL"):
        ext = logging.getLogger(noisy)
        ext.addFilter(redactor)
        if not ext.handlers:
            ext.addHandler(file_handler)

    _configured = True
    return logger


def get_logger(suffix: str = "") -> logging.Logger:
    base = logging.getLogger("shortforge")
    return base.getChild(suffix) if suffix else base
