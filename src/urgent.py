"""Reply keyboard and the ``/urgent`` person-to-person escalation flow.

The keyboard itself is a :class:`telegram.ReplyKeyboardMarkup` shown in the
bot's private chat. Telegram turns a button press into an ordinary text
message carrying the label, so every label maps onto a slash command that the
private handler chain can run unchanged. A bot can only customise the keyboard
of chats it speaks in: it cannot add buttons to another user's chat, which is
why the recipient always receives a normal message (or a call), never a
keyboard.

``/urgent @classmate <text>`` resolves the recipient, reports their
availability and offers three actions: call now, schedule a delivery or send
the text immediately. Everything safety-critical lives here rather than in the
handler layer:

* a call is only ever dialled to a number that is **verified** for the
  recipient (``/callme`` + ``/verify``); no number typed by the sender is
  accepted, and ``URGENT_REQUIRE_VERIFIED`` can only remove the call button,
  never relax the check;
* the existing monthly call budget and hourly call limiter still apply because
  calls go through :class:`~src.call_escalation.CallEscalator`;
* each sender may raise at most :data:`URGENT_RATE_PER_HOUR` urgency rows per
  hour;
* the recipient can mute calls with ``/urgent off``; scheduled deliveries keep
  working while muted, immediate calls are refused.

Storage is two lazy tables created on first use (``urgent_deliveries`` and
``urgent_prefs``), exactly like ``study_documents``, so an existing database
needs no migration. The module performs no I/O at import time and only sends
through a bot passed in by the caller.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import KeyboardButton, ReplyKeyboardMarkup

from src import secretary
from src.call_me import mask_phone
from src.personal_assistant import (
    BTN_IMPORTANT,
    BTN_SCHEDULE,
    BTN_SEARCH,
    BTN_SUMMARY,
    BTN_URGENT,
)

__all__ = [
    "BTN_MYTASKS",
    "KEYBOARD_ROWS",
    "LABEL_COMMANDS",
    "URGENT_CALLBACK_PATTERN",
    "URGENT_RATE_PER_HOUR",
    "availability_text",
    "call_refusal",
    "command_for_label",
    "create_delivery",
    "deliver_pending",
    "delivery_message",
    "ensure_tables",
    "get_delivery",
    "is_muted",
    "last_seen",
    "normalize_command_mention",
    "parse_urgent",
    "place_urgent_call",
    "reply_keyboard",
    "resolve_recipient",
    "schedule_delivery",
    "send_delivery",
    "sends_last_hour",
    "set_delivery_state",
    "set_muted",
    "snooze_delivery",
    "verified_phone",
]

logger = logging.getLogger(__name__)

#: Extra keyboard label; the other five come from the assistant module.
BTN_MYTASKS = "📋 My Tasks"

#: The persistent keyboard, row by row.
KEYBOARD_ROWS: tuple[tuple[str, ...], ...] = (
    (BTN_URGENT, BTN_IMPORTANT),
    (BTN_SEARCH, BTN_SUMMARY),
    (BTN_SCHEDULE, BTN_MYTASKS),
)

#: Label -> slash command. A label may carry an inline argument after it.
LABEL_COMMANDS: dict[str, str] = {
    BTN_URGENT: "/urgent",
    BTN_IMPORTANT: "/important",
    BTN_SEARCH: "/search",
    BTN_SUMMARY: "/recap",
    BTN_SCHEDULE: "/schedule",
    BTN_MYTASKS: "/mytasks",
}

#: Callback data emitted by the three /urgent action buttons plus snooze.
URGENT_CALLBACK_PATTERN = r"^urgent:(call|sched|send|snooze):-?\d+$"

#: Maximum urgency rows one sender may create per hour.
URGENT_RATE_PER_HOUR = 3

#: A user counts as online when seen within this many minutes.
URGENT_ONLINE_MINUTES = 15

#: How long ``/urgent`` waits before the text may auto-deliver, so the sender
#: has time to pick call / schedule / send without a surprise delivery.
URGENT_DECISION_MINUTES = 15

#: ``⏰ Schedule`` defers delivery by this long, then waits for activity.
URGENT_SCHEDULE_DELAY_MINUTES = 30

#: ``urgent:snooze`` pushes a delivery back by this long.
URGENT_SNOOZE_MINUTES = 60

#: Telegram usernames: 5-32 characters, letters, digits and underscores.
_USERNAME_RE = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{2,31})")

#: ``/command@botname`` — the form Telegram autocomplete inserts in groups.
_COMMAND_MENTION_RE = re.compile(
    r"^(/[A-Za-z0-9_]+)@([A-Za-z][A-Za-z0-9_]{2,31})(?=\s|$)"
)

#: A capitalised name after ``to``, e.g. ``/urgent to Dara ...``.
_TO_NAME_RE = re.compile(r"^to\s+([A-Z][\w'-]{1,31})(?=\s|$)")

_TABLE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS urgent_deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_id INTEGER NOT NULL,
        recipient_id INTEGER NOT NULL,
        recipient_username TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL,
        deliver_after TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS urgent_prefs (
        user_id INTEGER PRIMARY KEY,
        muted INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_urgent_deliveries_recipient "
    "ON urgent_deliveries (recipient_id, state)",
    "CREATE INDEX IF NOT EXISTS idx_urgent_deliveries_sender "
    "ON urgent_deliveries (sender_id, created_at)",
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc(moment: datetime | None) -> datetime:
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
    """Parse an ISO-8601 value into an aware datetime, or ``None``."""

    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _utc(datetime.fromisoformat(text))
    except (TypeError, ValueError):
        return None


def _collapse(text: Any) -> str:
    """Collapse whitespace in ``text``."""

    return " ".join(str(text or "").split())


def _t(lang: str, en: str, km: str) -> str:
    """Pick the Khmer or English wording for ``lang``."""

    return km if lang == "km" else en


def _lang_for(db: Any, user_id: int | None, text: str = "") -> str:
    """Return the user's secretary language without ever raising."""

    try:
        return secretary.effective_language(db, user_id, text, None)
    except Exception:  # noqa: BLE001 - language is cosmetic, never fatal
        return "en"


def _ago(delta: timedelta) -> str:
    """Render a positive time span as a short human phrase."""

    minutes = max(int(delta.total_seconds() // 60), 0)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} h ago"
    return f"{hours // 24} d ago"


# ---------------------------------------------------------------------------
# Keyboard and label mapping
# ---------------------------------------------------------------------------


def reply_keyboard() -> ReplyKeyboardMarkup:
    """Build the persistent six-button keyboard shown in private chats.

    Returns:
        A three-row :class:`~telegram.ReplyKeyboardMarkup`. Telegram sends the
        pressed label back as a normal text message, which
        :func:`command_for_label` turns into the matching slash command.
    """

    return ReplyKeyboardMarkup(
        [[KeyboardButton(label) for label in row] for row in KEYBOARD_ROWS],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Type a task, message or question...",
    )


def command_for_label(text: Any) -> str | None:
    """Map a keyboard label (optionally with extra words) to its command.

    ``"⚡ Urgent"`` becomes ``"/urgent"`` and ``"⚡ Urgent submit report"``
    becomes ``"/urgent submit report"``, so a tap and a typed command behave
    identically. Exact labels win over the prefix form.

    Args:
        text: Message text that may be a keyboard label.

    Returns:
        The slash command with any inline argument, or ``None`` when ``text``
        is not a keyboard label.
    """

    clean = _collapse(text)
    if not clean:
        return None
    lowered = clean.lower()
    for label, command in LABEL_COMMANDS.items():
        if lowered == label.lower():
            return command
        prefix = label.lower() + " "
        if lowered.startswith(prefix):
            argument = clean[len(label) :].strip()
            return f"{command} {argument}".strip()
    return None


def normalize_command_mention(text: Any, bot_username: str) -> str:
    """Strip ``@bot`` from ``/command@bot`` when it addresses this bot.

    Telegram's group autocomplete inserts ``/ask@jumnuybot …``. The mention is
    irrelevant once the update is already delivered here, so it is removed
    case-insensitively to leave ``/ask …``. A mention of a different bot is
    returned unchanged and therefore never executed as ours.

    Args:
        text: Raw message text.
        bot_username: This bot's username, with or without ``@``.

    Returns:
        The text with this bot's mention removed from the command word.
    """

    clean = _collapse(text)
    username = str(bot_username or "").strip().lstrip("@")
    if not clean or not username:
        return clean
    match = _COMMAND_MENTION_RE.match(clean)
    if match is None:
        return clean
    if match.group(2).lower() != username.lower():
        return clean
    return f"{match.group(1)}{clean[match.end() :]}".strip()


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_urgent(text: Any) -> tuple[str | None, str]:
    """Split ``@recipient body`` (or ``to Name body``) into its two parts.

    The mention may sit anywhere in the sentence, mirroring how people write.
    ``to Dara`` is accepted as a fallback but only for a capitalised name, so
    ``to the server`` is not mistaken for a person.

    Args:
        text: Everything after ``/urgent``.

    Returns:
        ``(recipient, body)`` where ``recipient`` includes the leading ``@``
        when a mention was used, or ``None`` when no recipient is present.
        ``body`` is the remaining message with surrounding whitespace removed.
    """

    clean = _collapse(text)
    if not clean:
        return None, ""
    match = _USERNAME_RE.search(clean)
    if match is not None:
        recipient = "@" + match.group(1)
        body = _collapse(clean[: match.start()] + " " + clean[match.end() :])
        return recipient, body
    named = _TO_NAME_RE.match(clean)
    if named is not None:
        body = _collapse(clean[named.end() :])
        return named.group(1), body
    return None, clean


# ---------------------------------------------------------------------------
# Recipient resolution and presence
# ---------------------------------------------------------------------------


def resolve_recipient(db: Any, recipient: Any) -> dict[str, Any] | None:
    """Resolve an ``@username`` (or bare name) to a known user.

    Users who pressed ``/start`` live in ``users``. As a weaker fallback, a
    sender name seen in an ingested message is accepted, because that is the
    only other place the bot learns a person's name.

    Args:
        db: Shared storage.
        recipient: ``@username`` or a bare display name.

    Returns:
        ``{"user_id", "username", "display_name"}`` for a known person, else
        ``None``. A ``user_id`` is always present on a hit.
    """

    handle = str(recipient or "").strip().lstrip("@")
    if not handle:
        return None
    try:
        rows = db.query(
            "SELECT user_id, username FROM users "
            "WHERE lower(username) = lower(?) LIMIT 1",
            (handle,),
        )
    except Exception:  # noqa: BLE001 - a broken read means "unknown"
        rows = []
    if rows:
        row = rows[0]
        return {
            "user_id": int(row["user_id"]),
            "username": str(row.get("username") or ""),
            "display_name": "",
        }
    try:
        rows = db.query(
            "SELECT user_id, sender_name FROM messages "
            "WHERE user_id > 0 AND lower(sender_name) = lower(?) "
            "ORDER BY date DESC LIMIT 1",
            (handle,),
        )
    except Exception:  # noqa: BLE001 - see above
        rows = []
    if rows:
        row = rows[0]
        return {
            "user_id": int(row["user_id"]),
            "username": "",
            "display_name": str(row.get("sender_name") or handle),
        }
    return None


def recipient_label(db: Any, user_id: int) -> str:
    """Return ``@username`` for ``user_id``, or ``User <id>`` when unknown."""

    try:
        row = db.get_user(int(user_id)) or {}
    except Exception:  # noqa: BLE001 - a label is always better than a crash
        row = {}
    username = str(row.get("username") or "").strip().lstrip("@")
    return f"@{username}" if username else f"User {int(user_id)}"


def last_seen(db: Any, user_id: int) -> datetime | None:
    """Return the last instant ``user_id`` was observably active.

    Telegram does not expose presence, so the best available signal is the
    newest message the bot ingested from this user (group or private), the
    newest metered interaction and the profile's own timestamps.

    Args:
        db: Shared storage.
        user_id: The user to inspect.

    Returns:
        The newest known aware UTC datetime, or ``None`` when never seen.
    """

    candidates: list[datetime] = []
    try:
        rows = db.query(
            "SELECT MAX(date) AS seen FROM messages WHERE user_id = ?",
            (int(user_id),),
        )
        if rows:
            candidates.append(_parse_iso(rows[0].get("seen")))
    except Exception:  # noqa: BLE001 - presence is best effort
        pass
    try:
        rows = db.query(
            "SELECT MAX(occurred_at) AS seen FROM usage_events WHERE user_id = ?",
            (int(user_id),),
        )
        if rows:
            candidates.append(_parse_iso(rows[0].get("seen")))
    except Exception:  # noqa: BLE001 - the table may not exist yet
        pass
    try:
        row = db.get_user(int(user_id)) or {}
        candidates.append(_parse_iso(row.get("last_recap_at")))
        candidates.append(_parse_iso(row.get("created_at")))
    except Exception:  # noqa: BLE001 - see above
        pass
    stamps = [moment for moment in candidates if moment is not None]
    return max(stamps) if stamps else None


def is_online(seen: datetime | None, now: datetime | None = None) -> bool:
    """Return whether ``seen`` is within :data:`URGENT_ONLINE_MINUTES`."""

    if seen is None:
        return False
    return _utc(now) - seen <= timedelta(minutes=URGENT_ONLINE_MINUTES)


def availability_text(
    db: Any,
    recipient_id: int,
    *,
    lang: str = "en",
    now: datetime | None = None,
) -> str:
    """Describe a recipient's availability, call readiness and mute state.

    Args:
        db: Shared storage.
        recipient_id: The person the sender wants to reach.
        lang: ``en`` or ``km`` for the wording.
        now: Reference instant, mainly for tests.

    Returns:
        Two short sentences: presence and whether a call can be placed.
    """

    moment = _utc(now)
    name = recipient_label(db, recipient_id)
    seen = last_seen(db, recipient_id)
    if seen is None:
        line = _t(
            lang,
            f"{name} has not been seen yet.",
            f"មិនទាន់ឃើញ {name} សកម្មទេ។",
        )
    elif is_online(seen, moment):
        line = _t(
            lang,
            f"{name} is online now.",
            f"{name} កំពុងនៅអនឡាញឥឡូវនេះ។",
        )
    else:
        line = _t(
            lang,
            f"{name} is offline (last seen {_ago(moment - seen)}).",
            f"{name} មិននៅអនឡាញ (ឃើញចុងក្រោយ {_ago(moment - seen)})។",
        )

    if verified_phone(db, recipient_id):
        call_line = _t(
            lang,
            "Calls: enabled (verified number).",
            "ការហៅ៖ អាចធ្វើបាន (លេខបានផ្ទៀងផ្ទាត់)។",
        )
    else:
        call_line = _t(
            lang,
            "Calls: not enabled yet — they need /callme and /verify.",
            "ការហៅ៖ មិនទាន់អាចធ្វើបាន — ត្រូវការ /callme និង /verify។",
        )
    if is_muted(db, recipient_id):
        call_line += " " + _t(
            lang,
            "They muted urgent calls.",
            "ពួកគេបានបិទការហៅបន្ទាន់។",
        )
    return f"{line}\n{call_line}"


# ---------------------------------------------------------------------------
# Preferences and delivery storage
# ---------------------------------------------------------------------------


def ensure_tables(db: Any) -> None:
    """Create the two lazy tables when they do not exist yet."""

    for statement in _TABLE_SQL:
        db.execute(statement)


def is_muted(db: Any, user_id: int) -> bool:
    """Return whether ``user_id`` muted urgent calls with ``/urgent off``."""

    ensure_tables(db)
    rows = db.query(
        "SELECT muted FROM urgent_prefs WHERE user_id = ?", (int(user_id),)
    )
    return bool(rows[0]["muted"]) if rows else False


def set_muted(
    db: Any, user_id: int, muted: bool, now: datetime | None = None
) -> bool:
    """Mute (``/urgent off``) or unmute (``/urgent on``) urgent calls."""

    ensure_tables(db)
    db.execute(
        """
        INSERT INTO urgent_prefs (user_id, muted, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            muted = excluded.muted,
            updated_at = excluded.updated_at
        """,
        (int(user_id), int(bool(muted)), _iso(_utc(now))),
    )
    return bool(muted)


def create_delivery(
    db: Any,
    sender_id: int,
    recipient_id: int,
    recipient_username: str,
    text: str,
    *,
    now: datetime | None = None,
    deliver_after: datetime | None = None,
) -> int:
    """Queue one urgent text for ``recipient_id``.

    Args:
        db: Shared storage.
        sender_id: Who raised the urgent message.
        recipient_id: Resolved Telegram user id of the recipient.
        recipient_username: Username used at raise time, for display.
        text: The message body.
        now: Creation instant, mainly for tests.
        deliver_after: When delivery may start. ``None`` (the default) means
            "as soon as the recipient is next active".

    Returns:
        The new delivery row id.
    """

    ensure_tables(db)
    cursor = db.execute(
        """
        INSERT INTO urgent_deliveries
            (sender_id, recipient_id, recipient_username, text, state,
             created_at, deliver_after)
        VALUES (?, ?, ?, ?, 'pending', ?, ?)
        """,
        (
            int(sender_id),
            int(recipient_id),
            str(recipient_username or "").lstrip("@"),
            str(text or ""),
            _iso(_utc(now)),
            _iso(deliver_after) if deliver_after is not None else None,
        ),
    )
    return int(cursor.lastrowid or 0)


def get_delivery(db: Any, delivery_id: int) -> dict[str, Any] | None:
    """Return one delivery row, or ``None`` when it does not exist."""

    ensure_tables(db)
    rows = db.query("SELECT * FROM urgent_deliveries WHERE id = ?", (int(delivery_id),))
    return rows[0] if rows else None


def set_delivery_state(db: Any, delivery_id: int, state: str) -> bool:
    """Move a delivery to ``state`` and report whether a row changed."""

    ensure_tables(db)
    cursor = db.execute(
        "UPDATE urgent_deliveries SET state = ? WHERE id = ?",
        (str(state or "pending"), int(delivery_id)),
    )
    return cursor.rowcount > 0


def sends_last_hour(db: Any, sender_id: int, now: datetime | None = None) -> int:
    """Count urgency rows ``sender_id`` created in the last hour."""

    ensure_tables(db)
    since = _iso(_utc(now) - timedelta(hours=1))
    rows = db.query(
        "SELECT COUNT(*) AS total FROM urgent_deliveries "
        "WHERE sender_id = ? AND created_at >= ?",
        (int(sender_id), since),
    )
    return int(rows[0]["total"]) if rows else 0


def schedule_delivery(
    db: Any, delivery_id: int, now: datetime | None = None
) -> bool:
    """Defer a delivery by :data:`URGENT_SCHEDULE_DELAY_MINUTES`."""

    ensure_tables(db)
    moment = _utc(now)
    cursor = db.execute(
        "UPDATE urgent_deliveries SET state = 'pending', deliver_after = ? WHERE id = ?",
        (
            _iso(moment + timedelta(minutes=URGENT_SCHEDULE_DELAY_MINUTES)),
            int(delivery_id),
        ),
    )
    return cursor.rowcount > 0


def snooze_delivery(db: Any, delivery_id: int, now: datetime | None = None) -> bool:
    """Push a delivery back by :data:`URGENT_SNOOZE_MINUTES` (recipient)."""

    ensure_tables(db)
    moment = _utc(now)
    cursor = db.execute(
        "UPDATE urgent_deliveries SET state = 'pending', deliver_after = ? WHERE id = ?",
        (
            _iso(moment + timedelta(minutes=URGENT_SNOOZE_MINUTES)),
            int(delivery_id),
        ),
    )
    return cursor.rowcount > 0


def due_deliveries(
    db: Any, recipient_id: int, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Return pending deliveries that may be sent to ``recipient_id`` now."""

    ensure_tables(db)
    moment = _iso(_utc(now))
    return db.query(
        "SELECT * FROM urgent_deliveries "
        "WHERE recipient_id = ? AND state = 'pending' "
        "AND (deliver_after IS NULL OR deliver_after <= ?) "
        "ORDER BY id ASC",
        (int(recipient_id), moment),
    )


def delivery_message(db: Any, row: dict[str, Any], lang: str = "en") -> str:
    """Render one delivery as the recipient-facing urgent message."""

    sender = recipient_label(db, int(row.get("sender_id") or 0))
    header = _t(
        lang,
        f"⚡ Urgent message from {sender}:",
        f"⚡ សារបន្ទាន់ពី {sender}៖",
    )
    username = str(row.get("sender_username") or sender).lstrip("@")
    if username and sender.startswith("@"):
        header += f"\n🔗 https://t.me/{username}"
    body = str(row.get("text") or "").strip()
    return f"{header}\n{body}".strip()


async def send_delivery(db: Any, bot: Any, row: dict[str, Any]) -> bool:
    """Send one delivery to its recipient's private chat and mark it ``sent``."""

    chat_id = int(row.get("recipient_id") or 0)
    if chat_id == 0:
        return False
    lang = _lang_for(db, chat_id, str(row.get("text") or ""))
    try:
        await bot.send_message(
            chat_id=chat_id, text=delivery_message(db, row, lang)
        )
    except Exception as error:  # noqa: BLE001 - a blocked bot must not crash
        logger.warning("Could not deliver urgent message (%s)", type(error).__name__)
        return False
    set_delivery_state(db, int(row["id"]), "sent")
    return True


async def deliver_pending(
    db: Any,
    bot: Any,
    recipient_id: int,
    now: datetime | None = None,
) -> int:
    """Deliver every due urgent text for a recipient who just became active.

    Called at the top of the private-text and group-text handlers. Delivery is
    at-most-once per row: the state flips to ``delivered`` only after Telegram
    accepted the message, so a failure stays retryable on the next activity.

    Args:
        db: Shared storage.
        bot: Telegram bot used for ``send_message``.
        recipient_id: The user who was just seen active.
        now: Reference instant, mainly for tests.

    Returns:
        The number of messages delivered.
    """

    delivered = 0
    for row in due_deliveries(db, recipient_id, now):
        chat_id = int(row.get("recipient_id") or 0)
        lang = _lang_for(db, chat_id, str(row.get("text") or ""))
        try:
            await bot.send_message(
                chat_id=chat_id, text=delivery_message(db, row, lang)
            )
        except Exception as error:  # noqa: BLE001 - retry on next activity
            logger.warning(
                "Could not deliver urgent message %s (%s)",
                row.get("id"),
                type(error).__name__,
            )
            continue
        set_delivery_state(db, int(row["id"]), "delivered")
        delivered += 1
    return delivered


# ---------------------------------------------------------------------------
# Verified calling
# ---------------------------------------------------------------------------


def verified_phone(db: Any, user_id: int) -> str:
    """Return the user's verified E.164 number, or ``""`` when none is.

    An unverified number is treated exactly like no number: it is never
    returned, so it can never be dialled by mistake.
    """

    try:
        row = db.get_user_phone(int(user_id))
    except Exception:  # noqa: BLE001 - a broken read means no number
        return ""
    if not row:
        return ""
    phone = str(row.get("phone_e164") or "").strip()
    verified = str(row.get("verified_at") or "").strip()
    return phone if phone and verified else ""


def place_urgent_call(
    db: Any,
    calls: Any,
    settings: Any,
    recipient_id: int,
    sender_label: str,
    text: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Place a guarded call through the shared :class:`CallEscalator`.

    The guard order is deliberate: a verified number is required before
    anything else is considered, then the recipient's mute preference, then
    the existing monthly budget and hourly limiter. The sender never supplies
    a number.

    Args:
        db: Shared storage (phones, prefs, call log).
        calls: Configured ``CallEscalator`` (its dry-run mode is honoured).
        settings: Runtime settings supplying the budget and call limiter.
        recipient_id: The person to dial.
        sender_label: ``@username`` or display label for the spoken text.
        text: The urgent message that is read out.
        now: Reference instant, mainly for tests.

    Returns:
        ``{"ok": bool, "state": str, ...}`` with ``state`` one of ``called``,
        ``unverified``, ``muted``, ``budget``, ``rate``, ``dry_run`` or
        ``failed``. ``phone`` is the dialled E.164 number on success.
    """

    moment = _utc(now)
    phone = verified_phone(db, recipient_id)
    if not phone:
        return {"ok": False, "state": "unverified", "phone": ""}
    if is_muted(db, recipient_id):
        return {"ok": False, "state": "muted", "phone": ""}

    budget = max(int(getattr(settings, "call_budget_monthly", 0) or 0), 0)
    if budget == 0:
        return {"ok": False, "state": "budget", "phone": ""}
    try:
        used = int(db.count_calls_month(recipient_id, moment.strftime("%Y-%m")))
    except Exception:  # noqa: BLE001 - an unreadable counter does not block
        used = 0
    if used >= budget:
        return {"ok": False, "state": "budget", "phone": ""}

    per_hour = max(int(getattr(settings, "call_rate_limit_per_hour", 0) or 0), 0)
    if per_hour:
        since = _iso(moment - timedelta(hours=1))
        try:
            recent = int(db.count_calls_since(recipient_id, since))
        except Exception:  # noqa: BLE001 - see above
            recent = 0
        if recent >= per_hour:
            return {"ok": False, "state": "rate", "phone": ""}

    message = (
        f"This is JumnuyBot with an urgent message from {_collapse(sender_label)}. "
        f"{_collapse(text)}"
    )
    try:
        result = calls.place_call(message, phone)
    except Exception:  # noqa: BLE001 - provider failures are reported, not raised
        result = None

    placed = bool(getattr(result, "placed", False))
    provider = str(getattr(result, "provider", "") or "")
    status = "placed" if placed else ("dry_run" if provider == "dry-run" else "failed")
    try:
        db.record_call(
            None,
            int(recipient_id),
            provider,
            str(getattr(result, "call_sid", "") or ""),
            status,
        )
    except Exception:  # noqa: BLE001 - an audit failure must not undo the call
        logger.exception("Could not record the urgent call")

    if placed:
        return {
            "ok": True,
            "state": "called",
            "phone": phone,
            "call_sid": str(getattr(result, "call_sid", "") or ""),
        }
    if provider == "dry-run":
        return {
            "ok": False,
            "state": "dry_run",
            "phone": "",
            "detail": str(getattr(result, "detail", "") or ""),
        }
    return {
        "ok": False,
        "state": "failed",
        "phone": "",
        "detail": str(getattr(result, "detail", "") or "provider error"),
    }


def call_refusal(
    state: str,
    recipient_name: str,
    settings: Any = None,
    lang: str = "en",
) -> str:
    """Return the sender-facing explanation for a refused call."""

    if state == "unverified":
        return _t(
            lang,
            f"{recipient_name} hasn't enabled calls yet — ✉️ Send as message instead.",
            f"{recipient_name} មិនទាន់បើកការហៅទេ — ✉️ ផ្ញើជាសារវិញ។",
        )
    if state == "muted":
        return _t(
            lang,
            f"{recipient_name} muted urgent calls until they turn them back on.",
            f"{recipient_name} បានបិទការហៅបន្ទាន់ រហូតដល់ពួកគេបើកវិញ។",
        )
    if state == "budget":
        budget = int(getattr(settings, "call_budget_monthly", 0) or 0)
        return _t(
            lang,
            f"Call not placed: {recipient_name}'s monthly call budget "
            f"({budget}/month) is used up.",
            f"មិនបានហៅ៖ ថវិកាហៅប្រចាំខែរបស់ {recipient_name} ({budget}/month) អស់ហើយ។",
        )
    if state == "rate":
        limit = int(getattr(settings, "call_rate_limit_per_hour", 0) or 0)
        return _t(
            lang,
            f"Call not placed: the hourly call limit ({limit}/hour) is reached.",
            f"មិនបានហៅ៖ ដល់កំណត់ការហៅប្រចាំម៉ោង ({limit}/hour)។",
        )
    if state == "dry_run":
        return _t(
            lang,
            "Call not placed: calling is not configured. ✉️ Send as message instead.",
            "មិនបានហៅ៖ ការហៅមិនទាន់កំណត់។ ✉️ ផ្ញើជាសារវិញ។",
        )
    return _t(
        lang,
        "Call failed — ✉️ Send as message instead.",
        "ការហៅបរាជ័យ — ✉️ ផ្ញើជាសារវិញ។",
    )


def masked_phone(phone: Any) -> str:
    """Return a dialled number masked for the sender-facing reply."""

    return mask_phone(str(phone or ""))
