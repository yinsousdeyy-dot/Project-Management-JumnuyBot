"""Telegram message ingestion for JumnuyBot (SCRUM-32).

The ingestor is the single gateway through which Telegram messages reach the
``messages`` table. It enforces three invariants:

* **Privacy by default** -- only groups that have explicitly been authorized
  may store anything; unknown or revoked chats are silently refused.
* **Idempotence** -- ``(chat_id, message_id)`` is the identity of a message, so
  replaying an update never creates a second row.
* **Robustness** -- arbitrary/malformed Telegram payloads are rejected with
  ``None`` instead of raising, so a bad update can never crash the bot loop.

Media messages (photos, documents, voice notes and so on) are stored with
their Telegram file metadata and a short text label, so a caption-less photo
still becomes searchable. Text-only messages keep their original shape.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from src.config import Database
from src.models import Message

__all__ = ["MessageIngestor", "MEDIA_LABELS"]

#: Human-readable labels used when a media message has no caption.
MEDIA_LABELS: dict[str, str] = {
    "photo": "[photo]",
    "video": "[video]",
    "animation": "[animation]",
    "audio": "[audio]",
    "voice": "[voice]",
    "video_note": "[video note]",
    "sticker": "[sticker]",
    "document": "[document]",
}

#: Media kinds that carry their own file name worth showing in the label.
_NAMED_DOCUMENT_KINDS = frozenset({"document"})

#: Maximum length of a stored file name, to keep rows small and safe.
_FILE_NAME_LIMIT = 200

#: Edit history. Created on construction exactly like ``study_documents``, so an
#: existing database gains the table without a schema migration elsewhere.
_EDIT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS message_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    old_text TEXT NOT NULL DEFAULT '',
    new_text TEXT NOT NULL DEFAULT '',
    edited_at TEXT NOT NULL
)
"""

_EDIT_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_message_edits_message "
    "ON message_edits (chat_id, message_id)"
)


def _utc_now() -> str:
    """Return the current instant as an ISO-8601 UTC string."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _edited_message_of(payload: Any) -> dict[str, Any] | None:
    """Return the edited message mapping of a Telegram update or payload.

    ``{"edited_message": {...}}``, ``{"message": {...}}`` and a bare message
    dictionary are all accepted, so the same payload builder used for ingestion
    can feed the edit path. ``None`` means the payload carries no message.
    """

    if not isinstance(payload, dict):
        return None
    message = payload.get("edited_message")
    if not isinstance(message, dict):
        message = payload.get("message")
    if not isinstance(message, dict):
        message = payload
    return message


def _message_body(message: dict[str, Any]) -> str:
    """Return the stored body for an edited message (caption as fallback).

    An edit that clears the text of a media message keeps the bracketed media
    label, so the message stays findable instead of becoming an empty row. A
    non-media message edited to blank text is stored as an empty body, which
    matches what members now see in Telegram.
    """

    text = message.get("text")
    if text is None:
        text = message.get("caption")
    body = _coerce_text(text)
    if body:
        return body
    media = extract_media(message) or normalize_media(message.get("media"))
    if media is not None:
        return media_label(media)
    return ""


def _coerce_int(value: Any) -> int | None:
    """Coerce a Telegram identifier (``int`` or numeric string) to ``int``.

    Args:
        value: Candidate identifier. Booleans are rejected on purpose because
            ``bool`` is an ``int`` subclass in Python.

    Returns:
        The integer value, or ``None`` when it cannot be coerced safely.
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _epoch_to_iso(value: float) -> str | None:
    """Convert epoch seconds to a UTC ISO-8601 string, or ``None`` if invalid."""

    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_date(value: Any) -> str | None:
    """Normalize a Telegram date to an ISO-8601 UTC string.

    Accepts ``datetime`` instances, epoch numbers, numeric epoch strings and
    already-ISO strings (which are returned unchanged). Anything else -- or a
    value that cannot represent a real timestamp -- yields ``None``.
    """

    if isinstance(value, datetime):
        moment = (
            value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        )
        return moment.astimezone(timezone.utc).isoformat()
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _epoch_to_iso(value)
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return None
        try:
            epoch = float(candidate)
        except ValueError:
            pass
        else:
            return _epoch_to_iso(epoch)
        try:
            datetime.fromisoformat(candidate)
        except ValueError:
            return None
        # An already-ISO timestamp is accepted exactly as supplied.
        return value
    return None


def _extract_chat_id(chat: Any) -> int | None:
    """Extract ``chat.id`` from a Telegram chat object or a bare identifier."""

    if isinstance(chat, dict):
        return _coerce_int(chat.get("id"))
    return _coerce_int(chat)


def _coerce_text(value: Any, limit: int | None = None) -> str:
    """Return ``value`` as trimmed text, optionally capped at ``limit`` chars."""

    if not isinstance(value, str):
        return ""
    text = value.strip()
    if limit is not None and len(text) > limit:
        return text[:limit]
    return text


def _coerce_size(value: Any) -> int:
    """Return a non-negative byte count from a Telegram ``file_size`` value."""

    size = _coerce_int(value)
    if size is None or size < 0:
        return 0
    return size


def normalize_media(media: Any) -> dict[str, Any] | None:
    """Normalize a media mapping into the five stored media columns.

    Unknown or junk values are dropped instead of rejected, so a partially
    formed Telegram payload still stores whatever metadata is usable.

    Args:
        media: Mapping with any of ``media_type``, ``file_name``, ``file_id``,
            ``mime_type`` and ``file_size``. Non-mappings yield ``None``.

    Returns:
        A dictionary with the five media keys, or ``None`` when the mapping
        carries no usable identifier or type.
    """

    if not isinstance(media, dict):
        return None
    normalized = {
        "media_type": _coerce_text(media.get("media_type")),
        "file_name": _coerce_text(media.get("file_name"), _FILE_NAME_LIMIT),
        "file_id": _coerce_text(media.get("file_id")),
        "mime_type": _coerce_text(media.get("mime_type")),
        "file_size": _coerce_size(media.get("file_size")),
    }
    if not (normalized["media_type"] or normalized["file_id"]):
        return None
    return normalized


def media_label(media: dict[str, Any]) -> str:
    """Return the placeholder text stored for a caption-less media message.

    Documents include their file name when known, for example
    ``"[document: handout.pdf]"``. Other kinds use a simple bracketed kind.

    Args:
        media: Normalized media mapping.

    Returns:
        Placeholder label text such as ``"[photo]"``.
    """

    kind = str(media.get("media_type") or "").strip().lower()
    name = str(media.get("file_name") or "").strip()
    if kind in _NAMED_DOCUMENT_KINDS and name:
        return f"[document: {name}]"
    if kind:
        return MEDIA_LABELS.get(kind, f"[{kind}]")
    return "[media]"


def extract_media(message: dict[str, Any]) -> dict[str, Any] | None:
    """Extract media metadata from a raw Telegram message mapping.

    Photos are lists of size variants, so the largest variant is used. The
    other kinds are single objects. A caption-less sticker or voice note still
    yields a usable file id.

    Args:
        message: Raw Telegram message dictionary.

    Returns:
        Normalized media mapping, or ``None`` when the message has no media.
    """

    if not isinstance(message, dict):
        return None

    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        best: dict[str, Any] = {}
        best_area = -1
        for candidate in photos:
            if not isinstance(candidate, dict):
                continue
            width = _coerce_int(candidate.get("width")) or 0
            height = _coerce_int(candidate.get("height")) or 0
            area = width * height
            if area >= best_area:
                best, best_area = candidate, area
        if best:
            return normalize_media(
                {
                    "media_type": "photo",
                    "file_name": "",
                    "file_id": best.get("file_id"),
                    "mime_type": "image/jpeg",
                    "file_size": best.get("file_size"),
                }
            )

    for kind in (
        "document",
        "video",
        "animation",
        "audio",
        "voice",
        "video_note",
        "sticker",
    ):
        item = message.get(kind)
        if not isinstance(item, dict):
            continue
        file_id = item.get("file_id")
        if not _coerce_text(file_id):
            # Stickers and video notes may only expose a thumbnail file id.
            thumbnail = item.get("thumbnail")
            if isinstance(thumbnail, dict):
                file_id = thumbnail.get("file_id")
        return normalize_media(
            {
                "media_type": kind,
                "file_name": item.get("file_name"),
                "file_id": file_id,
                "mime_type": item.get("mime_type"),
                "file_size": item.get("file_size"),
            }
        )

    return None


class MessageIngestor:
    """Validate, authorize and persist messages from Telegram (SCRUM-32).

    Args:
        db: Initialized :class:`~src.config.Database` instance.
        cache: Optional cache (for example ``MessageSearch``) exposing an
            ``invalidate(prefix)`` method. It is called after a successful
            store so stale search results do not survive new messages. The
            ingestor never imports or depends on the cache's concrete type.
    """

    def __init__(self, db: Database, cache: Any | None = None) -> None:
        self.db = db
        self.cache = cache
        self._ensure_edit_table()

    def _ensure_edit_table(self) -> None:
        """Create the ``message_edits`` history table (idempotent).

        The table is created here rather than in :data:`src.config.TABLE_SCHEMA`
        for the same reason as ``study_documents``: it can be added to a live
        database without changing the five-table foundation schema. A closed or
        read-only database is ignored, because edit history is a durability
        nicety and must never prevent ingestion from working.
        """

        for statement in (_EDIT_TABLE_SQL, _EDIT_INDEX_SQL):
            try:
                self.db.execute(statement)
            except (sqlite3.Error, AttributeError):
                # A closed/read-only database or a storage stub without `execute`
                # still ingests; only the edit-history table is unavailable.
                return

    def ingest(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        date: str,
        user_id: int = 0,
        sender_name: str = "",
        media: dict[str, Any] | None = None,
        require_authorization: bool = True,
    ) -> Message | None:
        """Store one message if its chat is authorized and it is not a duplicate.

        Args:
            chat_id: Telegram chat identifier; numeric strings are accepted.
            message_id: Per-chat Telegram message identifier.
            text: Message body. Empty text is accepted only when ``media`` is
                present, in which case a bracketed label such as ``"[photo]"``
                is stored instead.
            date: ISO-8601 timestamp, ``datetime``, or epoch seconds.
            user_id: Sender identifier; defaults to ``0`` when unknown.
            sender_name: Sender display name; empty when unknown.
            media: Optional media metadata mapping with ``media_type``,
                ``file_name``, ``file_id``, ``mime_type`` and ``file_size``.
            require_authorization: When ``True`` (the default) the chat must
                have granted consent. ``False`` is intended only for the
                owner's private chat, where consent is implicit.

        Returns:
            The persisted :class:`~src.models.Message` on success, or ``None``
            when the chat is unauthorized, the payload is invalid, or the
            message already exists.
        """

        chat = _coerce_int(chat_id)
        mid = _coerce_int(message_id)
        if chat is None or mid is None:
            return None

        # Privacy by default: unknown/revoked groups are never stored.
        if require_authorization and not self.db.is_group_authorized(chat):
            return None

        normalized_media = normalize_media(media)
        body = text if isinstance(text, str) else ""
        if not body.strip():
            if normalized_media is None:
                return None
            # Media-only messages still need searchable text.
            body = media_label(normalized_media)

        normalized_date = _normalize_date(date)
        if normalized_date is None:
            return None

        user = _coerce_int(user_id)
        message_kwargs: dict[str, Any] = {}
        if normalized_media is not None:
            message_kwargs = dict(normalized_media)
        message = Message(
            chat_id=chat,
            message_id=mid,
            text=body,
            date=normalized_date,
            user_id=user if user is not None else 0,
            sender_name=sender_name if isinstance(sender_name, str) else "",
            **message_kwargs,
        )

        if not self.db.add_message(message):
            # ``INSERT OR IGNORE`` reports no inserted row for duplicates.
            return None

        self._invalidate_cache(chat)
        return message

    def ingest_telegram_message(
        self, payload: dict[str, Any], require_authorization: bool = True
    ) -> Message | None:
        """Parse a Telegram update or raw message dict and ingest it.

        Both ``{"message": {...}}`` updates and bare message dictionaries are
        accepted. Fields are normalized (chat ids to ``int``, dates to UTC
        ISO-8601, ``caption`` as a text fallback, media metadata from photos,
        documents, video, audio, voice notes and stickers) and delegated to
        :meth:`ingest`, which applies authorization and dedupe rules.

        Args:
            payload: Telegram update/message mapping. Anything malformed is
                rejected without raising.
            require_authorization: Forwarded to :meth:`ingest`. ``False`` is
                for the owner's private chat only.

        Returns:
            The persisted message, or ``None`` for malformed/unauthorized/
            duplicate input.
        """

        try:
            if not isinstance(payload, dict):
                return None

            message = payload.get("message", payload)
            if not isinstance(message, dict):
                return None

            raw_id = message.get("message_id")
            if raw_id is None:
                raw_id = message.get("id")

            text = message.get("text")
            if text is None:
                text = message.get("caption")

            sender = message.get("from")
            user_id = 0
            sender_name = ""
            if isinstance(sender, dict):
                coerced_user = _coerce_int(sender.get("id"))
                user_id = coerced_user if coerced_user is not None else 0
                name = sender.get("first_name") or sender.get("username") or ""
                sender_name = name if isinstance(name, str) else ""

            return self.ingest(
                _extract_chat_id(message.get("chat")),
                _coerce_int(raw_id),
                text,
                message.get("date"),
                user_id=user_id,
                sender_name=sender_name,
                media=extract_media(message) or normalize_media(message.get("media")),
                require_authorization=require_authorization,
            )
        except Exception:
            # Defensive: Telegram has many update variants; ingestion must not
            # crash the dispatcher on any unexpected shape.
            return None

    def apply_edit(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Sync a Telegram edit onto an already-stored message.

        Telegram sends an ``edited_message`` update whenever a member changes a
        message body. Without this path the archive would keep answering with
        text the author has since retracted, so the stored row is rewritten and
        the previous body is preserved in ``message_edits`` for auditability.

        Only messages that were actually stored are touched: an edit for a
        message the bot never saw (sent before consent, or already purged) is
        reported as ``changed=False`` instead of being inserted, because
        :meth:`ingest` is the only path that may create rows.

        Args:
            payload: Telegram update or raw message mapping. Both
                ``{"edited_message": {...}}`` and a bare edited-message dict are
                accepted, and the same normalization as
                :meth:`ingest_telegram_message` applies.

        Returns:
            ``{"ok": bool, "changed": bool, "reason": str}``. ``ok`` is
            ``False`` only when the chat is unauthorized or the payload is
            malformed; an edit that matches no stored row is ``ok=True`` with
            ``changed=False`` so a caller can stay silent about it.
        """

        try:
            message = _edited_message_of(payload)
            if message is None:
                return {"ok": False, "changed": False, "reason": "invalid"}

            chat_id = _extract_chat_id(message.get("chat"))
            message_id = _coerce_int(message.get("message_id"))
            if message_id is None:
                message_id = _coerce_int(message.get("id"))
            if chat_id is None or message_id is None:
                return {"ok": False, "changed": False, "reason": "invalid"}

            # Privacy by default: an edit in a chat that never consented is
            # refused before anything is read or written.
            if not self.db.is_group_authorized(chat_id):
                return {"ok": False, "changed": False, "reason": "unauthorized"}

            stored = self.db.get_message(chat_id, message_id)
            if stored is None:
                return {"ok": True, "changed": False, "reason": "not_stored"}

            new_text = _message_body(message)
            if new_text == stored.text:
                # Telegram re-delivers edits; an identical body is not a change.
                return {"ok": True, "changed": False, "reason": "unchanged"}

            if not self.db.update_message_text(chat_id, message_id, new_text):
                return {"ok": True, "changed": False, "reason": "not_stored"}

            edited_at = _normalize_date(message.get("edit_date")) or _utc_now()
            self.db.record_message_edit(
                chat_id, message_id, stored.text, new_text, edited_at
            )
            self._invalidate_cache(chat_id)
            return {"ok": True, "changed": True, "reason": "updated"}
        except Exception:
            # Defensive, exactly like ``ingest_telegram_message``: a malformed
            # edit must never crash the dispatcher.
            return {"ok": False, "changed": False, "reason": "invalid"}

    def delete_message(self, chat_id: int, message_id: int) -> bool:
        """Remove one stored message, returning whether a row was deleted.

        Used when Telegram reports a deletion and by an admin purge. Deleting a
        message that was never stored (or already removed) is a no-op that
        returns ``False``, so repeated deletions stay idempotent.

        Authorization is deliberately *not* re-checked here: a message that was
        legitimately stored must remain removable after consent is revoked,
        which is exactly when purging matters most.

        Args:
            chat_id: Telegram chat identifier; numeric strings are accepted.
            message_id: Per-chat Telegram message identifier.

        Returns:
            ``True`` when a row was removed, ``False`` otherwise.
        """

        chat = _coerce_int(chat_id)
        mid = _coerce_int(message_id)
        if chat is None or mid is None:
            return False
        try:
            cursor = self.db.execute(
                "DELETE FROM messages WHERE chat_id = ? AND message_id = ?",
                (chat, mid),
            )
        except sqlite3.Error:
            return False
        if cursor.rowcount <= 0:
            return False
        self._invalidate_cache(chat)
        return True

    def _invalidate_cache(self, chat_id: int) -> None:
        """Best-effort search-cache invalidation after a successful store.

        ``MessageSearch`` caches results under ``search:{scope}:{query}:{limit}``
        keys, where scope is ``all`` for unscoped queries and the chat id for
        chat-scoped ones. Both prefixes are dropped so a newly ingested message
        can never be hidden behind a stale cached result set.
        """

        invalidate = getattr(self.cache, "invalidate", None)
        if not callable(invalidate):
            return
        for prefix in (f"search:{chat_id}:", "search:all:"):
            try:
                invalidate(prefix)
            except Exception:
                # The cache is an optional optimization; never fail ingestion.
                return
