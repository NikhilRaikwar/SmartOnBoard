"""Structured logs for the server and the eval harness.

The formatter redacts known secrets before the line is emitted. Log records
should stay small: ids, timings, and status, not file bodies or headers.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from core.config import known_secrets, load_settings


_CONFIGURED = False


def redact(text: str) -> str:
    cleaned = text
    for secret in known_secrets():
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        event = getattr(record, "event", None)
        if event:
            payload["event"] = event
        if record.exc_info:
            payload["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else "Exception"
        return json.dumps(payload, ensure_ascii=True)


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        return True


def configure_logging(force: bool = False) -> logging.Logger:
    """Attach one handler to the ``smartonboard`` logger."""
    global _CONFIGURED
    logger = logging.getLogger("smartonboard")
    if _CONFIGURED and not force:
        return logger

    settings = load_settings()
    logger.handlers.clear()
    logger.setLevel(getattr(logging, settings.log_level, logging.INFO))
    handler = logging.StreamHandler()
    if settings.log_format == "text":
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    else:
        handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactFilter())
    logger.addHandler(handler)
    logger.propagate = False
    _CONFIGURED = True
    return logger


def log_event(event: str, message: str, level: int = logging.INFO, **fields: Optional[object]) -> None:
    """Emit one structured event. ``fields`` are appended as key=value pairs."""
    logger = logging.getLogger("smartonboard")
    if not logger.handlers:
        configure_logging()
    extra_bits = " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)
    text = f"{message} {extra_bits}".strip()
    logger.log(level, text, extra={"event": event})
