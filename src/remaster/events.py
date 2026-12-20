"""Structured JSON event journal for HTTP requests and Jobs."""

from datetime import UTC, datetime
import json
import logging
import os
import sys
from typing import Any
from uuid import uuid4

EVENTS_LOGGER_NAME = "remaster.events"
_logger = logging.getLogger(EVENTS_LOGGER_NAME)


class _EventStreamHandler(logging.StreamHandler):
    _remaster_events = True


def configure_events(level: str | int | None = None) -> None:
    """Attach one JSON stream handler to the event logger."""
    if level is None:
        level = os.environ.get("LOG_LEVEL", "INFO")
    if isinstance(level, str):
        level = getattr(logging, level.upper(), logging.INFO)
    _logger.setLevel(level)
    _logger.propagate = False
    if not any(isinstance(handler, _EventStreamHandler) for handler in _logger.handlers):
        handler = _EventStreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        _logger.addHandler(handler)


def new_correlation_id() -> str:
    return str(uuid4())


def log_event(event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """Emit one JSON line. Callers pass only safe metadata, never secrets or document content."""
    payload: dict[str, Any] = {
        "time": datetime.now(UTC).isoformat(),
        "level": logging.getLevelName(level),
        "event": event,
    }
    payload.update(fields)
    _logger.log(level, json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str))
