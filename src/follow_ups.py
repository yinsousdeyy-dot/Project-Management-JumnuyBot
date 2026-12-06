"""Follow-up memory: "remind me to reply to @dara about the lab report".

The bot cannot read a user's private chats with third parties and Telegram
never exposes read receipts, so "seen" is not observable and is never used as
evidence of anything. This module therefore records only what the user
explicitly hands over:

* a forwarded message in the private chat with the bot,
* a plain private-chat sentence such as ``remind me to reply to @dara about the
  lab report by Friday``,
* a reply, in a group the bot is a member of, to a stored message.

A follow-up is inferred as *replied* in exactly three ways: the user presses the
``✅ Replied`` button, the user posts in the same source chat after the source
``message_id`` (observable only where the bot is a member), or a caller invokes
:meth:`FollowUpManager.mark_replied`.

Storage lives in two module-owned tables created in the constructor, exactly
like ``study_documents`` and ``usage_events``, so the feature can be added to an
existing database without a migration step: ``follow_ups`` and ``contacts``.
The source ``message_id`` is stored next to the chat id because Telegram deep
links rot when a message is deleted or a group is made private; the link is
recomputed from the stored ids whenever a card is rendered.

Nudges follow a deterministic three-step schedule (see :data:`MAX_NUDGES`):
24 hours before the deadline, 2 hours before, and at the deadline, with the
first 09:00 local after the deadline kept as a catch-up point for a follow-up
created inside that window. A nudge that would land between 21:00 and 09:00
local slides to the next 09:00, never past the deadline itself, so nobody is
pinged in the middle of the night. After three nudges the follow-up stays quiet
until it is answered, snoozed, dismissed or expires seven days after the
deadline. Everything is offline and clock-injectable.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone, tzinfo
from html import escape
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.config import Database, Settings
from src.deadline_parser import parse_deadline, strip_deadline_phrase
from src.source_references import message_link

__all__ = [
    "ACTIVE_STATES",
    "EXPIRY_DAYS",
    "FollowUpManager",
    "MAX_NUDGES",
    "STATES",
    "reference_from_forward",
    "reference_from_source",
]

logger = logging.getLogger(__name__)

#: Every state a follow-up may be in.
STATES = frozenset({"pending_reply", "replied", "snoozed", "expired", "dismissed"})

#: States that still need an answer and are listed by ``list_active``.
ACTIVE_STATES = ("pending_reply", "snoozed")

#: Hard cap on automatic nudges per follow-up cycle.
MAX_NUDGES = 3

#: Days of silence after the deadline before a follow-up expires.
EXPIRY_DAYS = 7

#: Local hours during which a nudge is acceptable (``09:00``-``21:00``).
QUIET_START_HOUR = 9
QUIET_END_HOUR = 21

#: Default snooze length for the ``⏰ Snooze 1d`` button.
DEFAULT_SNOOZE_HOURS = 24

#: Deadline assumed for a follow-up with no date, counted from creation.
NO_DUE_HOURS = 24

#: Maximum stored subject length.
SUBJECT_LIMIT = 200

#: Maximum subject length rendered on a card.
CARD_SUBJECT_LIMIT = 80

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS follow_ups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
    contact_id INTEGER,
    subject TEXT NOT NULL DEFAULT '',
    due_at TEXT,
    source_chat_id INTEGER,
    source_message_id INTEGER,
    source_chat_username TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending_reply'
        CHECK (state IN ('pending_reply', 'replied', 'snoozed', 'expired', 'dismissed')),
    nudges INTEGER NOT NULL DEFAULT 0,
    last_nudged_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_CONTACTS_SQL = """
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    tg_username TEXT NOT NULL DEFAULT '',
    tg_user_id INTEGER,
    chat_id INTEGER,
    created_at TEXT NOT NULL
)
"""

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_follow_ups_owner_state "
    "ON follow_ups (owner_user_id, state)"
)

#: Select a follow-up joined to its owner-scoped contact.
_SELECT_SQL = """
SELECT f.*,
       c.display_name AS contact_display_name,
       c.tg_username AS contact_username,
       c.tg_user_id AS contact_tg_user_id,
       c.chat_id AS contact_chat_id
FROM follow_ups AS f
LEFT JOIN contacts AS c
       ON c.id = f.contact_id AND c.owner_user_id = f.owner_user_id
"""

#: ``@username`` mention (Telegram usernames are 5-32 chars; be lenient).
_MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_]{2,32})")

#: Private-chat phrases that start a follow-up.
TRIGGER_RE = re.compile(
    r"\b(remind me to reply|get back to|follow up with|i owe .* an answer|"
    r"reply to this later)\b",
    re.IGNORECASE,
)

#: ``I owe <name> an answer`` names the person inline, without an @mention.
_OWE_NAME_RE = re.compile(r"\bi\s+owe\s+(.+?)\s+an\s+answer\b", re.IGNORECASE)

#: Residue left behind by a trigger phrase (``... reply to this later about``).
_RESIDUAL_TRIGGER_RE = re.compile(
    r"\b(?:to\s+)?(?:reply\s+to\s+)?this\s+later\b|\breply\s+to\s+this\b",
    re.IGNORECASE,
)

_LEADING_CONNECTIVE_RE = re.compile(
    r"^(?:to|with|about|on|regarding|re|for|the|my|an|a)\b[\s,:-]*", re.IGNORECASE
)
_TRAILING_CONNECTIVE_RE = re.compile(
    r"[\s,:-]+(?:about|on|regarding|re|to|with|for|an|a)$", re.IGNORECASE
)
_SPACE_RE = re.compile(r"\s+")
_EDGE_PUNCTUATION = " \t\r\n,.;:-\u2013\u2014\"'\u201c\u201d"


def _utc(moment: datetime | None = None) -> datetime:
    """Return ``moment`` as an aware UTC datetime, defaulting to now."""

    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    """Return ``moment`` as a second-precision ISO-8601 UTC string."""

    return _utc(moment).isoformat(timespec="seconds")


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO-8601 value into an aware UTC datetime, or ``None``."""

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return _utc(parsed)


def _int(value: Any) -> int | None:
    """Return ``value`` as an int, rejecting booleans and junk."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip(), 10)
        except ValueError:
            return None
    return None


def _enum_value(value: Any) -> str:
    """Return a Telegram enum (or plain value) as a lowercase string."""

    return str(getattr(value, "value", value) or "").lower()


def _username_of(entity: Any) -> str:
    """Return a bare username (no ``@``) for a user/chat, or ``""``."""

    raw = getattr(entity, "username", "") or ""
    return str(raw).strip().lstrip("@")


def _display_name_of(user: Any) -> str:
    """Return a user's display name, or ``""`` when it cannot be built."""

    if user is None:
        return ""
    parts = [
        str(getattr(user, "first_name", "") or "").strip(),
        str(getattr(user, "last_name", "") or "").strip(),
    ]
    joined = " ".join(part for part in parts if part)
    return joined or _username_of(user)


def _clean_subject(text: str) -> str:
    """Collapse whitespace and strip connectives/punctuation from a subject."""

    cleaned = _SPACE_RE.sub(" ", str(text or "")).strip()
    for _ in range(3):
        stripped = _TRAILING_CONNECTIVE_RE.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped.strip()
    # Drop a leading connective only while it is followed by real content.
    while True:
        candidate = _LEADING_CONNECTIVE_RE.sub("", cleaned, count=1).strip()
        if candidate == cleaned:
            break
        cleaned = candidate
    return cleaned.strip(_EDGE_PUNCTUATION)[:SUBJECT_LIMIT].strip()


def _clean_name(text: str) -> str:
    """Collapse whitespace in a person's name without editing its words.

    A name captured from ``I owe <name> an answer`` is free text: ``my
    supervisor`` must not lose its leading ``my`` the way a subject phrase
    loses its connectors.
    """

    return _SPACE_RE.sub(" ", str(text or "")).strip(_EDGE_PUNCTUATION)[
        :SUBJECT_LIMIT
    ].strip()


def _daytime_point(moment: datetime, due: datetime, zone: tzinfo) -> datetime:
    """Slide a pre-deadline nudge out of the night, never past the deadline.

    A nudge between 21:00 and 09:00 local moves to the next 09:00. When that
    would land at or after the deadline the deadline itself is used instead, so
    the nudge is not silently swallowed and the order of the schedule holds.
    """

    local = moment.astimezone(zone)
    if QUIET_START_HOUR <= local.hour < QUIET_END_HOUR:
        return _utc(moment)
    if local.hour >= QUIET_END_HOUR:
        target = (local + timedelta(days=1)).replace(
            hour=QUIET_START_HOUR, minute=0, second=0, microsecond=0
        )
    else:
        target = local.replace(
            hour=QUIET_START_HOUR, minute=0, second=0, microsecond=0
        )
    candidate = _utc(target)
    return candidate if candidate < due else due


def _next_morning(moment: datetime, zone: tzinfo) -> datetime:
    """Return the first 09:00 local strictly after ``moment``."""

    local = moment.astimezone(zone)
    target = local.replace(hour=QUIET_START_HOUR, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return _utc(target)


def _base_reference() -> dict[str, Any]:
    """Return an empty reference mapping (see :func:`reference_from_forward`)."""

    return {
        "chat_id": None,
        "message_id": None,
        "chat_type": "",
        "chat_username": "",
        "chat_title": "",
        "sender_id": None,
        "sender_name": "",
        "sender_username": "",
        "text": "",
    }


def _message_text(message: Any) -> str:
    """Return a message's text or caption, never ``None``."""

    if message is None:
        return ""
    text = getattr(message, "text", None)
    if text is None:
        text = getattr(message, "caption", None)
    return str(text or "")


def is_forwarded(message: Any) -> bool:
    """Return whether ``message`` carries any Telegram forward marker."""

    if message is None:
        return False
    return any(
        getattr(message, attribute, None) is not None
        for attribute in (
            "forward_origin",
            "forward_from",
            "forward_from_chat",
        )
    )


def reference_from_source(message: Any, chat_username: str = "") -> dict[str, Any]:
    """Describe the author and location of ``message`` as a plain mapping.

    ``reference_from_source`` is used for the message a user replies to: the
    chat, the per-chat ``message_id``, the chat's public username (when known)
    and the sender are all visible to the bot, so a card can link back to it.
    """

    reference = _base_reference()
    if message is None:
        return reference
    reference["text"] = _message_text(message)
    chat = getattr(message, "chat", None)
    if chat is not None:
        reference["chat_id"] = _int(getattr(chat, "id", None))
        reference["chat_type"] = _enum_value(getattr(chat, "type", ""))
        reference["chat_title"] = str(getattr(chat, "title", "") or "")
        reference["chat_username"] = _username_of(chat) or (chat_username or "")
    reference["message_id"] = _int(getattr(message, "message_id", None))
    sender = getattr(message, "from_user", None)
    if sender is not None:
        reference["sender_id"] = _int(getattr(sender, "id", None))
        reference["sender_name"] = _display_name_of(sender)
        reference["sender_username"] = _username_of(sender)
    return reference


def reference_from_forward(message: Any, chat_username: str = "") -> dict[str, Any]:
    """Describe a forwarded message's origin as a plain mapping.

    ``forward_origin`` is the modern field; the legacy ``forward_from*``
    attributes are still read when present so old updates keep working. A
    forward from a user carries no chat or message id (Telegram hides them), so
    such a reference can only resolve to a profile link.
    """

    reference = _base_reference()
    if message is None:
        return reference
    reference["text"] = _message_text(message)

    origin = getattr(message, "forward_origin", None)
    if origin is None:
        legacy_user = getattr(message, "forward_from", None)
        legacy_chat = getattr(message, "forward_from_chat", None)
        legacy_name = str(getattr(message, "forward_sender_name", "") or "")
        if legacy_user is None and legacy_chat is None and not legacy_name:
            return reference
        if legacy_user is not None:
            reference["sender_id"] = _int(getattr(legacy_user, "id", None))
            reference["sender_name"] = _display_name_of(legacy_user)
            reference["sender_username"] = _username_of(legacy_user)
        if legacy_chat is not None:
            reference["chat_id"] = _int(getattr(legacy_chat, "id", None))
            reference["chat_type"] = _enum_value(getattr(legacy_chat, "type", ""))
            reference["chat_title"] = str(getattr(legacy_chat, "title", "") or "")
            reference["chat_username"] = _username_of(legacy_chat) or (chat_username or "")
            if not reference["sender_name"]:
                reference["sender_name"] = reference["chat_title"]
        reference["message_id"] = _int(
            getattr(message, "forward_from_message_id", None)
        )
        if legacy_name and not reference["sender_name"]:
            reference["sender_name"] = legacy_name
        return reference

    sender = getattr(origin, "sender_user", None)
    if sender is not None:
        reference["sender_id"] = _int(getattr(sender, "id", None))
        reference["sender_name"] = _display_name_of(sender)
        reference["sender_username"] = _username_of(sender)

    sender_chat = getattr(origin, "sender_chat", None)
    chat = getattr(origin, "chat", None) or sender_chat
    if chat is not None:
        reference["chat_id"] = _int(getattr(chat, "id", None))
        reference["chat_type"] = _enum_value(getattr(chat, "type", ""))
        reference["chat_title"] = str(getattr(chat, "title", "") or "")
        reference["chat_username"] = _username_of(chat) or (chat_username or "")
        if not reference["sender_name"]:
            reference["sender_name"] = reference["chat_title"]
    reference["message_id"] = _int(getattr(origin, "message_id", None))
    hidden = str(getattr(origin, "sender_user_name", "") or "")
    if hidden and not reference["sender_name"]:
        reference["sender_name"] = hidden
    return reference


class FollowUpManager:
    """Store, nudge and resolve "reply to this person" follow-ups.

    Args:
        db: Shared SQLite storage. Both module-owned tables and the
            ``(owner_user_id, state)`` index are created here, idempotently.
        settings: Runtime settings; ``default_timezone`` decides which local
            hours count as night and which calendar day a deadline lands on.

    Every read and write is scoped by ``owner_user_id``: two users may both
    follow up with ``@dara`` and neither can see or resolve the other's row.
    """

    def __init__(self, db: Database, settings: Settings | None = None) -> None:
        self.db = db
        self.settings = settings
        self._ensure_tables()

    # -- schema ------------------------------------------------------------

    def _ensure_tables(self) -> None:
        """Create the owned tables and index when they do not exist."""

        self.db.execute(_TABLE_SQL)
        self.db.execute(_CONTACTS_SQL)
        self.db.execute(_INDEX_SQL)

    def _zone(self) -> tzinfo:
        """Return the configured default timezone, falling back to UTC."""

        name = str(getattr(self.settings, "default_timezone", "") or "").strip()
        if not name or name.upper() == "UTC":
            return timezone.utc
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return timezone.utc

    # -- parsing -----------------------------------------------------------

    def parse_request(
        self,
        text: str,
        reference: Any = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Turn a reminder sentence into the pieces a follow-up needs.

        Args:
            text: What the user typed, e.g. ``remind me to reply to @dara about
                the lab report by Friday``.
            reference: Optional mapping (or object with the same attributes)
                describing the forwarded or replied-to message: ``chat_id``,
                ``message_id``, ``chat_type``, ``chat_username``,
                ``sender_id``, ``sender_name``, ``sender_username``, ``text``.
            now: Reference instant for the deadline parser, mainly for tests.

        Returns:
            A mapping with ``contact``, ``subject``, ``due_at`` (UTC ISO or
            ``None``), ``due_label``, ``link``, ``source_chat_id`` and
            ``source_message_id``; or ``None`` when the text names neither a
            person nor a subject.
        """

        fields = _base_reference()
        fields.update(_reference_mapping(reference))
        raw = str(text or "").strip()
        if not raw:
            raw = str(fields.get("text") or "").strip()
        if not raw:
            return None

        moment = _utc(now)
        contact = self._contact_from(raw, fields)
        deadline = self._deadline(raw, moment)
        subject = self._subject(raw, fields)
        if contact is None and not subject:
            return None

        return {
            "contact": contact,
            "subject": subject,
            "due_at": _iso(deadline.due_at) if deadline is not None else None,
            "due_label": deadline.label if deadline is not None else "",
            "link": self._link_from_reference(fields, contact),
            "source_chat_id": _int(fields.get("chat_id")),
            "source_message_id": _int(fields.get("message_id")),
            "source_chat_username": str(fields.get("chat_username") or "").strip(),
        }

    def _deadline(self, text: str, now: datetime) -> Any:
        """Parse a deadline with the shared parser, never raising."""

        try:
            return parse_deadline(
                text, now, str(getattr(self.settings, "default_timezone", "") or "UTC")
            )
        except Exception:  # noqa: BLE001 - the parser is best effort
            return None

    def _contact_from(
        self, text: str, reference: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Return the person to reply to, preferring an explicit ``@mention``.

        Order of evidence: an ``@username`` typed in the sentence, then the
        sender of the forwarded/replied-to message, then a plain name captured
        from ``I owe <name> an answer``. A bare name is stored without a handle,
        which the card renders as text and the keyboard simply has no link.
        """

        sender_username = str(reference.get("sender_username") or "").strip()
        sender_id = _int(reference.get("sender_id"))
        sender_name = str(reference.get("sender_name") or "").strip()

        match = _MENTION_RE.search(text)
        if match is not None:
            username = match.group(1)
            same_person = sender_username.lower() == username.lower()
            return {
                "display_name": sender_name if same_person else "",
                "tg_username": username,
                "tg_user_id": sender_id if same_person else None,
                "chat_id": sender_id if same_person else None,
            }
        if sender_username or sender_name or sender_id:
            return {
                "display_name": sender_name,
                "tg_username": sender_username,
                "tg_user_id": sender_id,
                "chat_id": sender_id,
            }
        owed = _OWE_NAME_RE.search(text)
        if owed is not None:
            name = _clean_name(owed.group(1))
            if name:
                return {
                    "display_name": name,
                    "tg_username": "",
                    "tg_user_id": None,
                    "chat_id": None,
                }
        return None

    def _subject(self, text: str, reference: dict[str, Any]) -> str:
        """Return the topic with trigger, contact and date phrases removed."""

        cleaned = text
        try:
            cleaned = strip_deadline_phrase(cleaned)
        except Exception:  # noqa: BLE001 - stripping is best effort
            pass
        cleaned = TRIGGER_RE.sub(" ", cleaned, count=1)
        cleaned = _RESIDUAL_TRIGGER_RE.sub(" ", cleaned)
        cleaned = _MENTION_RE.sub(" ", cleaned)
        owed = _OWE_NAME_RE.search(cleaned)
        if owed is not None:
            # ``owe <name> an answer`` is a trigger, not the subject.
            cleaned = cleaned[: owed.start()] + " " + cleaned[owed.end() :]
        subject = _clean_subject(cleaned)
        if subject:
            return subject

        fallback = _clean_subject(str(reference.get("text") or ""))
        if fallback and fallback != _clean_subject(text):
            return fallback[:SUBJECT_LIMIT]
        return ""

    def _link_from_reference(
        self, reference: dict[str, Any], contact: dict[str, Any] | None
    ) -> str:
        """Build the group message link or the person's profile link."""

        chat_id = _int(reference.get("chat_id"))
        message_id = _int(reference.get("message_id"))
        chat_type = str(reference.get("chat_type") or "").lower()
        group_like = chat_type in {"group", "supergroup", "channel"} or (
            chat_id is not None and chat_id < 0
        )
        if group_like and chat_id is not None and message_id:
            link = message_link(
                chat_id, message_id, str(reference.get("chat_username") or "")
            )
            if link:
                return link
        username = ""
        if contact is not None:
            username = str(contact.get("tg_username") or "")
        if username:
            return f"https://t.me/{username}"
        if chat_id is not None and message_id:
            return message_link(chat_id, message_id)
        return ""

    # -- creation ----------------------------------------------------------

    def create_from_text(
        self,
        owner_user_id: int,
        text: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Store a follow-up from a plain private-chat sentence."""

        parsed = self.parse_request(text, None, now)
        if parsed is None:
            return {}
        return self._store(owner_user_id, parsed, now)

    def create_from_forward(
        self,
        owner_user_id: int,
        forwarded_message: Any,
        text: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Store a follow-up from a message the user forwarded to the bot."""

        reference = reference_from_forward(forwarded_message)
        parsed = self.parse_request(text, reference, now)
        if parsed is None:
            return {}
        return self._store(owner_user_id, parsed, now)

    def create_from_reply(
        self,
        owner_user_id: int,
        message: Any,
        reply_to_message: Any,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Store a follow-up from a group reply to a stored message.

        Only callable where the bot is a member: Telegram hides every other
        conversation from bots, so a reply is the only observable capture path
        outside the private chat.
        """

        chat_id = _int(getattr(getattr(reply_to_message, "chat", None), "id", None))
        username = ""
        if chat_id is not None:
            try:
                username = self.db.get_group_username(chat_id)
            except Exception:  # noqa: BLE001 - a link is best effort
                username = ""
        reference = reference_from_source(reply_to_message, username)
        parsed = self.parse_request(_message_text(message), reference, now)
        if parsed is None:
            return {}
        return self._store(owner_user_id, parsed, now)

    def _store(
        self,
        owner_user_id: int,
        parsed: dict[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist one parsed request and return the enriched stored row.

        ``created_at`` uses the same reference instant the deadline was parsed
        against, so the schedule and the deadline never disagree on the clock.
        """

        owner = int(owner_user_id)
        contact_id = self._ensure_contact(owner, parsed.get("contact"))
        stamp = _iso(_utc(now))
        cursor = self.db.execute(
            """
            INSERT INTO follow_ups
                (owner_user_id, contact_id, subject, due_at, source_chat_id,
                 source_message_id, source_chat_username, state, nudges, last_nudged_at,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_reply', 0, NULL, ?, ?)
            """,
            (
                owner,
                contact_id,
                str(parsed.get("subject") or "")[:SUBJECT_LIMIT],
                parsed.get("due_at"),
                _int(parsed.get("source_chat_id")),
                _int(parsed.get("source_message_id")),
                str(parsed.get("source_chat_username") or ""),
                stamp,
                stamp,
            ),
        )
        row = self.get_follow_up(owner, int(cursor.lastrowid or 0))
        return row or {}

    def _ensure_contact(
        self, owner_user_id: int, contact: dict[str, Any] | None
    ) -> int | None:
        """Return the owner's contact id, creating or refreshing the row."""

        if not contact:
            return None
        username = str(contact.get("tg_username") or "").strip().lstrip("@")
        user_id = _int(contact.get("tg_user_id"))
        display = str(contact.get("display_name") or "").strip()
        chat_id = _int(contact.get("chat_id"))
        if not username and user_id is None and not display:
            return None

        rows: list[dict[str, Any]] = []
        if user_id is not None:
            rows = self.db.query(
                "SELECT * FROM contacts WHERE owner_user_id = ? AND tg_user_id = ?",
                (owner_user_id, user_id),
            )
        if not rows and username:
            rows = self.db.query(
                "SELECT * FROM contacts WHERE owner_user_id = ? "
                "AND lower(tg_username) = lower(?)",
                (owner_user_id, username),
            )
        if rows:
            contact_id = int(rows[0]["id"])
            updates: dict[str, Any] = {}
            if username and username != rows[0].get("tg_username"):
                updates["tg_username"] = username
            if display and display != rows[0].get("display_name"):
                updates["display_name"] = display
            if user_id is not None and user_id != rows[0].get("tg_user_id"):
                updates["tg_user_id"] = user_id
            if chat_id is not None and chat_id != rows[0].get("chat_id"):
                updates["chat_id"] = chat_id
            if updates:
                assignments = ", ".join(f"{key} = ?" for key in updates)
                self.db.execute(
                    f"UPDATE contacts SET {assignments} WHERE id = ? AND owner_user_id = ?",
                    tuple(updates.values()) + (contact_id, owner_user_id),
                )
            return contact_id

        cursor = self.db.execute(
            """
            INSERT INTO contacts
                (owner_user_id, display_name, tg_username, tg_user_id, chat_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (owner_user_id, display, username, user_id, chat_id, _iso(_utc())),
        )
        return int(cursor.lastrowid or 0)

    # -- reads -------------------------------------------------------------

    def get_follow_up(
        self, owner_user_id: int, follow_up_id: int
    ) -> dict[str, Any] | None:
        """Return one owner-scoped follow-up row, or ``None``."""

        rows = self.db.query(
            _SELECT_SQL + " WHERE f.owner_user_id = ? AND f.id = ?",
            (int(owner_user_id), int(follow_up_id)),
        )
        return rows[0] if rows else None

    def list_active(self, owner_user_id: int) -> list[dict[str, Any]]:
        """List the owner's unanswered follow-ups (never another user's)."""

        return self.db.query(
            _SELECT_SQL
            + " WHERE f.owner_user_id = ? AND f.state IN (?, ?)"
            " ORDER BY (f.due_at IS NULL), f.due_at ASC, f.id ASC",
            (int(owner_user_id), *ACTIVE_STATES),
        )

    # -- transitions -------------------------------------------------------

    def mark_replied(
        self, owner_user_id: int, follow_up_id: int, now: datetime | None = None
    ) -> bool:
        """Close a follow-up as answered, only for its owner."""

        return self._set_state(owner_user_id, follow_up_id, "replied", now)

    def dismiss(
        self, owner_user_id: int, follow_up_id: int, now: datetime | None = None
    ) -> bool:
        """Dismiss a follow-up without answering it, only for its owner."""

        return self._set_state(owner_user_id, follow_up_id, "dismissed", now)

    def snooze(
        self,
        owner_user_id: int,
        follow_up_id: int,
        hours: int = DEFAULT_SNOOZE_HOURS,
        now: datetime | None = None,
    ) -> bool:
        """Postpone a follow-up by ``hours`` and re-arm its nudge schedule.

        The deadline moves forward, the state becomes ``snoozed`` and the nudge
        counter restarts: a user who explicitly asks to be reminded later gets
        a fresh three-step cycle (the cap still applies to that cycle).
        """

        reference = _utc(now)
        row = self.get_follow_up(owner_user_id, follow_up_id)
        if row is None or str(row.get("state")) not in ACTIVE_STATES:
            return False
        step = max(int(hours), 1)
        current_due = _parse_iso(row.get("due_at"))
        base = current_due if current_due is not None and current_due > reference else reference
        cursor = self.db.execute(
            """
            UPDATE follow_ups
               SET state = 'snoozed', due_at = ?, nudges = 0,
                   last_nudged_at = NULL, updated_at = ?
             WHERE id = ? AND owner_user_id = ?
            """,
            (_iso(base + timedelta(hours=step)), _iso(reference),
             int(follow_up_id), int(owner_user_id)),
        )
        return cursor.rowcount > 0

    def _set_state(
        self,
        owner_user_id: int,
        follow_up_id: int,
        state: str,
        now: datetime | None = None,
    ) -> bool:
        """Move one owner-scoped follow-up into ``state``."""

        cursor = self.db.execute(
            """
            UPDATE follow_ups SET state = ?, updated_at = ?
             WHERE id = ? AND owner_user_id = ? AND state IN (?, ?)
            """,
            (
                state,
                _iso(_utc(now)),
                int(follow_up_id),
                int(owner_user_id),
                *ACTIVE_STATES,
            ),
        )
        return cursor.rowcount > 0

    def detect_replies(
        self,
        chat_id: int,
        user_id: int,
        message_id: int,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Close follow-ups answered by a later message in the source chat.

        A user posting in the same group after the source ``message_id`` is the
        only observable "replied" signal. Nothing here is inferred from views
        or read receipts, which bots cannot see.
        """

        chat = _int(chat_id)
        owner = _int(user_id)
        message = _int(message_id)
        if chat is None or owner is None or message is None:
            return []

        rows = self.db.query(
            _SELECT_SQL
            + " WHERE f.owner_user_id = ? AND f.state IN (?, ?)"
            " AND f.source_chat_id = ? AND f.source_message_id IS NOT NULL"
            " AND f.source_message_id < ?"
            " ORDER BY f.id ASC",
            (owner, *ACTIVE_STATES, chat, message),
        )
        detected: list[dict[str, Any]] = []
        for row in rows:
            if not self.mark_replied(owner, int(row["id"]), now):
                continue
            updated = self.get_follow_up(owner, int(row["id"]))
            if updated is not None:
                detected.append(updated)
        return detected

    def detect_replies_in_chat(
        self, chat_id: int, user_id: int, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Close follow-ups answered by the latest stored message in a chat.

        The Telegram update for the user's newest message carries its own id,
        so :meth:`detect_replies` is enough for the live path. This helper is
        the reconciliation variant: it reads the highest stored ``message_id``
        for the chat from the archive and applies the same rule, which also
        covers a message that arrived while the bot was offline.
        """

        chat = _int(chat_id)
        owner = _int(user_id)
        if chat is None or owner is None:
            return []
        rows = self.db.query(
            "SELECT MAX(message_id) AS latest FROM messages "
            "WHERE chat_id = ? AND user_id = ?",
            (chat, owner),
        )
        latest = _int(rows[0].get("latest")) if rows else None
        if latest is None:
            return []
        return self.detect_replies(chat, owner, latest, now)

    # -- nudges ------------------------------------------------------------

    def nudge_points(
        self, due_at: datetime, created_at: datetime | None = None
    ) -> list[datetime]:
        """Return the wake-up instants for ``due_at``, in order.

        The schedule is ``due - 24h``, ``due - 2h`` and ``due``, plus the first
        09:00 local after the deadline as a catch-up point. Night-time instants
        slide forward but never past the deadline (see :func:`_daytime_point`),
        and instants before the follow-up was created are dropped so an old
        deadline cannot trigger a burst of nudges. When the deadline itself is
        already before that floor (the user named a date that has passed), the
        single overdue instant is returned rather than nothing: the follow-up
        still deserves one reminder.
        """

        zone = self._zone()
        candidates = [
            _daytime_point(due_at - timedelta(hours=24), due_at, zone),
            _daytime_point(due_at - timedelta(hours=2), due_at, zone),
            due_at,
            _next_morning(due_at, zone),
        ]
        floor = created_at
        points: list[datetime] = []
        for moment in candidates:
            if floor is not None and moment < floor:
                continue
            if moment not in points:
                points.append(moment)
        return points or [due_at]

    def tick(
        self, now: datetime | None = None, mark: bool = True
    ) -> list[dict[str, Any]]:
        """Advance every follow-up and return the nudges that are due.

        Args:
            now: Optional reference instant, mainly for tests.
            mark: When ``True`` (the default) every returned nudge is recorded
                immediately, so a repeated tick never repeats it. When
                ``False`` nothing is recorded and the caller must later report
                accepted sends through :meth:`mark_nudged`; that keeps a failed
                Telegram send retryable instead of burning the nudge.

        Returns:
            One mapping per nudge to deliver: ``{"chat_id": owner_user_id,
            "text": card text, "follow_up_id": id}``.
        """

        reference = _utc(now)
        try:
            rows = self.db.query(
                "SELECT * FROM follow_ups WHERE state IN (?, ?) ORDER BY id ASC",
                ACTIVE_STATES,
            )
        except Exception:  # noqa: BLE001 - a broken read means nothing is due
            logger.exception("Could not read follow-ups for the tick")
            return []

        payloads: list[dict[str, Any]] = []
        for raw in rows:
            try:
                payload = self._tick_row(dict(raw), reference, mark)
            except Exception:  # noqa: BLE001 - one bad row must not stop the tick
                logger.exception("Follow-up %s could not be ticked", raw.get("id"))
                continue
            if payload is not None:
                payloads.append(payload)
        return payloads

    def mark_nudged(
        self, follow_up_id: int, owner: int, now: datetime | None = None
    ) -> bool:
        """Record one delivered nudge and return whether a row was advanced.

        Used together with ``tick(mark=False)`` so only a nudge Telegram
        really accepted is consumed. The counter is owner-scoped, never passes
        :data:`MAX_NUDGES`, and never revives a follow-up that is no longer
        active.

        Args:
            follow_up_id: Identifier of the follow-up that was nudged.
            owner: Owner the row must belong to.
            now: Optional delivery instant, mainly for tests.

        Returns:
            ``True`` when the counter moved, ``False`` for a foreign, closed
            or already-capped row.
        """

        row_id = _int(follow_up_id)
        owner_user_id = _int(owner)
        if row_id is None or owner_user_id is None:
            return False
        stamp = _iso(_utc(now))
        cursor = self.db.execute(
            "UPDATE follow_ups SET nudges = nudges + 1, last_nudged_at = ?, "
            "updated_at = ? WHERE id = ? AND owner_user_id = ? "
            "AND state IN (?, ?) AND nudges < ?",
            (stamp, stamp, row_id, owner_user_id, *ACTIVE_STATES, MAX_NUDGES),
        )
        return cursor.rowcount > 0

    def _tick_row(
        self, row: dict[str, Any], now: datetime, mark: bool = True
    ) -> dict[str, Any] | None:
        """Expire, resume or nudge one follow-up, returning a payload if due."""

        owner = _int(row.get("owner_user_id"))
        follow_up_id = _int(row.get("id"))
        if owner is None or follow_up_id is None:
            return None

        created = _parse_iso(row.get("created_at")) or now
        due = _parse_iso(row.get("due_at"))
        anchor = due if due is not None else created + timedelta(hours=NO_DUE_HOURS)

        if now >= anchor + timedelta(days=EXPIRY_DAYS):
            self.db.execute(
                "UPDATE follow_ups SET state = 'expired', updated_at = ? "
                "WHERE id = ? AND owner_user_id = ? AND state IN (?, ?)",
                (_iso(now), follow_up_id, owner, *ACTIVE_STATES),
            )
            return None

        state = str(row.get("state") or "")
        if state == "snoozed":
            if due is not None and due > now:
                return None
            self.db.execute(
                "UPDATE follow_ups SET state = 'pending_reply', updated_at = ? "
                "WHERE id = ? AND owner_user_id = ?",
                (_iso(now), follow_up_id, owner),
            )

        sent = max(int(row.get("nudges") or 0), 0)
        if sent >= MAX_NUDGES:
            return None

        points = self.nudge_points(anchor, created)
        if sent >= len(points):
            return None
        scheduled_for = points[sent]
        if now < scheduled_for:
            return None

        if mark:
            self.db.execute(
                "UPDATE follow_ups SET nudges = ?, last_nudged_at = ?, updated_at = ? "
                "WHERE id = ? AND owner_user_id = ?",
                (sent + 1, _iso(now), _iso(now), follow_up_id, owner),
            )
        enriched = self.get_follow_up(owner, follow_up_id) or row
        text, _ = self.card(enriched)
        return {"chat_id": owner, "text": text, "follow_up_id": follow_up_id}

    # -- rendering ---------------------------------------------------------

    def card(self, row: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
        """Render the follow-up card: headline text plus three buttons."""

        enriched = dict(row)
        if "contact_username" not in enriched and enriched.get("contact_id"):
            contact = self._contact_row(
                _int(enriched.get("owner_user_id")), _int(enriched.get("contact_id"))
            )
            if contact is not None:
                enriched.update(contact)

        username = str(enriched.get("contact_username") or "").strip()
        display = str(enriched.get("contact_display_name") or "").strip()
        handle = f"@{escape(username)}" if username else escape(display)
        subject = " ".join(str(enriched.get("subject") or "").split())
        if len(subject) > CARD_SUBJECT_LIMIT:
            subject = subject[: CARD_SUBJECT_LIMIT - 3].rstrip() + "..."

        if handle:
            text = f"\u23f3 Reply to <b>{handle}</b>"
        else:
            text = "\u23f3 Reply"
        if subject:
            text += f' \u2014 "{escape(subject)}"'
        due = _parse_iso(enriched.get("due_at"))
        if due is not None:
            local = due.astimezone(self._zone())
            text += f" \u2014 by {local:%a} {local.day} {local:%b}"

        follow_up_id = int(enriched.get("id") or 0)
        rows: list[list[InlineKeyboardButton]] = []
        link = self._link_for(enriched)
        if link:
            rows.append([InlineKeyboardButton("\U0001f517 Open chat", url=link)])
        rows.append(
            [
                InlineKeyboardButton(
                    "\u2705 Replied", callback_data=f"fu:done:{follow_up_id}"
                ),
                InlineKeyboardButton(
                    "\u23f0 Snooze 1d", callback_data=f"fu:snooze:{follow_up_id}"
                ),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    def _contact_row(
        self, owner_user_id: int | None, contact_id: int | None
    ) -> dict[str, Any] | None:
        """Return an owner-scoped contact as card-shaped fields."""

        if owner_user_id is None or contact_id is None:
            return None
        rows = self.db.query(
            "SELECT * FROM contacts WHERE id = ? AND owner_user_id = ?",
            (contact_id, owner_user_id),
        )
        if not rows:
            return None
        contact = rows[0]
        return {
            "contact_display_name": contact.get("display_name") or "",
            "contact_username": contact.get("tg_username") or "",
            "contact_tg_user_id": contact.get("tg_user_id"),
            "contact_chat_id": contact.get("chat_id"),
        }

    def _link_for(self, row: dict[str, Any]) -> str:
        """Recompute a deep link from the stored ids and the contact handle."""

        chat_id = _int(row.get("source_chat_id"))
        message_id = _int(row.get("source_message_id"))
        if chat_id is not None and chat_id < 0 and message_id:
            username = str(row.get("source_chat_username") or "").strip()
            try:
                username = username or self.db.get_group_username(chat_id)
            except Exception:  # noqa: BLE001 - a link is best effort
                pass
            link = message_link(chat_id, message_id, username)
            if link:
                return link
        username = str(row.get("contact_username") or "").strip()
        if username:
            return f"https://t.me/{username}"
        if chat_id is not None and message_id:
            return message_link(chat_id, message_id)
        return ""


def _reference_mapping(reference: Any) -> dict[str, Any]:
    """Normalise a reference mapping or object into a plain dict."""

    if reference is None:
        return {}
    if isinstance(reference, dict):
        return dict(reference)
    keys = (
        "chat_id",
        "message_id",
        "chat_type",
        "chat_username",
        "chat_title",
        "sender_id",
        "sender_name",
        "sender_username",
        "text",
    )
    return {key: getattr(reference, key, None) for key in keys}
