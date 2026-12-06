"""Structured logging with secret redaction for the live worker (Phase A).

Two output modes are supported:

* **Plain text** -- the exact format the worker has always used
  (:data:`LEGACY_FORMAT`), wrapped so bot tokens and Rayu keys are masked.
* **JSON lines** -- one JSON object per record with ``ts``, ``level``,
  ``name`` and ``message``, plus ``request_id`` / ``chat_id`` / ``user_id``
  when the record carries them. This is what log shippers and the health
  tooling expect in production.

:func:`redact` is a pure function so it can be reused anywhere text is about
to leave the process (logs, CLI output, error reports).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Iterable

__all__ = [
    "LEGACY_FORMAT",
    "JsonFormatter",
    "RedactingFormatter",
    "configure_logging",
    "redact",
]

#: The plain-text format used before Phase A. Kept byte-for-byte identical.
LEGACY_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

#: Telegram bot tokens look like ``123456789:AA...`` (8-10 digits, a colon and
#: at least 30 token characters). Matching the shape, not a known value, means
#: rotated or unknown tokens are masked too.
_TELEGRAM_TOKEN_RE = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{30,}")

#: Rayu gateway keys look like ``rayu_sk_live_...``.
_RAYU_KEY_RE = re.compile(r"rayu_sk_[A-Za-z0-9_-]+")

_REDACTED = "***"

#: Extra record attributes copied into a JSON line when present.
_CONTEXT_KEYS = ("request_id", "chat_id", "user_id")

#: Module-level handle on the handler we installed, so repeated calls replace
#: our own handler instead of silently skipping (or duplicating) work. Other
#: handlers -- for example a test runner's capture handler -- are left alone.
_installed_handler: logging.Handler | None = None


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with credentials replaced by ``***``.

    Args:
        text: Arbitrary text, typically a log message.
        secrets: Credential values the caller already holds. They are masked
            literally, before the shape-based patterns, so a rotated or
            unusual-format token is still hidden. Values shorter than 8
            characters are ignored, since masking a common word would blank
            out unrelated text.

    Returns:
        The same text with every secret-shaped substring masked.
    """

    masked = str(text)
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 8:
            masked = masked.replace(secret, _REDACTED)
    masked = _TELEGRAM_TOKEN_RE.sub(_REDACTED, masked)
    return _RAYU_KEY_RE.sub(_REDACTED, masked)


class _StderrHandler(logging.StreamHandler):
    """Write to the *current* ``sys.stderr``.

    :class:`logging.StreamHandler` binds its stream when it is constructed.
    Long-lived processes and test runners replace ``sys.stderr`` later, so the
    stream is re-read on every emit instead of keeping a stale, possibly closed
    object.
    """

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


class RedactingFormatter(logging.Formatter):
    """Plain-text formatter that masks secrets in the whole formatted record.

    The output layout is untouched: only :data:`LEGACY_FORMAT`-shaped output
    with redacted content is produced. Formatting happens first and redaction
    second, so a credential inside a traceback is masked as well.
    """

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class JsonFormatter(logging.Formatter):
    """Formatter emitting exactly one JSON object per record.

    Keys are ``ts``, ``level``, ``name`` and ``message``. ``request_id``,
    ``chat_id`` and ``user_id`` are added only when the log record defines
    them, so ordinary log lines stay small. A traceback, when present, is
    appended to ``message`` rather than adding a key, so the documented key
    set stays stable.
    """

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(
                record.created, timezone.utc
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "name": record.name,
            "message": redact(message),
        }
        for key in _CONTEXT_KEYS:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        return json.dumps(payload, ensure_ascii=False, default=str)


def _env_flag(name: str) -> bool:
    """Return whether the environment flag ``name`` is truthy."""

    return str(os.environ.get(name, "")).strip().lower() in {"1", "true", "yes", "on"}


def _level_number(level: str | int) -> int:
    """Translate a level name (or number) to the numeric logging level."""

    if isinstance(level, int):
        return level
    resolved = logging.getLevelNamesMapping().get(str(level).strip().upper())
    return resolved if resolved is not None else logging.INFO


def configure_logging(level: str | int = "INFO", json_logs: bool | None = None) -> None:
    """Install the worker's root log handler.

    Args:
        level: Level name (``"DEBUG"``, ``"INFO"``, ...) or numeric level.
            Unknown names fall back to ``INFO``.
        json_logs: Emit JSON lines when true and the legacy plain-text format
            when false. ``None`` reads the ``JSON_LOGS`` environment flag,
            which defaults to false, so behaviour only changes when asked.

    Replacing our own previously installed handler keeps repeated calls
    idempotent, while handlers owned by other tools are preserved.
    """

    global _installed_handler

    resolved_json = _env_flag("JSON_LOGS") if json_logs is None else bool(json_logs)
    root = logging.getLogger()
    if _installed_handler is not None:
        root.removeHandler(_installed_handler)
    handler = _StderrHandler()
    handler.setFormatter(JsonFormatter() if resolved_json else RedactingFormatter(LEGACY_FORMAT))
    root.addHandler(handler)
    root.setLevel(_level_number(level))
    _installed_handler = handler
