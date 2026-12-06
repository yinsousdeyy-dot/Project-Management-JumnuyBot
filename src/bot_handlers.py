"""Telegram handler callables for the JumnuyBot group flow (SCRUM-45).

Every handler is a thin adapter over the Sprint 3 modules held in
:class:`~src.bot_services.BotServices` (read from
``context.bot_data["services"]``). The module owns three concerns:

* **Message chunking** -- Telegram rejects messages longer than 4096 UTF-16
  code units, so :func:`chunk_text` splits output on paragraph boundaries when
  possible and hard-splits otherwise.
* **Address detection** -- in groups the bot only answers when explicitly
  mentioned (``@botname``) or replied to, while messages are always ingested
  first so search and ``/today`` see the latest conversation.
* **Consent and admin flows** -- adding the bot returns a consent prompt with
  an inline Approve button; approving, ``/authorize`` and ``/revoke`` are
  all gated by the existing admin allow-list.

All handlers are async and fully offline-testable: they only touch the objects
stored in ``context.bot_data`` and the bot methods supplied by the test double.
"""

from __future__ import annotations

import asyncio
import logging
import re
import warnings
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from html import escape, unescape
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MessageEntity,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    ChatMemberHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

from src import inline_mention, secretary, urgent
from src.automation_handlers import (
    AUTOMATION_CALLBACK_PATTERN,
    automation_tick,
    cmd_automation,
    cmd_automations,
    on_automation_action,
    on_automation_group_message,
)
from src.automations import AutomationEngine
from src.call_me import handle_callme, handle_stopcalls, handle_verify
from src.chat_assistant import TIMEOUT_REPLY
from src.conversation_digest import parse_period
from src.follow_up_handlers import (
    FOLLOWUP_PATTERN,
    followup_tick,
    manager_for,
    note_group_activity,
    on_followup_action,
    on_followup_text,
)
from src.follow_ups import is_forwarded
from src.health import record_tick
from src.logging_setup import redact
from src.payment_handlers import cmd_pricing, cmd_subscribe
from src.personal_assistant import (
    BTN_IMPORTANT,
    BTN_SCHEDULE,
    BTN_SEARCH,
    BTN_SUMMARY,
    BTN_URGENT,
    MENU_BUTTONS,
    PENDING_IMPORTANT,
    PENDING_SCHEDULE,
    PENDING_SEARCH,
    PENDING_SUMMARY,
    PENDING_URGENT,
    is_menu_button,
    pop_pending,
    set_pending,
)
from src.retention import ensure_policy, retention_tick
from src.source_references import format_message_date, message_link, render_hit, render_sources
from src.study_assistant import _extract_text_from_bytes

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids import cycles
    from src.bot_services import BotServices

__all__ = [
    "BOT_COMMANDS",
    "CHAT_MESSAGE_LIMIT",
    "chunk_text",
    "cmd_assign",
    "cmd_assignments",
    "cmd_callme",
    "cmd_confirm",
    "cmd_decisions",
    "cmd_explain",
    "cmd_flashcards",
    "cmd_month",
    "cmd_mytasks",
    "cmd_urgent_prefs",
    "cmd_quiz",
    "cmd_remind",
    "cmd_stopcalls",
    "cmd_today",
    "cmd_verify",
    "cmd_week",
    "is_addressed_to_bot",
    "main_menu_keyboard",
    "on_approve",
    "on_document",
    "on_edited_message",
    "on_error",
    "on_group_text",
    "on_inline_query",
    "on_my_chat_member",
    "on_private_message",
    "on_purge_action",
    "on_urgent_action",
    "register_handlers",
    "reminder_tick",
    "retention_tick",
    "thinking",
]

logger = logging.getLogger(__name__)

#: Telegram's hard limit for a single text message, in UTF-16 code units
#: (the unit Telegram itself counts, where an emoji costs 2).
CHAT_MESSAGE_LIMIT = 4096

#: Maximum length of a search-result excerpt.
HIT_EXCERPT_LIMIT = 160

#: Callback pattern emitted by the consent keyboard (registration contract).
_APPROVE_PATTERN = r"^approve:-?\d+$"
#: Parsing variant with a capture group for the chat id.
_APPROVE_PARSE_RE = re.compile(r"^approve:(-?\d+)$")

#: Callback pattern emitted by the deadline-confirmation keyboard.
_TASK_PATTERN = r"^task:(?:confirm|edit|dismiss):-?\d+$"
#: Parsing variant with capture groups for the action and assignment id.
_TASK_PARSE_RE = re.compile(r"^task:(confirm|edit|dismiss):(-?\d+)$")

#: Callback pattern emitted by the private multi-task choice keyboard.
_TASK_ATTACH_PATTERN = r"^task:attach:-?\d+$"
#: Parsing variant with a capture group for the chosen task id.
_TASK_ATTACH_PARSE_RE = re.compile(r"^task:attach:(-?\d+)$")

#: Callback pattern emitted by the purge confirmation keyboard.
_PURGE_PATTERN = r"^purge:(?:me|cancel)$"
#: Parsing variant with a capture group for the chosen action.
_PURGE_PARSE_RE = re.compile(r"^purge:(me|cancel)$")

#: Group messages older than this many seconds are history: never ping for them.
_DEADLINE_PING_WINDOW_SECONDS = 10 * 60

#: Period phrase a natural-language digest request may name.
_DIGEST_PERIOD = (
    r"(?:\d{1,3}\s*(?:days?|weeks?)|today|yesterday|"
    r"(?:this|last)\s+(?:week|month)|week|month|all(?:\s+time)?)"
)

#: Noun a digest request is built around.
_DIGEST_NOUN = r"(?:conversation|discussion|chat|summary|recap|digest)"

#: Matches "conversation of today", "today's summary", "summary for this week".
_DIGEST_PATTERN = re.compile(
    rf"\b{_DIGEST_NOUN}\b\s+(?:of|for|from)\s+(?:the\s+|last\s+|past\s+)?"
    rf"{_DIGEST_PERIOD}\b"
    rf"|\b{_DIGEST_PERIOD}(?:['\u2019]s|s['\u2019])?\s+{_DIGEST_NOUN}\b",
    re.IGNORECASE,
)

#: Extracts the period phrase (``today``, ``this week``, ``3 days``) itself.
_DIGEST_PERIOD_RE = re.compile(rf"\b{_DIGEST_PERIOD}\b", re.IGNORECASE)

#: Telegram native command menu entries registered via ``set_my_commands``.
BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "Start the bot or request group consent"),
    ("menu", "Show the assistant keyboard"),
    ("help", "Show all available commands"),
    ("ask", "Search class messages with cited links"),
    ("today", "Summarize today's announcements"),
    ("week", "Summarize this week's conversation"),
    ("month", "Summarize this month's conversation"),
    ("urgent", "Send an urgent message, or triage your own task"),
    ("important", "Store a task that matters"),
    ("search", "Find stored messages, photos and files"),
    ("recap", "Summarize recent activity and open tasks"),
    ("schedule", "Create a task and its reminders"),
    ("tasks", "List your open tasks"),
    ("assignments", "List detected or confirmed deadlines"),
    ("confirm", "Confirm a deadline and schedule a reminder"),
    ("done", "Mark an assignment as completed"),
    ("remind", "Schedule or configure reminder lead time"),
    ("explain", "Explain a concept from study notes"),
    ("quiz", "Generate practice quiz questions"),
    ("flashcards", "Create revision flashcards"),
    ("decisions", "Summarize team meeting decisions"),
    ("assign", "Assign a task to a team member"),
    ("mytasks", "List tasks assigned to you"),
    ("callme", "Add a phone number for critical-task calls"),
    ("verify", "Confirm the code sent by /callme"),
    ("stopcalls", "Remove your phone number and stop calls"),
    ("authorize", "Admin: authorize this group"),
    ("revoke", "Admin: revoke group authorization"),
    ("purge", "Delete stored messages older than the retention window"),
)

#: Statuses that mean the bot is now a (usable) member of the chat.
_ADDED_STATUSES = frozenset({"member", "administrator"})

#: Statuses that mean the bot was removed from the chat.
_REMOVED_STATUSES = frozenset({"left", "kicked"})

#: Chat-member statuses that count as a group administrator.
_GROUP_ADMIN_STATUSES = frozenset({"creator", "administrator"})

WELCOME_TEXT = (
    "Welcome to JumnuyBot! I help your class group find messages and "
    "announcements.\n\n"
    "Commands:\n"
    "/ask <question> - search class messages\n"
    "/today [period] - summarize today's announcements\n"
    "/week [period] - summarize this week's conversation\n"
    "/month [period] - summarize this month's conversation\n"
    "/assignments - list detected or confirmed deadlines\n"
    "/confirm <id> - confirm a candidate deadline and schedule a reminder\n"
    "/done <id> - mark an assignment as completed\n"
    "/remind <id> [minutes] - schedule or configure reminders\n"
    "/help - show this help\n\n"
    "Admins can enable the bot in a group with /authorize and disable it "
    "with /revoke."
)

HELP_TEXT = (
    "JumnuyBot help\n\n"
    "/ask <question> - search stored class messages and get cited links\n"
    "/today [period] - summarize today's announcements with sources\n"
    "/week [period] - this week's conversation digest\n"
    "/month [period] - this month's conversation digest\n"
    "/assignments [status] - list tracked assignments and deadlines\n"
    "/confirm <id> - confirm a detected deadline and set a reminder\n"
    "/done <id> - mark an assignment as done\n"
    "/remind <id> [minutes] | /remind lead <minutes> - manage reminders\n"
    "/explain <topic> - explain a concept from study notes\n"
    "/quiz [topic] | /flashcards [topic] - exam practice\n"
    "/decisions | /assign <id> [user_id] | /mytasks - group project tracking\n"
    "/help - show this help\n\n"
    "Digests cover messages, people, files, photos, media, links and top "
    "topics; add a period such as /today 3 days or /week last week.\n\n"
    "In a group, mention me (@{username}) or reply to one of my messages to "
    "ask a question. Groups must be authorized by an admin first. "
    "/authorize and /revoke are admin-only."
)

READY_TEXT = (
    "JumnuyBot is ready. Use /ask <question>, mention me, or send /today "
    "for today's announcements."
)

ERROR_TEXT = "Something went wrong. Please try again."

USAGE_ASK = "Usage: /ask <question>"

NO_MATCHES = "No matching messages found."

EMPTY_MENTION = "Please include a question after mentioning me."

UNCERTAINTY_NOTE = (
    "Note: some announcements may conflict, so this summary may be "
    "uncertain. Please verify against the linked messages."
)

PURGE_GROUP_ADMIN_ONLY = (
    "Only a group administrator can purge this group's stored messages."
)

PURGE_CONFIRM_PRIVATE = (
    "This deletes your entire private archive: stored messages, the tasks "
    "created from them and their reminders. This cannot be undone.\n\n"
    "Delete everything now?"
)

PURGE_CANCELLED = "Purge cancelled. Nothing was deleted."

PURGE_DONE = "Your archive has been purged."

PURGE_UNAVAILABLE = "Purging is unavailable right now. Please try again later."

PURGE_NOT_YOURS = "Only the owner of this archive can confirm its purge."


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def _utf16_len(text: str) -> int:
    """Return ``text``'s length in UTF-16 code units, as Telegram counts it.

    Python's ``len`` counts code points, so an emoji or any other astral
    character costs 1 there but 2 in UTF-16. Encoding to UTF-16 little-endian
    and halving the byte count gives the real cost without guessing widths.
    """

    return len(text.encode("utf-16-le")) // 2


def _sanitize_text(text: str) -> str:
    """Return ``text`` with any unpaired surrogate replaced by ``U+FFFD``.

    A lone surrogate (possible in text decoded from bytes with
    ``surrogateescape``) cannot be encoded to UTF-16 or serialised as JSON, so
    both :func:`_utf16_len` and Telegram itself would reject it. Replacing it
    at the boundary keeps :func:`chunk_text` total: it must never raise inside
    the publish path, where an exception would lose the answer.

    A correctly ordered surrogate *pair* is left alone, so an astral character
    stored as two code points still becomes one character rather than two
    replacement marks.
    """

    try:
        text.encode("utf-16-le")
    except UnicodeEncodeError:
        return "".join(_without_lone_surrogates(text))
    return text


def _without_lone_surrogates(text: str) -> Iterable[str]:
    """Yield ``text`` with surrogate pairs combined and lone halves replaced.

    A pair becomes the single astral character it represents, and any unpaired
    half becomes ``U+FFFD`` so the result is always encodable as UTF-16.
    """

    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if 0xD800 <= ord(char) <= 0xDBFF and index + 1 < length:
            low = text[index + 1]
            if 0xDC00 <= ord(low) <= 0xDFFF:
                # Python refuses to encode a surrogate pair as two code points,
                # so fold it back into the single astral character it stands for.
                yield chr(0x10000 + ((ord(char) - 0xD800) << 10) + (ord(low) - 0xDC00))
                index += 2
                continue
        yield "\ufffd" if 0xD800 <= ord(char) <= 0xDFFF else char
        index += 1


def chunk_text(text: str, limit: int = CHAT_MESSAGE_LIMIT) -> list[str]:
    """Split ``text`` into non-empty chunks of at most ``limit`` UTF-16 units.

    Paragraphs (separated by blank lines) are kept together when they fit, and
    long lines are hard-split so Telegram's 4096-unit ceiling is never
    exceeded. The limit is measured in UTF-16 code units -- the unit Telegram
    itself enforces, in which an emoji or any astral character costs 2 -- not
    Python code points, so an emoji-rich reply cannot slip past the check and
    be rejected with a 400. Whitespace-only input yields an empty list; no
    returned chunk is empty or whitespace-only.

    Args:
        text: The text to split. Non-string values are coerced via ``str``;
            ``None`` is treated as empty.
        limit: Maximum chunk length in UTF-16 code units. Values below 1 are
            clamped to 1.

    Returns:
        A list of non-empty strings, each at most ``limit`` UTF-16 code units
        long.
    """

    if text is None:
        return []
    if not isinstance(text, str):
        text = str(text)

    size = max(int(limit), 1)
    normalized = _sanitize_text(text).replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return []

    chunks: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append(current)
        current = ""

    def hard_split(piece_limit: int, paragraph: str) -> str:
        """Cut ``paragraph`` into pieces fitting ``piece_limit`` UTF-16 units.

        The cut point is found by accumulating whole characters, so a surrogate
        pair is never split in half. A newline inside the budget is preferred
        as a boundary, matching the previous behaviour. Returns the leftover
        tail, which still fits and belongs to the next chunk.
        """

        remaining = paragraph
        while _utf16_len(remaining) > piece_limit:
            used = 0
            cut = 0
            while cut < len(remaining):
                cost = _utf16_len(remaining[cut])
                if used + cost > piece_limit:
                    break
                used += cost
                cut += 1
            if cut <= 0:
                # A single character wider than the limit (only possible with
                # a tiny custom limit): take it whole rather than emit nothing.
                cut = 1
            split_at = remaining.rfind("\n", 0, cut + 1)
            if split_at <= 0 or not remaining[:split_at].strip():
                split_at = cut
            piece = remaining[:split_at].strip()
            if piece:
                chunks.append(piece)
            remaining = remaining[split_at:].lstrip("\n")
        return remaining

    for paragraph in normalized.split("\n\n"):
        if not paragraph.strip():
            # Collapse repeated blank lines; paragraphs already carry text.
            continue

        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if _utf16_len(candidate) <= size:
            current = candidate
            continue

        flush()

        if _utf16_len(paragraph) <= size:
            current = paragraph
            continue

        # Hard-split an oversized paragraph, preferring newline boundaries.
        tail = hard_split(size, paragraph)
        if tail.strip():
            current = tail

    flush()
    return [chunk for chunk in chunks if chunk.strip()]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _services(context: ContextTypes.DEFAULT_TYPE) -> "BotServices":
    """Return the :class:`BotServices` stored on ``context.bot_data``."""

    return context.bot_data["services"]


def _chat_type(chat: Any) -> str:
    """Return a chat type as a lowercase string (``"private"``, ...)."""

    raw = getattr(chat, "type", "")
    return str(getattr(raw, "value", raw)).lower()


def _status(value: Any) -> str:
    """Return a chat-member status as a lowercase string."""

    return str(getattr(value, "value", value)).lower()


def _chat_id_of(target: Any) -> int | None:
    """Extract a chat id from an int, Update, Message or chat-like object."""

    if isinstance(target, int) and not isinstance(target, bool):
        return target

    direct = getattr(target, "chat_id", None)
    if isinstance(direct, int) and not isinstance(direct, bool):
        return direct

    chat = getattr(target, "effective_chat", None)
    if chat is None:
        chat = getattr(target, "chat", None)
    chat_id = getattr(chat, "id", None)
    if isinstance(chat_id, int) and not isinstance(chat_id, bool):
        return chat_id

    message = getattr(target, "effective_message", None)
    if message is not None:
        message_chat = getattr(message, "chat", None)
        message_chat_id = getattr(message_chat, "id", None)
        if isinstance(message_chat_id, int) and not isinstance(message_chat_id, bool):
            return message_chat_id
    return None


def _sender_id(update: Update) -> int | None:
    """Return the sending user's id, or ``None`` when unknown."""

    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    return user_id if isinstance(user_id, int) and not isinstance(user_id, bool) else None


async def _is_chat_admin(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """Return True only when the sender is a creator/administrator of the chat.

    Telegram's ``get_chat_member`` is the source of truth. Every failure mode
    (network error, ``Bad Request``, missing ids) is treated as *not* an
    administrator so that authorize/revoke simply fall back to the configured
    ``admin_user_ids`` allow-list. This helper never raises.
    """

    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return False

    try:
        member = await context.bot.get_chat_member(
            chat_id=chat_id, user_id=user_id
        )
    except Exception:  # noqa: BLE001 - any failure means "not an admin"
        logger.debug("Could not resolve chat member status for chat %s", chat_id)
        return False

    return _status(getattr(member, "status", "")) in _GROUP_ADMIN_STATUSES


def _bot_username(services: "BotServices") -> str:
    """Return the configured bot username without a leading ``@``."""

    return (getattr(services.settings, "bot_username", "") or "").strip().lstrip("@")


def _approve_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """Build the one-button consent keyboard for ``chat_id``."""

    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Approve", callback_data=f"approve:{int(chat_id)}")]]
    )


def _purge_keyboard() -> InlineKeyboardMarkup:
    """Build the confirm/cancel keyboard shown before a private purge."""

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Delete everything", callback_data="purge:me"),
                InlineKeyboardButton("Cancel", callback_data="purge:cancel"),
            ]
        ]
    )


async def _can_purge(
    update: Update, context: ContextTypes.DEFAULT_TYPE, services: "BotServices"
) -> bool:
    """Return whether the sender may purge this group's shared history.

    Either a configured bot administrator or a Telegram group administrator is
    accepted; everyone else is refused. This mirrors the authorize/revoke gate
    but never *replies* itself, so the caller decides the wording.
    """

    user_id = _sender_id(update)
    if services.access.is_admin(user_id):
        return True
    return await _is_chat_admin(update, context)


def _purge_summary(result: dict[str, Any], keep_days: int | None) -> str:
    """Render what a purge actually deleted as a short factual report."""

    messages = int(result.get("messages") or 0)
    assignments = int(result.get("assignments") or 0)
    reminders = int(result.get("reminders") or 0)
    if not (messages or assignments or reminders):
        if keep_days is None:
            return "Nothing to purge: nothing is stored."
        return f"Nothing to purge: no stored messages older than {keep_days} days."
    body = (
        f"Purged {messages} stored message(s), {assignments} task(s) and "
        f"{reminders} reminder(s)."
    )
    if keep_days is not None:
        body += f"\nKept: messages from the last {keep_days} days."
    return body


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Build the persistent assistant keyboard shown in private chats.

    The six buttons sit directly above the input field. Button presses arrive
    as ordinary text messages carrying the label, so the private handler chain
    maps them back to their commands with
    :func:`~src.urgent.command_for_label`.

    Returns:
        The shared three-row reply keyboard from
        :func:`~src.urgent.reply_keyboard`.
    """

    return urgent.reply_keyboard()


def _menu_hint() -> str:
    """Return the short hint listing the assistant buttons."""

    return (
        "Use the buttons above the input bar:\n"
        + "\n".join(f"- {label}" for label in urgent.LABEL_COMMANDS)
    )


def _message_media(message: Any) -> dict[str, Any] | None:
    """Extract media metadata from a Telegram message for ingestion."""

    try:
        if getattr(message, "document", None) is not None:
            document = message.document
            return {
                "media_type": "document",
                "file_name": getattr(document, "file_name", "") or "",
                "file_id": getattr(document, "file_id", "") or "",
                "mime_type": getattr(document, "mime_type", "") or "",
                "file_size": getattr(document, "file_size", 0) or 0,
            }
        photos = getattr(message, "photo", None)
        if photos:
            best = max(photos, key=lambda item: getattr(item, "file_size", 0) or 0)
            return {
                "media_type": "photo",
                "file_name": "",
                "file_id": getattr(best, "file_id", "") or "",
                "mime_type": "image/jpeg",
                "file_size": getattr(best, "file_size", 0) or 0,
            }
        for attribute, kind in (
            ("video", "video"),
            ("animation", "animation"),
            ("audio", "audio"),
            ("voice", "voice"),
            ("video_note", "video_note"),
            ("sticker", "sticker"),
        ):
            payload = getattr(message, attribute, None)
            if payload is None:
                continue
            return {
                "media_type": kind,
                "file_name": getattr(payload, "file_name", "") or "",
                "file_id": getattr(payload, "file_id", "") or "",
                "mime_type": getattr(payload, "mime_type", "") or "",
                "file_size": getattr(payload, "file_size", 0) or 0,
            }
    except Exception:  # noqa: BLE001 - media extraction is best effort
        return None
    return None


def _excerpt(text: str, limit: int = HIT_EXCERPT_LIMIT) -> str:
    """Collapse whitespace in ``text`` and cap it at ``limit`` characters."""

    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(limit - 3, 0)].rstrip() + "..."


async def _reply(context: ContextTypes.DEFAULT_TYPE, target: Any, text: str) -> None:
    """Send ``text`` to the chat behind ``target``, one chunk at a time."""

    chat_id = _chat_id_of(target)
    if chat_id is None:
        return
    for chunk in chunk_text(text):
        await context.bot.send_message(chat_id=chat_id, text=chunk)


#: Placeholder shown while an answer is still being produced.
THINKING_LABELS: dict[str, str] = {
    "en": "⏳ Thinking…",
    "km": "⏳ កំពុងគិត…",
}

#: Shown when a finished answer turned out to be empty.
THINKING_EMPTY = "I couldn't find an answer."

#: How often the typing action is renewed; Telegram hides it after ~5 s.
TYPING_REFRESH_SECONDS = 4.0

#: Longest error reason written to the log, so one message cannot flood it.
ERROR_REASON_LIMIT = 200

#: HTML tag shape, used only to downgrade a rejected body to plain text.
_HTML_TAG_RE = re.compile(r"<[^>]*>")


def _error_reason(
    error: BaseException | None,
    limit: int = ERROR_REASON_LIMIT,
    secrets: Iterable[str] = (),
) -> str:
    """Return a redacted, length-capped description of ``error`` for the log.

    Telegram errors can carry the bot token in their message, so the text is
    passed through :func:`~src.logging_setup.redact` -- with any known
    credential masked literally as well -- before it is ever logged.
    """

    if error is None:
        return "none"
    reason = redact(str(error), secrets)
    if len(reason) > limit:
        reason = reason[: max(limit - 3, 0)] + "..."
    return reason


def _configured_secrets(context: Any) -> tuple[str, ...]:
    """Return credentials this process already holds, for literal masking."""

    services = getattr(context, "bot_data", None)
    settings = getattr(services.get("services"), "settings", None) if services else None
    token = getattr(settings, "telegram_bot_token", None)
    return (token,) if isinstance(token, str) and token else ()


def _plain_text(text: str) -> str:
    """Return ``text`` with HTML tags dropped and the common entities decoded."""

    return unescape(_HTML_TAG_RE.sub("", str(text)))


class _Thinking:
    """Mutable handle yielded by :func:`thinking`.

    ``set`` publishes the final answer (editing the placeholder when one is
    visible) and ``fail`` publishes an error in its place.
    """

    def __init__(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        *,
        enabled: bool,
        label: str,
        reply_markup: Any = None,
        parse_mode: str | None = None,
    ) -> None:
        self._context = context
        self._chat_id = chat_id
        self.enabled = enabled
        self.label = label
        self.reply_markup = reply_markup
        self.parse_mode = parse_mode
        self.placeholder_id: int | None = None
        #: Id of the message that finally carries the answer. Set once, so a
        #: caller can remember it (for example to resolve later replies).
        self.message_id: int | None = None
        self.done = False
        #: Serialises the placeholder send against the final publish, so a
        #: slow answer can never leave a stray placeholder after the text.
        self.lock = asyncio.Lock()

    async def set(self, text: str) -> None:
        """Publish ``text``, editing the visible placeholder when there is one."""

        await self._publish(text)

    async def fail(self, text: str) -> None:
        """Publish ``text`` as the error result of the failed work."""

        await self._publish(text or ERROR_TEXT)

    async def fail_if_visible(self, text: str) -> None:
        """Replace a visible placeholder with ``text``; never send a new one.

        Taking the lock waits out an in-flight placeholder send, so a failure
        can neither leave a spinner behind nor race a second error message.
        """

        async with self.lock:
            if self.done or self.placeholder_id is None:
                return
            await self._publish_locked(text or ERROR_TEXT)

    async def _publish(self, text: str) -> None:
        async with self.lock:
            await self._publish_locked(text)

    async def _publish_locked(self, text: str) -> None:
        if self.done:
            return
        self.done = True
        if not self._chat_id:
            # No resolvable chat means nowhere to send; never target ``0``.
            return

        chunks = chunk_text(text)
        if not chunks:
            chunks = [THINKING_EMPTY]
        elif self.placeholder_id is not None and chunks[0] == self.label:
            # A final answer identical to the placeholder would leave the
            # spinner on screen, so fall back to the explicit empty text.
            chunks = [THINKING_EMPTY, *chunks[1:]]

        bot = self._context.bot
        if self.placeholder_id is None:
            await self._send_chunks(bot, chunks)
            return

        try:
            await bot.edit_message_text(
                chat_id=self._chat_id,
                message_id=self.placeholder_id,
                text=chunks[0],
                parse_mode=self.parse_mode,
            )
        except BadRequest as error:
            if "message is not modified" in str(error).lower():
                # The placeholder already shows this text: nothing to send.
                logger.debug("Placeholder already held the answer in chat %s", self._chat_id)
                self.message_id = self.message_id or self.placeholder_id
                return
            logger.warning(
                "Could not edit the placeholder in chat %s (%s); sending instead",
                self._chat_id,
                _error_reason(error),
            )
            await self._redeliver(bot, chunks)
            return
        except Exception as error:  # noqa: BLE001 - a lost answer is worse
            logger.warning(
                "Could not edit the placeholder in chat %s (%s); sending instead",
                self._chat_id,
                _error_reason(error),
            )
            await self._redeliver(bot, chunks)
            return
        # The edit worked, so the placeholder now holds the answer: send only the
        # tail, and never delete the message the reader is looking at.
        self.message_id = self.message_id or self.placeholder_id
        await self._send_chunks(bot, chunks[1:])

    async def _redeliver(self, bot: Any, chunks: list[str]) -> None:
        """Send the whole answer after a failed edit, then drop the spinner."""

        await self._send_chunks(bot, chunks)
        await self._delete_placeholder(bot)

    async def _send_chunks(self, bot: Any, chunks: list[str]) -> None:
        """Deliver ``chunks`` with ``send_message``, never raising.

        Used for the tail of a successfully edited answer and, via
        :meth:`_redeliver`, for the whole answer when the edit failed or no
        placeholder was shown. A malformed HTML body (a hard split can land
        inside a tag) is retried once as stripped plain text so the answer
        still reaches the reader instead of vanishing into a 400.
        """

        for chunk in chunks:
            try:
                sent = await bot.send_message(
                    chat_id=self._chat_id,
                    text=chunk,
                    reply_markup=self.reply_markup,
                    parse_mode=self.parse_mode,
                )
                if self.message_id is None:
                    self.message_id = _message_id_of(sent)
            except BadRequest as error:
                if self.parse_mode is None:
                    logger.error(
                        "Could not deliver a chunk to chat %s (%s)",
                        self._chat_id,
                        _error_reason(error),
                    )
                    continue
                logger.warning(
                    "Retrying a chunk for chat %s as plain text (%s)",
                    self._chat_id,
                    _error_reason(error),
                )
                try:
                    await bot.send_message(
                        chat_id=self._chat_id,
                        text=_plain_text(chunk),
                        reply_markup=self.reply_markup,
                        parse_mode=None,
                    )
                except Exception as retry_error:  # noqa: BLE001 - never raise
                    logger.error(
                        "Could not deliver a chunk to chat %s (%s)",
                        self._chat_id,
                        _error_reason(retry_error),
                    )
            except Exception as error:  # noqa: BLE001 - never raise
                logger.error(
                    "Could not deliver a chunk to chat %s (%s)",
                    self._chat_id,
                    _error_reason(error),
                )

    async def _delete_placeholder(self, bot: Any) -> None:
        """Best-effort removal of the spinner; a failure is only logged."""

        if self.placeholder_id is None:
            return
        try:
            await bot.delete_message(chat_id=self._chat_id, message_id=self.placeholder_id)
            self.placeholder_id = None
        except Exception as error:  # noqa: BLE001 - a lingering spinner is cosmetic
            logger.debug(
                "Could not delete the placeholder in chat %s (%s)",
                self._chat_id,
                _error_reason(error),
            )

    async def show_placeholder(self, text: str) -> None:
        """Send the placeholder once, unless the answer already went out."""

        async with self.lock:
            if self.done or self.placeholder_id is not None:
                return
            sent = await self._context.bot.send_message(
                chat_id=self._chat_id,
                text=text,
                reply_markup=self.reply_markup,
                parse_mode=self.parse_mode,
            )
            self.placeholder_id = _message_id_of(sent)


async def _quietly(task: "asyncio.Task[Any] | None") -> None:
    """Await ``task`` while swallowing its cancellation or failure."""

    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001
        pass


def _message_id_of(sent: Any) -> int | None:
    """Return the ``message_id`` of a sent Telegram message, if it has one."""

    value = getattr(sent, "message_id", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _thinking_enabled(services: Any) -> bool:
    """Return whether the ``⏳`` placeholder is enabled for this deployment."""

    settings = getattr(services, "settings", None)
    return bool(getattr(settings, "thinking_indicator", True))


def _thinking_lang(
    services: Any, update: Any = None, *, user_id: int | None = None
) -> str:
    """Return the reply language (``en``/``km``) for the placeholder label.

    ``user_id`` covers helpers that know the user but never see the update, so
    a Khmer-only reader still gets the Khmer placeholder.
    """

    db = getattr(services, "db", None)
    settings = getattr(services, "settings", None)
    message = getattr(update, "effective_message", None) if update is not None else None
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    sender_id = _sender_id(update) if update is not None else user_id
    try:
        return secretary.effective_language(db, sender_id, text, settings)
    except Exception:  # noqa: BLE001 - the label is cosmetic, never fail on it
        return "en"


@asynccontextmanager
async def thinking(
    context: ContextTypes.DEFAULT_TYPE,
    target: Any,
    *,
    enabled: bool,
    label: str = "",
    lang: str = "en",
    fast_ms: int = 400,
    reply_markup: Any = None,
    parse_mode: str | None = None,
) -> AsyncIterator[_Thinking]:
    """Send a typing action and show one placeholder only when work is slow.

    A ``fast_ms`` sleep task races the caller's body: whichever of
    ``show_placeholder`` and ``set`` takes the shared lock first wins, so a
    quick answer cancels the placeholder instead of flashing it, and a slow one
    shows exactly one message that ``set`` later edits in place.
    """

    chat_id = _chat_id_of(target)
    text = label or THINKING_LABELS.get(lang, THINKING_LABELS["en"])
    handle = _Thinking(
        context,
        chat_id or 0,
        enabled=enabled,
        label=text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    if chat_id is None or not enabled:
        yield handle
        return

    bot = context.bot
    stop = asyncio.Event()

    async def keep_typing() -> None:
        while not stop.is_set():
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:  # pragma: no cover - the action is cosmetic only
                logger.debug("Could not send a typing action to chat %s", chat_id)
            try:
                await asyncio.wait_for(stop.wait(), timeout=TYPING_REFRESH_SECONDS)
            except asyncio.TimeoutError:
                continue

    async def show_placeholder_when_slow() -> None:
        try:
            await asyncio.sleep(max(int(fast_ms), 0) / 1000)
        except asyncio.CancelledError:  # pragma: no cover - fast answers
            return
        try:
            await handle.show_placeholder(text)
        except Exception:  # pragma: no cover - delivery is best effort
            logger.debug("Could not send the thinking placeholder to %s", chat_id)

    typing_task = asyncio.create_task(keep_typing())
    placeholder_task: asyncio.Task[Any] | None = None
    try:
        placeholder_task = asyncio.create_task(show_placeholder_when_slow())
        yield handle
    except Exception:
        # Only a visible placeholder needs rewriting: a fast failure has sent
        # nothing yet, and ``on_error`` delivers the single error notice.
        try:
            await handle.fail_if_visible(ERROR_TEXT)
        except Exception:  # pragma: no cover - Telegram may be down
            logger.debug("Could not publish the error text to %s", chat_id)
        raise
    finally:
        stop.set()
        await _quietly(placeholder_task)
        await _quietly(typing_task)


def _ingest_payload(update: Update) -> dict[str, Any]:
    """Build the minimal Telegram-shaped payload the ingestor understands."""

    message = getattr(update, "effective_message", None)
    if message is None:
        message = getattr(update, "message", None)
    if message is None:
        return {"message": {}}

    chat = getattr(message, "chat", None)
    sender = getattr(message, "from_user", None)

    text = getattr(message, "text", None)
    if text is None:
        text = getattr(message, "caption", None)

    sender_payload: dict[str, Any] | None = None
    if sender is not None:
        sender_payload = {
            "id": getattr(sender, "id", 0),
            "first_name": getattr(sender, "first_name", "") or "",
            "username": getattr(sender, "username", "") or "",
            "is_bot": bool(getattr(sender, "is_bot", False)),
        }

    return {
        "message": {
            "message_id": getattr(message, "message_id", None),
            "date": getattr(message, "date", None),
            "text": text,
            "chat": {
                "id": getattr(chat, "id", None),
                "title": getattr(chat, "title", "") or "",
                "type": _chat_type(chat),
            },
            "from": sender_payload,
            "media": _message_media(message),
        }
    }


def _lookup(callback: Any, chat_id: int) -> str:
    """Return ``callback(chat_id)`` as text, or ``""`` when it is unusable.

    Both lookups behind a hit (public username, group title) are cosmetic: a
    broken database must degrade one link label, never hide the result.
    """

    if not callable(callback):
        return ""
    try:
        raw = callback(chat_id)
    except Exception:  # noqa: BLE001 - labels are best effort
        return ""
    return raw.strip() if isinstance(raw, str) else ""


def _format_hits(
    hits: Iterable[Any],
    username_lookup: Any = None,
    *,
    tz_name: str = "UTC",
    lang: str = "en",
    chat_titles: Any = None,
) -> str:
    """Render ranked search hits as HTML lines with labelled links.

    The body is sent with ``parse_mode="HTML"``, so excerpts are escaped and
    the deep link lives in an anchor instead of being pasted as bare text: a
    ``t.me/c/...`` URL only resolves for people already in the group.

    Args:
        hits: Search hits exposing ``message`` with ``chat_id``/``message_id``.
        username_lookup: Optional ``chat_id -> str`` callable resolving a group's
            public username so links are ``t.me/<username>/<id>``.
        tz_name: IANA zone of the reader; dates are rendered in that clock.
        lang: ``"km"`` renders Khmer date names.
        chat_titles: Optional ``chat_id -> str`` callable resolving a group
            title, used as the anchor label.
    """

    lines: list[str] = []
    for index, hit in enumerate(hits, start=1):
        message = getattr(hit, "message", None)
        if message is None:
            continue
        chat_id = getattr(message, "chat_id", 0)
        lines.append(
            render_hit(
                index,
                chat_id,
                getattr(message, "message_id", 0),
                _excerpt(getattr(message, "text", "")) or "(no text)",
                getattr(message, "date", "") or "",
                username=_lookup(username_lookup, chat_id),
                title=_lookup(chat_titles, chat_id),
                tz_name=tz_name,
                lang=lang,
            )
        )
    return "\n\n".join(lines)


def _reader_timezone(services: Any, user_id: int | None) -> str:
    """Return the IANA zone the search results should be shown in.

    A private chat belongs to one reader, so their stored profile wins. In a
    group the bot answers whoever asked, so the ``SENDER``'s zone is used --
    never the group's configured zone, which belongs to nobody in particular.
    """

    settings = getattr(services, "settings", None)
    fallback = str(getattr(settings, "default_timezone", "UTC") or "UTC")
    db = getattr(services, "db", None)
    getter = getattr(db, "get_user", None)
    if not callable(getter) or not isinstance(user_id, int) or isinstance(user_id, bool):
        return fallback
    try:
        row = getter(user_id)
    except Exception:  # noqa: BLE001 - a broken profile must not hide results
        return fallback
    stored = str((row or {}).get("timezone") or "").strip()
    return stored or fallback


def _search_body(
    services: Any, hits: Any, query: str, user_id: int | None, lang: str, heading: str
) -> str:
    """Render an HTML search body in the asker's clock and language.

    Shared by ``/ask`` and the group mention branch so both show the same
    result format: reader-local dates, group-titled anchors, escaped excerpts.
    """

    db = getattr(services, "db", None)
    rendered = _format_hits(
        hits,
        getattr(db, "get_group_username", None),
        tz_name=_reader_timezone(services, user_id),
        lang=lang,
        chat_titles=getattr(db, "get_group_title", None),
    )
    return f"{heading}\u201c{escape(query)}\u201d:\n\n{rendered}"


#: Source links shown under one group AI answer.
GROUP_SOURCE_LINKS = 3


def _group_answer_body(
    services: Any, result: Any, query: str, user_id: int | None, lang: str
) -> str:
    """Render one group answer: the answer text, then up to three sources.

    The answer text is escaped because it is sent with ``parse_mode="HTML"``
    and the model replies in plain text. A deterministic reply (no gateway key
    yet matching hits) keeps the familiar ``Top matches for "<query>":``
    heading, while an AI answer or a refusal (quota, timeout) is shown as its
    own text. An empty answer means nothing was stored for the question (the
    ``NO_MATCHES`` notice); a non-dict result means ``call_net`` gave up on a
    slow gateway, which gets the shared timeout text instead. Source links come
    from :func:`_format_hits`, so the anchor label and reader-local date match
    ``/ask`` exactly.
    """

    data = result if isinstance(result, dict) else {}
    reply = str(data.get("reply") or "").strip()
    if not reply:
        # ``call_net`` reports its own hard timeout as ``None``; saying nothing
        # matched would misattribute a slow gateway to an empty archive.
        return NO_MATCHES if data else TIMEOUT_REPLY

    if data.get("used_ai") or not data.get("ok"):
        body = escape(reply)
    else:
        body = f"Top matches for \u201c{escape(query)}\u201d:\n\n{escape(reply)}"

    links = _group_source_links(services, data.get("sources"), user_id, lang)
    if links:
        body = f"{body}\n\nSources:\n{links}"
    return body


def _group_source_links(
    services: Any, sources: Any, user_id: int | None, lang: str
) -> str:
    """Render up to :data:`GROUP_SOURCE_LINKS` cited messages as HTML lines."""

    if not isinstance(sources, (list, tuple)):
        return ""
    hits: list[Any] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        hits.append(
            SimpleNamespace(
                message=SimpleNamespace(
                    chat_id=source.get("chat_id"),
                    message_id=source.get("message_id"),
                    text=str(source.get("label") or ""),
                    date="",
                )
            )
        )
        if len(hits) >= GROUP_SOURCE_LINKS:
            break
    if not hits:
        return ""
    db = getattr(services, "db", None)
    return _format_hits(
        hits,
        getattr(db, "get_group_username", None),
        tz_name=_reader_timezone(services, user_id),
        lang=lang,
        chat_titles=getattr(db, "get_group_title", None),
    )


async def _send_html(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    *,
    reply_markup: Any = None,
) -> None:
    """Send an HTML body, chunked to Telegram's limit.

    ``_reply`` is deliberately not reused: it sends plain text, and the search
    body is HTML. The keyboard is attached to the last chunk so it stays
    reachable below a long result list.
    """

    chunks = chunk_text(text)
    for position, chunk in enumerate(chunks):
        last = position == len(chunks) - 1
        await context.bot.send_message(
            chat_id=chat_id,
            text=chunk,
            parse_mode="HTML",
            reply_markup=reply_markup if last else None,
        )


def _strip_mention(text: str, services: "BotServices") -> str:
    """Remove the bot mention from ``text`` so it does not pollute the query."""

    username = _bot_username(services)
    if not username:
        return " ".join((text or "").split()).strip()
    cleaned = re.sub(
        rf"@{re.escape(username)}\b", " ", text or "", flags=re.IGNORECASE
    )
    return " ".join(cleaned.split()).strip()


def _digest_period(text: str) -> str | None:
    """Return the period phrase of a natural-language digest request.

    ``"conversation of today"`` and ``"today's summary"`` yield ``"today"``.
    Text that only mentions a period or only mentions a digest noun is not a
    request, so it returns ``None`` and normal routing carries on.
    """

    clean = " ".join((text or "").split())
    if not clean or _DIGEST_PATTERN.search(clean) is None:
        return None
    match = _DIGEST_PERIOD_RE.search(clean)
    return match.group(0) if match is not None else "today"


#: Shortcut ids whose remainder words are forwarded as command arguments.
#: ``summary`` is excluded: the recap window comes from ``RECAP_HOURS``.
_ARGUMENT_SHORTCUTS = frozenset({"search", "ask", "today", "deadlines", "mytasks"})


def _shortcut_engine(action: str) -> Callable[..., Any] | None:
    """Return the command handler serving ``action``, or ``None``.

    The lookup runs at call time so a test (or a future override) that replaces
    the module-level handler is honoured instead of a stale binding.
    """

    if action == "search":
        return cmd_search
    if action == "ask":
        return cmd_ask
    if action == "today":
        return cmd_today
    if action == "deadlines":
        return cmd_assignments
    if action == "summary":
        return cmd_recap
    if action == "mytasks":
        return cmd_mytasks
    return None


async def _run_mention_shortcut(
    shortcut: tuple[str, list[str]],
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Run the command behind a typed mention shortcut.

    The handler is reused unchanged: only ``context.args`` is swapped for the
    words that followed the mention, then restored so no later handler sees a
    mutated context.
    """

    action, words = shortcut
    engine = _shortcut_engine(action)
    if engine is None:  # pragma: no cover - the keyword table and this agree
        return
    arguments = list(words) if action in _ARGUMENT_SHORTCUTS else []
    previous = getattr(context, "args", None)
    context.args = arguments
    try:
        await engine(update, context)
    finally:
        context.args = previous


# ---------------------------------------------------------------------------
# Address detection
# ---------------------------------------------------------------------------


def is_addressed_to_bot(update: Update, settings: Any) -> bool:
    """Return whether a group message explicitly targets the bot.

    Messages sent by bots are never addressed to it. Otherwise the bot is
    addressed when the text contains ``@<bot_username>`` (case-insensitive),
    when a ``MENTION`` entity resolves to that username, or when the message
    replies to one of the bot's own messages. ``/ask`` alone is *not* treated
    as an address; the command handler deals with it separately.

    Args:
        update: The incoming Telegram update.
        settings: Runtime settings providing ``bot_username``.

    Returns:
        ``True`` when the bot should answer, otherwise ``False``.
    """

    message = getattr(update, "effective_message", None)
    if message is None:
        message = getattr(update, "message", None)
    if message is None:
        return False

    sender = getattr(message, "from_user", None)
    if sender is not None and bool(getattr(sender, "is_bot", False)):
        return False

    username = (getattr(settings, "bot_username", "") or "").strip().lstrip("@")
    if not username:
        return False

    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    if f"@{username}".lower() in text.lower():
        return True

    entities: list[Any] = []
    for attribute in ("entities", "caption_entities"):
        entities.extend(getattr(message, attribute, None) or [])
    for entity in entities:
        if getattr(entity, "type", None) != MessageEntity.MENTION:
            continue
        offset = getattr(entity, "offset", 0) or 0
        length = getattr(entity, "length", 0) or 0
        token = text[offset : offset + length].strip().lstrip("@").lower()
        if token == username.lower():
            return True

    reply = getattr(message, "reply_to_message", None)
    if reply is not None:
        replied_sender = getattr(reply, "from_user", None)
        if replied_sender is not None and bool(
            getattr(replied_sender, "is_bot", False)
        ):
            replied_username = (
                getattr(replied_sender, "username", "") or ""
            ).strip().lstrip("@")
            if replied_username and replied_username.lower() == username.lower():
                return True

    return False


# ---------------------------------------------------------------------------
# Command and event handlers
# ---------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/start``: onboard private users, prompt groups for consent."""

    services = _services(context)
    message = getattr(update, "effective_message", None)
    chat = getattr(update, "effective_chat", None)
    chat_id = _chat_id_of(update)
    if chat_id is None:
        return

    if _chat_type(chat) == "private":
        user_id = _sender_id(update)
        if user_id is not None:
            username = (getattr(getattr(update, "effective_user", None), "username", "") or "")
            await services.call(services.db.upsert_user, user_id, username)
        # The reply keyboard is a private-chat affordance and can be switched
        # off with REPLY_KEYBOARD=0; groups never receive one.
        markup = (
            main_menu_keyboard()
            if bool(getattr(services.settings, "reply_keyboard", True))
            else None
        )
        await context.bot.send_message(
            chat_id=chat_id,
            text=WELCOME_TEXT,
            reply_markup=markup,
        )
        return

    # Route through the idempotent registration path so a group that was added
    # while the process was down still gets a row; otherwise Approve and
    # /authorize would refuse forever ("This group is not registered yet").
    title = getattr(chat, "title", "") or ""
    result = await services.call(
        services.groups.on_bot_added, chat_id, title, _sender_id(update) or 0
    )
    group_username = (getattr(chat, "username", "") or "").strip()
    if group_username:
        await services.call(services.db.set_group_username, chat_id, group_username)
    if result.get("status") == "consent_required":
        await context.bot.send_message(
            chat_id=chat_id,
            text=str(result.get("message", "")),
            reply_markup=_approve_keyboard(chat_id),
        )
        return
    await _reply(context, chat_id, READY_TEXT)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/help`` with the command reference."""

    services = _services(context)
    username = _bot_username(services)
    await _reply(context, _chat_id_of(update), HELP_TEXT.format(username=username))


async def on_my_chat_member(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle bot membership changes: request consent when added to a group."""

    services = _services(context)
    member_update = getattr(update, "my_chat_member", None)
    if member_update is None:
        return

    chat = getattr(member_update, "chat", None)
    chat_id = getattr(chat, "id", None)
    if not isinstance(chat_id, int):
        return

    new_member = getattr(member_update, "new_chat_member", None)
    subject = getattr(new_member, "user", None)
    if subject is None or not _is_bot_itself(subject, context, services):
        return

    status = _status(getattr(new_member, "status", ""))
    if status in _REMOVED_STATUSES:
        logger.info("Bot removed from chat %s", chat_id)
        return
    if status not in _ADDED_STATUSES:
        return

    actor = getattr(member_update, "from_user", None)
    actor_id = getattr(actor, "id", 0) or 0
    title = getattr(chat, "title", "") or ""

    result = await services.call(services.groups.on_bot_added, chat_id, title, actor_id)
    group_username = (getattr(chat, "username", "") or "").strip()
    if group_username:
        await services.call(services.db.set_group_username, chat_id, group_username)
    message = str(result.get("message", ""))
    if result.get("status") == "consent_required":
        await context.bot.send_message(
            chat_id=chat_id,
            text=message,
            reply_markup=_approve_keyboard(chat_id),
        )
    else:
        await _reply(context, chat_id, message)


def _is_bot_itself(
    user: Any, context: ContextTypes.DEFAULT_TYPE, services: "BotServices"
) -> bool:
    """Return whether ``user`` is the bot running this handler."""

    bot_id = getattr(context.bot, "id", None)
    if isinstance(bot_id, int) and getattr(user, "id", None) == bot_id:
        return True
    username = (getattr(user, "username", "") or "").strip().lstrip("@").lower()
    expected = _bot_username(services).lower()
    return bool(getattr(user, "is_bot", False) and username and expected == username)


async def on_approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the inline Approve button from the consent prompt."""

    services = _services(context)
    query = getattr(update, "callback_query", None)
    if query is None:
        return

    data = getattr(query, "data", "") or ""
    match = _APPROVE_PARSE_RE.match(data)
    if match is None:
        await query.answer()
        return

    chat_id = int(match.group(1))
    # The callback data is attacker-controlled (a client can send any
    # ``approve:<id>`` payload), so it must never authorize a chat other than
    # the one the button actually lives in. Bind to the effective chat and keep
    # the parsed id only as a fallback when the update carries no chat.
    effective_chat = getattr(update, "effective_chat", None)
    effective_chat_id = getattr(effective_chat, "id", None)
    if isinstance(effective_chat_id, int) and effective_chat_id != chat_id:
        logger.warning(
            "Approve callback chat mismatch: callback data says %s, "
            "effective chat is %s; using the effective chat",
            chat_id,
            effective_chat_id,
        )
        chat_id = effective_chat_id

    actor = getattr(query, "from_user", None)
    actor_id = getattr(actor, "id", 0) or 0

    is_group_admin = await _is_chat_admin(update, context)
    result = await services.call(
        services.groups.on_authorize,
        chat_id,
        actor_id,
        actor_is_group_admin=is_group_admin,
    )
    ok = bool(result.get("ok"))
    message = str(result.get("message", ""))

    await query.answer(text=message, show_alert=not ok)
    try:
        await query.edit_message_text(message)
    except Exception:  # pragma: no cover - best effort; message may be old
        logger.debug("Could not edit consent message in chat %s", chat_id)


async def cmd_authorize(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/authorize`` (admin-only, enforced by GroupConnector)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None:
        return
    is_group_admin = await _is_chat_admin(update, context)
    result = await services.call(
        services.groups.on_authorize,
        chat_id,
        _sender_id(update),
        actor_is_group_admin=is_group_admin,
    )
    await _reply(context, chat_id, str(result.get("message", "")))


async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/revoke`` (admin-only; stored messages are kept)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None:
        return
    is_group_admin = await _is_chat_admin(update, context)
    result = await services.call(
        services.groups.on_revoke,
        chat_id,
        _sender_id(update),
        actor_is_group_admin=is_group_admin,
    )
    if result.get("ok"):
        # Stored rows are kept on revoke (documented behaviour), but the group
        # now has a purge horizon so the archive cannot outlive consent forever.
        policy = ensure_policy(services)
        if policy is not None:
            await services.call(policy.mark_revoked, chat_id)
    await _reply(context, chat_id, str(result.get("message", "")))


async def cmd_purge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/purge``: delete expired content for this group or archive.

    In a group only an administrator may purge, because the action destroys
    shared history. In a private chat the archive belongs to the sender alone,
    but deletion is irreversible, so it is confirmed through an inline button
    instead of running immediately.
    """

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None:
        return
    policy = ensure_policy(services)
    if policy is None:  # pragma: no cover - build_services always provides a db
        await _reply(context, chat_id, PURGE_UNAVAILABLE)
        return

    is_private = _chat_type(getattr(update, "effective_chat", None)) == "private"
    if is_private:
        if user_id is None:
            return
        await context.bot.send_message(
            chat_id=chat_id,
            text=PURGE_CONFIRM_PRIVATE,
            reply_markup=_purge_keyboard(),
        )
        return

    if not await _can_purge(update, context, services):
        await _reply(context, chat_id, PURGE_GROUP_ADMIN_ONLY)
        return

    result = await services.call(policy.purge_group, chat_id)
    await _reply(context, chat_id, _purge_summary(result, policy.retention_days()))


async def on_purge_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the ``purge:me`` / ``purge:cancel`` confirmation buttons."""

    query = getattr(update, "callback_query", None)
    if query is None:
        return
    match = _PURGE_PARSE_RE.match(getattr(query, "data", "") or "")
    if match is None:
        await query.answer()
        return

    action = match.group(1)
    if action == "cancel":
        await query.answer(text=PURGE_CANCELLED)
        try:
            await query.edit_message_text(PURGE_CANCELLED)
        except Exception:  # pragma: no cover - best effort; message may be old
            logger.debug("Could not edit the purge prompt")
        return

    services = _services(context)
    policy = ensure_policy(services)
    user_id = _sender_id(update)
    if policy is None or user_id is None:  # pragma: no cover - defensive
        await query.answer(text=PURGE_UNAVAILABLE, show_alert=True)
        return

    # Only the user who asked may confirm: a leaked callback id must not let
    # someone else wipe an archive they do not own.
    message = getattr(query, "message", None)
    owner_id = _chat_id_of(message)
    if owner_id is not None and owner_id != user_id:
        await query.answer(text=PURGE_NOT_YOURS, show_alert=True)
        return

    result = await services.call(policy.purge_user_archive, user_id)
    summary = _purge_summary(result, None)
    await query.answer(text=PURGE_DONE)
    try:
        await query.edit_message_text(summary)
    except Exception:  # pragma: no cover - best effort; message may be old
        logger.debug("Could not edit the purge result")


async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/ask <question>``: access check, search, cited results."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None:
        return

    query = " ".join(context.args or []).strip()
    if not query:
        await _reply(context, chat_id, USAGE_ASK)
        return

    allowed, reason = await services.call(
        services.access.check_query, _sender_id(update), chat_id
    )
    if not allowed:
        await _reply(context, chat_id, reason)
        return

    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, update),
        parse_mode="HTML",
    ) as pending:
        hits = await services.call(services.search.search, query, chat_id, 10)
        if not hits:
            await pending.set(NO_MATCHES)
            return
        # The results are HTML (escaped excerpts, anchored links), so the
        # placeholder is published with the same parse mode it must edit into.
        await pending.set(
            _search_body(
                services,
                hits,
                query,
                _sender_id(update),
                _thinking_lang(services, update),
                "Top matches for ",
            )
        )


def _local_timezone(tz_name: str) -> ZoneInfo | timezone:
    """Return a tzinfo for ``tz_name``, falling back to UTC when unknown."""

    name = (tz_name or "").strip()
    if not name or name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _parse_message_date(value: Any) -> datetime | None:
    """Parse a Telegram/ISO message date into an aware UTC datetime."""

    moment: datetime | None = None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            moment = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _due_label(due_date: Any, tz_name: str) -> str:
    """Render a stored UTC due date in the configured local timezone."""

    moment = _parse_message_date(due_date)
    if moment is None:
        return str(due_date or "unknown")
    return moment.astimezone(_local_timezone(tz_name)).strftime("%a %d %b %Y %H:%M %Z")


def _deadline_keyboard(assignment_id: int) -> InlineKeyboardMarkup:
    """Build the confirm/edit/dismiss keyboard for one candidate deadline."""

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "\u2705 Confirm", callback_data=f"task:confirm:{int(assignment_id)}"
                ),
                InlineKeyboardButton(
                    "\u270f\ufe0f Edit", callback_data=f"task:edit:{int(assignment_id)}"
                ),
                InlineKeyboardButton(
                    "\u274c Dismiss", callback_data=f"task:dismiss:{int(assignment_id)}"
                ),
            ]
        ]
    )


def _deadline_prompt(row: dict[str, Any], tz_name: str) -> str:
    """Render one candidate deadline prompt (HTML, under Telegram's limit)."""

    title = escape(" ".join(str(row.get("title") or "").split()))[:200] or "(untitled)"
    due = escape(_due_label(row.get("due_date"), tz_name))
    return (
        "\u26a0\ufe0f <b>Possible deadline detected</b>\n"
        f"<b>{title}</b>\n"
        f"Due: {due}\n"
        f"#{row.get('id')} \u2014 confirm, edit or dismiss below."
    )


async def _notify_deadline_candidates(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    chat_id: int,
    stored: Any,
) -> None:
    """Record deadlines from a freshly stored group message and prompt for them.

    Detection runs only for authorized groups and only for messages this call
    actually stored, so a duplicate update produces no rows and no prompt.
    Prompts are further limited to messages Telegram delivered within the last
    :data:`_DEADLINE_PING_WINDOW_SECONDS`; older history is still recorded but
    never pinged, which keeps a backfill from flooding the group.
    """

    assignments = getattr(services, "assignments", None)
    if assignments is None or stored is None:
        return
    if not await services.call(services.access.is_authorized_group, chat_id):
        return

    created = await services.call(assignments.detect_from_message, stored)
    if not created:
        return

    sent_at = _parse_message_date(getattr(stored, "date", None))
    if sent_at is not None:
        age = (datetime.now(timezone.utc) - sent_at).total_seconds()
        if age > _DEADLINE_PING_WINDOW_SECONDS:
            return

    tz_name = getattr(services.settings, "default_timezone", "UTC") or "UTC"
    for row in created:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=_deadline_prompt(row, tz_name),
                parse_mode="HTML",
                reply_markup=_deadline_keyboard(int(row["id"])),
            )
        except Exception:  # pragma: no cover - a prompt is best effort
            logger.debug(
                "Could not send the deadline prompt for assignment %s", row.get("id")
            )


def _alert_text(text: str, limit: int = 200) -> str:
    """Clamp an inline-keyboard alert to Telegram's 200-character limit."""

    clean = " ".join((text or "").split()) or "Done."
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3].rstrip() + "..."


async def on_task_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the confirm/edit/dismiss buttons of a detected deadline."""

    services = _services(context)
    query = getattr(update, "callback_query", None)
    if query is None:
        return

    match = _TASK_PARSE_RE.match(getattr(query, "data", "") or "")
    if match is None:
        await query.answer()
        return

    action = match.group(1)
    assignment_id = int(match.group(2))
    actor_id = _sender_id(update)
    chat_id = _chat_id_of(update)

    if action == "edit":
        await query.answer(
            f"Reply to the original message with the new due date, "
            f"e.g. /remind {assignment_id} or /schedule ...",
            show_alert=True,
        )
        return

    manager = getattr(services, "assignments", None)
    if manager is None:  # pragma: no cover - build_services always wires one
        await query.answer("Deadline tracking is unavailable.", show_alert=True)
        return

    handler = manager.confirm_task if action == "confirm" else manager.dismiss_task
    try:
        ok, message = await services.call(handler, assignment_id, actor_id, chat_id)
    except Exception:  # noqa: BLE001 - a stuck spinner is worse than an alert
        logger.exception(
            "Could not %s assignment #%s", action, assignment_id
        )
        await query.answer(
            "That deadline could not be updated. Please try again later.",
            show_alert=True,
        )
        return
    await query.answer(text=_alert_text(message), show_alert=not ok)

    status = "confirmed \u2705" if action == "confirm" else "dismissed \u274c"
    if not ok:
        return

    original = getattr(query.message, "text", "") or ""
    resolution = f"{status} by user {actor_id or 'unknown'}.\n{message}"
    body = f"{original}\n\n{resolution}"
    if len(body) > CHAT_MESSAGE_LIMIT:
        body = body[: CHAT_MESSAGE_LIMIT - 3].rstrip() + "..."
    try:
        # An empty inline keyboard is what actually removes the old buttons;
        # omitting ``reply_markup`` would keep them.
        await query.edit_message_text(body, reply_markup=InlineKeyboardMarkup([]))
    except Exception:  # pragma: no cover - best effort; message may be old
        logger.debug(
            "Could not edit the deadline prompt for assignment %s", assignment_id
        )


async def on_edited_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Sync a Telegram message edit onto the stored archive.

    Registered with ``filters.UpdateType.EDITED_MESSAGE`` immediately before
    the private handler, so an edit is never mistaken for a new message. Once
    the body is rewritten, the assignment created from that message is
    re-synced so a moved deadline cannot keep its old reminder:

    * a ``candidate`` follows the edit silently, and its confirmation card is
      re-sent (through the same :func:`_deadline_prompt` builder used on first
      detection) only when the due date actually moved;
    * a retracted deadline deletes the candidate and its reminders;
    * a confirmed task is never rewritten here -- the group gets one short
      notice pointing at ``/remind`` and the ✏️ Edit button;
    * an edit of any other message sends nothing and creates nothing.

    Unauthorized groups are a no-op because
    :meth:`~src.message_ingestion.MessageIngestor.apply_edit` refuses them
    without touching storage, and the re-sync only runs after ``changed=True``.
    """

    services = _services(context)
    if getattr(update, "edited_message", None) is None:
        return
    payload = _ingest_payload(update)
    try:
        result = await services.call(services.ingestor.apply_edit, payload)
    except Exception:  # noqa: BLE001 - an edit must never break the update loop
        logger.exception("Could not sync an edited message")
        return
    if not isinstance(result, dict) or not result.get("changed"):
        return

    chat_id = _chat_id_of(update)
    message_id = getattr(getattr(update, "edited_message", None), "message_id", None)
    manager = getattr(services, "assignments", None)
    if chat_id is None or not isinstance(message_id, int) or manager is None:
        return

    try:
        stored = await services.call(services.db.get_message, chat_id, message_id)
        outcome = await services.call(
            manager.resync_from_message,
            chat_id,
            message_id,
            getattr(stored, "text", "") or "",
        )
    except Exception:  # noqa: BLE001 - the archive is already consistent
        logger.exception("Could not re-sync the assignment after an edit")
        return
    if not isinstance(outcome, dict):
        return

    tz_name = getattr(services.settings, "default_timezone", "UTC") or "UTC"
    prompt = outcome.get("prompt")
    if isinstance(prompt, dict):
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=_deadline_prompt(prompt, tz_name),
                parse_mode="HTML",
                reply_markup=_deadline_keyboard(int(prompt["id"])),
            )
        except Exception:  # pragma: no cover - a prompt is best effort
            logger.debug("Could not re-send the deadline prompt after an edit")
        return

    notice = outcome.get("notice")
    if isinstance(notice, str) and notice:
        try:
            await context.bot.send_message(chat_id=chat_id, text=notice)
        except Exception:  # pragma: no cover - a notice is best effort
            logger.debug("Could not send the deadline-change notice")


async def on_group_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ingest every group message, then answer only when explicitly addressed."""

    services = _services(context)
    message = getattr(update, "effective_message", None)
    if message is None:
        return

    chat_id = _chat_id_of(update)
    if chat_id is None:
        return

    # Privacy rule: ingestion itself refuses unauthorized groups, but we always
    # offer the message so an authorized group never misses an update.
    payload = _ingest_payload(update)
    stored = await services.call(services.ingestor.ingest_telegram_message, payload)
    if not bool(getattr(getattr(message, "from_user", None), "is_bot", False)):
        await _notify_deadline_candidates(context, services, chat_id, stored)
        # A post after the source message is the only observable reply signal
        # outside the explicit button; it closes the user's own follow-ups.
        await note_group_activity(update, context)
        # A group post is also the strongest presence signal available, so it
        # is the natural moment to hand over anything urgent that came due.
        sender_id = _sender_id(update)
        if sender_id is not None:
            try:
                await urgent.deliver_pending(services.db, context.bot, sender_id)
            except Exception:  # noqa: BLE001 - delivery never blocks ingestion
                logger.exception("Could not deliver pending urgent messages")

    if not is_addressed_to_bot(update, services.settings):
        return

    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    query = _strip_mention(text, services)
    if not query:
        await _reply(context, chat_id, EMPTY_MENTION)
        return

    allowed, reason = await services.call(
        services.access.check_query, _sender_id(update), chat_id
    )
    if not allowed:
        await _reply(context, chat_id, reason)
        return

    # A shortcut keyword after the mention runs the matching command engine,
    # so ``@bot ask why`` behaves like ``/ask why`` instead of a group search.
    shortcut = inline_mention.parse_shortcut(query)
    if shortcut is not None:
        await _run_mention_shortcut(shortcut, update, context)
        return

    if _is_capability_question(query):
        # A capability question is about the bot, not this group's history.
        await _reply(
            context,
            chat_id,
            _secretary_t(
                _thinking_lang(services, update),
                CAPABILITY_REPLY_GROUP_EN,
                CAPABILITY_REPLY_GROUP_KM,
            ),
        )
        return

    period = _digest_period(query)
    digest = getattr(services, "digest", None)
    if period is not None and digest is not None:
        async with thinking(
            context,
            chat_id,
            enabled=_thinking_enabled(services),
            lang=_thinking_lang(services, update),
        ) as pending:
            result = await services.call(digest.digest, [chat_id], period)
            result = result or {}
            await pending.set(
                _with_uncertainty_note(str(result.get("reply") or ""), result)
            )
        return

    sender_id = _sender_id(update)
    lang = _thinking_lang(services, update)
    chat = getattr(services, "chat", None)

    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=lang,
        parse_mode="HTML",
    ) as pending:
        if chat is None:  # pragma: no cover - build_services always wires it
            # Wiring guard: without the assistant the group keeps the old
            # keyword-search reply, so nothing regresses.
            hits = await services.call(services.search.search, query, chat_id, 10)
            if not hits:
                await pending.set(NO_MATCHES)
                return
            await pending.set(
                _search_body(
                    services, hits, query, sender_id, lang, "Top matches for "
                )
            )
            return

        # The answer is grounded in this one group's stored messages only.
        # ``user_id`` charges the AI quota to the sender; ``requester_id``
        # localizes dates and attributes the usage event.
        result = await services.call(
            chat.answer_group,
            chat_id,
            query,
            requester_id=sender_id or 0,
            user_id=sender_id,
        )
        await pending.set(_group_answer_body(services, result, query, sender_id, lang))


def _digest_query(args: list[str] | None, default: str, tz_name: str) -> str:
    """Return the period query for a digest command.

    Free-form arguments win when they name a period (``/week 2 weeks``);
    otherwise the command's own period is used so the command always answers
    the window it is named after.
    """

    query = " ".join(args or []).strip()
    if not query:
        return default
    return query if parse_period(query, tz_name=tz_name) is not None else default


def _with_uncertainty_note(text: str, result: dict[str, Any]) -> str:
    """Append the shared uncertainty note when the digest reports conflicts."""

    if not result.get("uncertain") or UNCERTAINTY_NOTE in text:
        return text
    return f"{text}\n\n{UNCERTAINTY_NOTE}".strip()


async def _send_digest(
    update: Update, context: ContextTypes.DEFAULT_TYPE, period: str
) -> None:
    """Answer one digest command or request for ``period``."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None:
        return

    allowed, reason = await services.call(
        services.access.check_query, _sender_id(update), chat_id
    )
    if not allowed:
        await _reply(context, chat_id, reason)
        return

    tz_name = getattr(services.settings, "default_timezone", "UTC") or "UTC"
    query = _digest_query(context.args, period, tz_name)

    digest = getattr(services, "digest", None)
    if digest is None and period != "today":  # pragma: no cover - wiring guard
        await _reply(context, chat_id, f"The {period} digest is unavailable.")
        return

    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, update),
    ) as pending:
        if digest is None:  # pragma: no cover - build_services wires one
            result = await services.call(
                services.summarizer.summarize_today, chat_id
            )
            result = result or {}
            text = str(result.get("summary") or "")
            rendered_sources = render_sources(result.get("sources") or [])
            if rendered_sources:
                text = f"{text}\n\nSources:\n{rendered_sources}".strip()
            text = _with_uncertainty_note(text, result)
        else:
            result = await services.call(digest.digest, [chat_id], query)
            result = result or {}
            text = _with_uncertainty_note(str(result.get("reply") or ""), result)
        await pending.set(text)


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/today [period]``: the conversation digest for today."""

    await _send_digest(update, context, "today")


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/week [period]``: the conversation digest for this week."""

    await _send_digest(update, context, "week")


async def cmd_month(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/month [period]``: the conversation digest for this month."""

    await _send_digest(update, context, "month")


# ---------------------------------------------------------------------------
# Private-chat assistant (reply keyboard)
# ---------------------------------------------------------------------------


async def _send_assistant_reply(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, reply: str
) -> None:
    """Send an assistant reply, keeping the keyboard visible."""

    for chunk in chunk_text(reply):
        await context.bot.send_message(
            chat_id=chat_id, text=chunk, reply_markup=main_menu_keyboard()
        )


async def _run_assistant(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    chat_id: int,
    action: str,
    text: str,
) -> None:
    """Run one assistant action in a worker thread and send the reply."""

    services = _services(context)
    assistant = services.assistant
    if assistant is None:  # pragma: no cover - defensive wiring guard
        await _reply(context, chat_id, _menu_hint())
        return

    # Search results carry anchored links and escaped excerpts, so only that
    # action switches the reply to HTML; every other assistant reply stays
    # plain text so a stray ``<`` in user text can never break a message.
    parse_mode = "HTML" if action == PENDING_SEARCH else None

    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, user_id=user_id),
        reply_markup=main_menu_keyboard(),
        parse_mode=parse_mode,
    ) as pending:
        result = await services.call(assistant.dispatch, user_id, action, text)
        reply = str((result or {}).get("reply") or "")
        if not reply:
            reply = _menu_hint()
        await pending.set(reply)


async def _ingest_private_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> Any:
    """Store the user's own private message and return the stored message."""

    services = _services(context)
    payload = _ingest_payload(update)
    return await services.call(
        services.ingestor.ingest_telegram_message,
        payload,
        require_authorization=False,
    )


def _split_button_text(text: str) -> tuple[str, str]:
    """Split a menu label with an inline argument into ``(label, argument)``.

    The keyboard sends the bare label, but a user may also type
    ``⚡ Urgent submit the report tomorrow``. Splitting lets both work.
    """

    clean = " ".join((text or "").split())
    for label in MENU_BUTTONS:
        if clean == label:
            return label, ""
        if clean.lower().startswith(label.lower() + " "):
            return label, clean[len(label) :].strip()
    return "", clean


#: Button label to pending-action key, keeping the handler flat and readable.
_BUTTON_ACTIONS: dict[str, str] = {
    BTN_URGENT: PENDING_URGENT,
    BTN_IMPORTANT: PENDING_IMPORTANT,
    BTN_SEARCH: PENDING_SEARCH,
    BTN_SUMMARY: PENDING_SUMMARY,
    BTN_SCHEDULE: PENDING_SCHEDULE,
}

#: Prompt shown after a button press that needs more detail.
_BUTTON_PROMPTS: dict[str, str] = {
    PENDING_URGENT: (
        "Send the urgent task, ideally with a deadline, for example:\n"
        "submit lab report tomorrow 5pm"
    ),
    PENDING_IMPORTANT: (
        "Send the important task, ideally with a deadline, for example:\n"
        "prepare slides for Friday 9am"
    ),
    PENDING_SEARCH: (
        "What should I look for? Send keywords, a file name or a topic."
    ),
    PENDING_SUMMARY: "Send anything to get the recap, or just press the button.",
    PENDING_SCHEDULE: (
        "Send the task with a deadline, for example:\n"
        "pay tuition 2026-12-10 09:00"
    ),
}

#: Free-form chat has no vision yet, so a photo is answered in words.
PHOTO_UNSUPPORTED_EN = (
    "I can't read images yet — send the text or a document and I'll help."
)
PHOTO_UNSUPPORTED_KM = (
    "ខ្ញុំមិនអាចអានរូបភាពបាននៅឡើយទេ — សូមផ្ញើអត្ថបទ ឬឯកសារ ខ្ញុំនឹងជួយ។"
)

#: Asked instead of an empty question when only a caption/document arrived.
DOCUMENT_QUESTION = "Summarize the attached document."

#: Truthful answer to "can you read files / images?": documents are read
#: (their text is extracted and used as context), images are not.
CAPABILITY_REPLY_EN = (
    "Yes to documents, no to images. Send a file as a document (PDF, Word, "
    "text, and similar) and I'll read its text and answer from it. I can't "
    "read photos or images yet, so send the text or a document instead. I "
    "also answer from your saved messages and tasks — try /search or /ask."
)
CAPABILITY_REPLY_KM = (
    "អាចអានឯកសារបាន ប៉ុន្តែមិនអាចអានរូបភាពបាននៅឡើយទេ។ សូមផ្ញើឯកសារជា "
    "document (PDF, Word, អត្ថបទ និងផ្សេងៗ) ខ្ញុំនឹងអានអត្ថបទរបស់វា និងឆ្លើយ"
    "តាមនោះ។ រូបថត ឬរូបភាពខ្ញុំមិនអាចអានបានទេ សូមផ្ញើអត្ថបទ ឬឯកសារជំនួសវិញ"
    "។ ខ្ញុំក៏ឆ្លើយពីសារធាតុស្ថិតិ និងកិច្ចការរបស់អ្នកផងដែរ — សាកល្បង /search ឬ /ask។"
)

#: Group-scoped capability answer: a group has no private archive or tasks, so
#: it promises only what the group path really does.
CAPABILITY_REPLY_GROUP_EN = (
    "Yes to documents, no to images. A file sent to this group as a document "
    "(PDF, Word, text, and similar) is read — I extract its text and answer "
    "from it. I can't read photos or images yet. I can also search and cite "
    "this group's messages — try /search, /ask, or @me with a question."
)
CAPABILITY_REPLY_GROUP_KM = (
    "អាចអានឯកសារបាន ប៉ុន្តែមិនអាចអានរូបភាពបាននៅឡើយទេ។ ឯកសារដែលផ្ញើមកក្នុងក្រុមនេះជា "
    "document (PDF, Word, អត្ថបទ និងផ្សេងៗ) ខ្ញុំនឹងអានអត្ថបទរបស់វា និងឆ្លើយតាមនោះ។ "
    "រូបថត ឬរូបភាពខ្ញុំមិនអាចអានបានទេ។ ខ្ញុំក៏អាចស្វែងរក និងដកស្រង់សារក្នុងក្រុមនេះបានដែរ "
    "— សាកល្បង /search ឬ /ask។"
)

#: Capability question detection. ``_CAPABILITY_QUESTION_RE`` is applied with
#: ``fullmatch`` to the normalised text (:func:`_capability_key`), so a long
#: task description that merely contains "can you" is left to normal routing.
#: Verbs and things a capability question is made of.
_CAP_VERB = r"(?:read|open|see|view|understand|process|handle|extract|parse)"
_CAP_THING = (
    r"(?:files?|file|docs?|documents?|pdfs?|images?|imgs?|pics?|pictures?|"
    r"photos?|text|audio|voice(?:\s+notes?)?|videos?|spreadsheets?|"
    r"excels?|sheets?|powerpoints?|slides?|links?|urls?)"
)
_CAP_DET = r"(?:a|an|the|any|some|my|this|that|these|those)"
_CAP_OBJECT = (
    rf"(?:{_CAP_DET}\s+)*{_CAP_THING}"
    rf"(?:\s*(?:,|and|or|&|/)\s*(?:{_CAP_DET}\s+)*{_CAP_THING})*"
)
#: Optional politeness tail, e.g. "for me" in "what can you do for me".
_CAP_TAIL = (
    r"(?:\s+(?:for\s+me|for\s+you|please|now|here|exactly|best|at\s+all|too|"
    r"then|right\s+now))?"
)
_CAP_ASK = (
    r"(?:can|could|do|would)\s+(?:you|u)"
    r"(?:\s+(?:also|actually|please|even|really|possibly|still))?"
)
_CAP_GENERAL = r"(?:what\s+)?(?:can|could|do)\s+(?:you|u)\s+do" + _CAP_TAIL
_CAP_ABLE = (
    rf"(?:what\s+)?are\s+you\s+able\s+to\s+(?:do|{_CAP_VERB}(?:\s+{_CAP_OBJECT})?)"
    + _CAP_TAIL
)

#: Khmer capability question: ``តើអ្នកអាចអានឯកសារបានទេ?`` and its variants.
#: Khmer is written without spaces between words, so every boundary is ``\s*``.
_KH_CAPABILITY = (
    r"(?:តើ\s*)?(?:អ្នក\s*)?អាច\s*(?:អាន|មើល|បើក|យល់)\s*"
    r"(?:ឯកសារ|រូបភាព|រូបថត|ហ្វាយ|អត្ថបទ|រូប)"
    r"(?:\s*(?:បាន)?\s*(?:ទេ))?"
    r"|(?:តើ\s*)?អ្នក\s*អាច\s*ធ្វើអ្វី(?:\s*បាន)?"
)

#: Matches a message asking the bot about its own abilities.
_CAPABILITY_QUESTION_RE = re.compile(
    rf"(?:{_CAP_ASK}\s+{_CAP_VERB}\s+{_CAP_OBJECT}{_CAP_TAIL}"
    rf"|what\s+(?:can|could|do)\s+(?:you|u)\s+{_CAP_VERB}(?:\s+{_CAP_OBJECT})?{_CAP_TAIL}"
    rf"|{_CAP_GENERAL}"
    rf"|{_CAP_ABLE}"
    rf"|{_KH_CAPABILITY})",
    re.IGNORECASE | re.VERBOSE,
)

#: Trailing punctuation stripped before a capability match.
_CAPABILITY_TRAILING_RE = re.compile(r"[\s?!.,;:…]+$")


def _capability_key(text: str) -> str:
    """Normalise a private message for :data:`_CAPABILITY_QUESTION_RE`."""

    return _CAPABILITY_TRAILING_RE.sub("", " ".join((text or "").lower().split()))


#: Most leading words tolerated before a capability phrase, e.g.
#: "out of find file what can you do". Bounded so ordinary questions, which
#: do not end in the capability grammar, are never captured by accident.
_CAPABILITY_ASIDE_WORDS = 6


def _is_capability_question(text: str) -> bool:
    """Return whether ``text`` asks the bot about its own abilities.

    A member often leads with a short aside before the real question —
    "Out of find file what can you do" — so the strict
    :data:`_CAPABILITY_QUESTION_RE` is retried against progressively shorter
    suffixes of the message. Every suffix must still *fullmatch* the capability
    grammar, so "what is the deadline for the lab report" stays a normal
    question.
    """

    key = _capability_key(text)
    if not key:
        return False
    if _CAPABILITY_QUESTION_RE.fullmatch(key):
        return True
    words = key.split()
    limit = min(_CAPABILITY_ASIDE_WORDS, len(words) - 1)
    for start in range(1, limit + 1):
        if _CAPABILITY_QUESTION_RE.fullmatch(" ".join(words[start:])):
            return True
    return False


def _free_chat_lang(services: "BotServices", user_id: int, text: str) -> str:
    """Return ``en`` or ``km`` for a free-form reply.

    Khmer script in the question always wins, so a bilingual user who types
    Khmer gets a Khmer answer; otherwise the stored preference and
    ``SECRETARY_LANGUAGE`` decide, exactly like every other private reply.
    """

    if secretary._KH_RE.search(text or ""):
        return "km"
    try:
        return secretary.effective_language(
            services.db, user_id, text, services.settings
        )
    except Exception:  # noqa: BLE001 - the label is cosmetic, never fail on it
        return "en"


async def _free_chat_attachment(
    context: ContextTypes.DEFAULT_TYPE, document: Any
) -> str:
    """Download ``document`` and return its plain text, or ``""`` on failure."""

    try:
        file_id = getattr(document, "file_id", "") or ""
        tg_file = await context.bot.get_file(file_id)
        raw = bytes(await tg_file.download_as_bytearray())
    except Exception:  # noqa: BLE001 - an attachment is optional context
        logger.debug("Could not download a free-form chat document")
        return ""
    name = getattr(document, "file_name", "") or "document.txt"
    try:
        return _extract_text_from_bytes(name, raw)
    except Exception:  # noqa: BLE001 - unreadable bytes carry no context
        logger.debug("Could not extract text from a free-form chat document")
        return ""


def _free_chat_reply(result: Any) -> str:
    """Turn whatever ``services.call`` returned into the text to publish."""

    if isinstance(result, str):
        return result.strip() or _menu_hint()
    if not isinstance(result, dict):
        # ``call_net`` reports a timeout as ``None``.
        return "That took too long — please try again."
    return str(result.get("reply") or "").strip() or _menu_hint()


#: ``Task3``, ``done Task3`` and ``stop Task3`` all close that one task.
_TASK_CLOSE_RE = re.compile(r"^(?:(?:done|stop)\s+)?task\s*(\d+)$", re.IGNORECASE)

#: ``tasks`` lists every open task together with the topic it was opened on.
_TASK_LIST_RE = re.compile(r"^(?:tasks|task\s+list)$", re.IGNORECASE)

TASK_LIST_HEADER_EN = "Open tasks:"
TASK_LIST_HEADER_KM = "កិច្ចការដែលកំពុងបើក៖"
TASK_LIST_EMPTY_EN = "No task is open yet. Send me anything to start Task1."
TASK_LIST_EMPTY_KM = "មិនទាន់មានកិច្ចការបើកទេ។ សូមផ្ញើអ្វីមួយដើម្បីចាប់ផ្តើម Task1។"
TASK_ASK_CHOICE_EN = "Which task is this about?"
TASK_ASK_CHOICE_KM = "តើនេះអំពីកិច្ចការមួយណា?"
TASK_NEW_EN = "✚ New task"
TASK_NEW_KM = "✚ កិច្ចការថ្មី"
TASK_CLOSED_EN = "Closed {label}. Send a new message to start another task."
TASK_CLOSED_KM = "បានបិទ {label}។ សូមផ្ញើសារថ្មីដើម្បីចាប់ផ្តើមកិច្ចការផ្សេង។"
TASK_UNKNOWN_EN = "There is no open {label}."
TASK_UNKNOWN_KM = "មិនមាន {label} ដែលកំពុងបើកទេ។"
TASK_CAP_EN = "You already keep {count} tasks open:"
TASK_CAP_KM = "អ្នកកំពុងមានកិច្ចការបើក {count} រួចហើយ៖"
TASK_CAP_HINT_EN = "Close one with “done TaskN”, then send this message again."
TASK_CAP_HINT_KM = "សូមបិទមួយដោយ «done TaskN» រួចផ្ញើសារនេះម្តងទៀត។"
TASK_EXPIRED_EN = "That choice expired. Send the message again."
TASK_EXPIRED_KM = "ជម្រើសនោះផុតកំណត់ហើយ។ សូមផ្ញើសារនេះម្តងទៀត។"
TASK_UNAVAILABLE_EN = "Task routing is unavailable."
TASK_UNAVAILABLE_KM = "ការបែងចែកកិច្ចការមិនអាចប្រើបានទេ។"

#: Telegram caps inline button text at 64 characters, so a topic is clipped.
_TASK_BUTTON_LIMIT = 60


def _task_rows(tasks: Iterable[Any]) -> list[str]:
    """Return one ``TaskN: topic`` line per open task."""

    return [f"{task.label}: {task.topic}" for task in tasks]


def _task_list_text(tasks: list[Any], lang: str) -> str:
    """Return the ``tasks`` listing, or the "nothing open" sentence."""

    if not tasks:
        return _secretary_t(lang, TASK_LIST_EMPTY_EN, TASK_LIST_EMPTY_KM)
    header = _secretary_t(lang, TASK_LIST_HEADER_EN, TASK_LIST_HEADER_KM)
    return "\n".join([header, *_task_rows(tasks)])


def _task_cap_text(tasks: list[Any], lang: str, limit: int) -> str:
    """Return the refusal shown when the open-task cap is already reached."""

    lines = [
        _secretary_t(lang, TASK_CAP_EN, TASK_CAP_KM).format(
            count=len(tasks) or limit
        ),
        *_task_rows(tasks),
        _secretary_t(lang, TASK_CAP_HINT_EN, TASK_CAP_HINT_KM),
    ]
    return "\n".join(lines)


def _task_choice_markup(tasks: list[Any], lang: str) -> InlineKeyboardMarkup:
    """Return the inline buttons that let the user pick the intended task.

    ``✚ New task`` comes first so a prompt that belongs to no open thread can
    always start a fresh one; the open tasks follow, newest first.
    """

    rows = [
        [
            InlineKeyboardButton(
                _secretary_t(lang, TASK_NEW_EN, TASK_NEW_KM),
                callback_data="task:attach:0",
            )
        ]
    ]
    rows.extend(
        [
            InlineKeyboardButton(
                f"{task.label}: {task.topic}"[:_TASK_BUTTON_LIMIT],
                callback_data=f"task:attach:{task.id}",
            )
        ]
        for task in tasks
    )
    return InlineKeyboardMarkup(rows)


async def _answer_in_task(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    text: str,
    message: Any,
    task: Any,
) -> None:
    """Answer one prompt inside ``task`` using only that task's own history.

    Every reply carries the ``[TaskN] `` header -- the opening answer too -- so
    a user with several open threads can always tell which one spoke.
    """

    manager = getattr(services, "tasks", None)
    chat = getattr(services, "chat", None)
    if manager is None or chat is None:  # pragma: no cover - wired by build
        await _send_assistant_reply(context, chat_id, _menu_hint())
        return

    lang = _free_chat_lang(services, user_id, text)
    attachment = ""
    document = getattr(message, "document", None)
    if document is not None:
        attachment = await _free_chat_attachment(context, document)

    question = (text or "").strip() or DOCUMENT_QUESTION
    # Snapshot before recording the new turn: the current question travels as
    # ``question`` and must not be replayed twice.
    history = list(task.history) or None
    await manager.record(task, "user", question)
    extra = {"history": history} if history else {}

    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=lang,
        reply_markup=main_menu_keyboard(),
    ) as live:
        result = await services.call(
            chat.answer,
            user_id,
            question,
            attachment_text=attachment,
            user_id=user_id,
            **extra,
        )
        reply = _free_chat_reply(result)
        await live.set(f"[{task.label}] {reply}")
        await manager.record(task, "assistant", reply)
        await manager.remember_message(task, live.message_id)


async def _run_task_message(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    text: str,
    message: Any,
) -> bool:
    """Route one private follow-up to the task it belongs to.

    Returns:
        True when this function owned the message (a task command, an answer
        inside a task, or the "which task?" question). False when the message
        carries no routing information -- a photo, say -- and must fall
        through to the plain free-chat answer.
    """

    manager = getattr(services, "tasks", None)
    settings = getattr(services, "settings", None)
    if manager is None or not text:
        return False
    if not bool(getattr(settings, "task_manager_enabled", True)):
        return False
    if getattr(message, "photo", None):
        # No vision yet; the photo refusal belongs to the plain chat path.
        return False

    lang = _free_chat_lang(services, user_id, text)

    close = _TASK_CLOSE_RE.match(text)
    if close is not None:
        label = f"Task{int(close.group(1))}"
        closed = await manager.close(user_id, int(close.group(1)))
        if closed:
            en, km = TASK_CLOSED_EN.format(label=label), TASK_CLOSED_KM.format(
                label=label
            )
        else:
            en, km = TASK_UNKNOWN_EN.format(label=label), TASK_UNKNOWN_KM.format(
                label=label
            )
        await _send_assistant_reply(context, chat_id, _secretary_t(lang, en, km))
        return True

    if _TASK_LIST_RE.match(text):
        tasks = await manager.list_open(user_id)
        await _send_assistant_reply(context, chat_id, _task_list_text(tasks, lang))
        return True

    # Only the answer path below needs the chat service; commands do not.
    if getattr(services, "chat", None) is None:
        return False
    # Commands above are explicit, so they work regardless of the free-chat
    # switch; plain follow-ups are not: with ``CHAT_FREE_TEXT=0`` the old menu
    # hint stays reachable by falling through here.
    if not bool(getattr(settings, "chat_free_text", True)):
        return False

    reply_to = getattr(getattr(message, "reply_to_message", None), "message_id", None)
    route = await manager.route(user_id, text, reply_to)
    if route.task is not None:
        await _answer_in_task(
            context, services, user_id, chat_id, text, message, route.task
        )
        return True
    if route.needs_choice:
        # Never guess between threads: stash the prompt and let the user pick.
        await manager.pending(user_id, text)
        await context.bot.send_message(
            chat_id=chat_id,
            text=_secretary_t(lang, TASK_ASK_CHOICE_EN, TASK_ASK_CHOICE_KM),
            reply_markup=_task_choice_markup(list(route.candidates), lang),
        )
        return True

    task = await manager.open_task(user_id, text)
    if task is None:
        tasks = await manager.list_open(user_id)
        limit = int(getattr(manager, "max_open", 0) or 0)
        await _send_assistant_reply(
            context, chat_id, _task_cap_text(tasks, lang, limit)
        )
        return True
    await _answer_in_task(context, services, user_id, chat_id, text, message, task)
    return True


async def on_task_attach(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Attach the pending prompt to the task chosen with an inline button."""

    services = _services(context)
    query = getattr(update, "callback_query", None)
    if query is None:
        return

    match = _TASK_ATTACH_PARSE_RE.match(getattr(query, "data", "") or "")
    if match is None:
        await query.answer()
        return

    manager = getattr(services, "tasks", None)
    user_id = _sender_id(update)
    chat_id = _chat_id_of(update)
    if manager is None or user_id is None or chat_id is None:
        await query.answer(
            _secretary_t("en", TASK_UNAVAILABLE_EN, TASK_UNAVAILABLE_KM),
            show_alert=True,
        )
        return

    task_id = int(match.group(1))
    prompt = await manager.take_pending(user_id)
    await query.answer()
    if prompt is None:
        await _send_assistant_reply(
            context, chat_id, _secretary_t("en", TASK_EXPIRED_EN, TASK_EXPIRED_KM)
        )
        return

    lang = _free_chat_lang(services, user_id, prompt)
    if task_id <= 0:
        task = await manager.open_task(user_id, prompt)
        if task is None:
            tasks = await manager.list_open(user_id)
            limit = int(getattr(manager, "max_open", 0) or 0)
            await _send_assistant_reply(
                context, chat_id, _task_cap_text(tasks, lang, limit)
            )
            return
        await _answer_in_task(
            context, services, user_id, chat_id, prompt, None, task
        )
        return

    task = await manager.find(user_id, task_id)
    if task is None:
        label = f"Task{task_id}"
        await _send_assistant_reply(
            context,
            chat_id,
            _secretary_t(
                lang,
                TASK_UNKNOWN_EN.format(label=label),
                TASK_UNKNOWN_KM.format(label=label),
            ),
        )
        return
    await _answer_in_task(context, services, user_id, chat_id, prompt, None, task)


async def _run_free_chat(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    text: str,
    message: Any,
) -> None:
    """Answer an unrecognised private message from the user's own archive.

    Scope is the private archive only: ``chat_id == user_id``, so the answer
    can never quote a group. A photo is refused in words (no vision yet), a
    document is downloaded and its text forwarded as extra context, and the
    model call runs through :meth:`BotServices.call` so the daily quota and the
    AI timeout apply.
    """

    lang = _free_chat_lang(services, user_id, text)
    chat = getattr(services, "chat", None)
    if chat is None:  # pragma: no cover - build_services always wires it
        await _send_assistant_reply(context, chat_id, _menu_hint())
        return

    if getattr(message, "photo", None):
        await _send_assistant_reply(
            context,
            chat_id,
            _secretary_t(lang, PHOTO_UNSUPPORTED_EN, PHOTO_UNSUPPORTED_KM),
        )
        return

    attachment = ""
    document = getattr(message, "document", None)
    if document is not None:
        attachment = await _free_chat_attachment(context, document)

    question = (text or "").strip() or DOCUMENT_QUESTION
    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=lang,
        reply_markup=main_menu_keyboard(),
    ) as live:
        result = await services.call(
            chat.answer,
            user_id,
            question,
            attachment_text=attachment,
            user_id=user_id,
        )
        # ``services.call`` charges the quota to ``user_id`` and bounds the
        # call with ``ai_timeout_seconds``; the first positional carries the
        # archive owner, so no duplicate keyword is passed to ``answer``.
        await live.set(_free_chat_reply(result))


async def on_private_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle every private text, caption and media message.

    The flow is: ingest the message into the user's own archive, then route it
    to the assistant. Buttons pressed from the keyboard arrive as plain text,
    so a label either acts immediately (when it carries an inline argument) or
    records a pending action and asks for the detail.
    """

    services = _services(context)
    message = getattr(update, "effective_message", None)
    if message is None:
        message = getattr(update, "message", None)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return

    stored = await _ingest_private_message(update, context)

    text = getattr(message, "text", None)
    if text is None:
        text = getattr(message, "caption", None)
    text = (text or "").strip()
    has_media = _message_media(message) is not None

    bot_data = getattr(context, "bot_data", None)
    if bot_data is None:  # pragma: no cover - context always provides bot_data
        bot_data = {}

    label, argument = _split_button_text(text)
    if label:
        action = _BUTTON_ACTIONS[label]
        if argument:
            await _run_assistant(context, user_id, chat_id, action, argument)
            return
        if action == PENDING_SUMMARY:
            # A recap needs no extra detail, so the button acts on its own.
            await _run_assistant(context, user_id, chat_id, action, "")
            return
        set_pending(bot_data, user_id, action)
        await _send_assistant_reply(context, chat_id, _BUTTON_PROMPTS[action])
        return

    pending = pop_pending(bot_data, user_id)
    if pending:
        if not text and not has_media:
            await _send_assistant_reply(
                context, chat_id, _BUTTON_PROMPTS.get(pending, _menu_hint())
            )
            return
        await _run_assistant(context, user_id, chat_id, pending, text)
        return

    if not text and has_media:
        kind = getattr(stored, "media_type", "") or "media"
        await _send_assistant_reply(
            context,
            chat_id,
            f"Saved this {kind} to your archive. Use 🔎 Search to find it later.",
        )
        return

    if not text:
        await _send_assistant_reply(context, chat_id, _menu_hint())
        return

    period = _digest_period(text)
    digest = getattr(services, "digest", None)
    if period is not None and digest is not None:
        # The private archive lives under the user's own chat id.
        async with thinking(
            context,
            chat_id,
            enabled=_thinking_enabled(services),
            lang=_thinking_lang(services, update),
            reply_markup=main_menu_keyboard(),
        ) as live:
            result = await services.call(digest.digest, [chat_id], period)
            result = result or {}
            await live.set(
                _with_uncertainty_note(str(result.get("reply") or ""), result)
            )
        return

    # An open thread owns its follow-ups, including questions: "when is the
    # lab report due" belongs to the thread it started, not to archive search.
    tasks = getattr(services, "tasks", None)
    if (
        tasks is not None
        and bool(getattr(services.settings, "task_manager_enabled", True))
        and await tasks.list_open(user_id)
    ):
        if await _run_task_message(
            context, services, user_id, chat_id, text, message
        ):
            return

    if _is_capability_question(text):
        # "Can you read a PDF?" is about the bot itself, not about the archive.
        await _send_assistant_reply(
            context,
            chat_id,
            _secretary_t(
                _free_chat_lang(services, user_id, text),
                CAPABILITY_REPLY_EN,
                CAPABILITY_REPLY_KM,
            ),
        )
        return

    lowered = text.lower()
    if text.endswith("?") or lowered.split()[0] in {
        "ask",
        "what",
        "when",
        "where",
        "who",
        "why",
        "how",
        "which",
    }:
        await _run_assistant(context, user_id, chat_id, PENDING_SEARCH, text)
        return

    if services.assistant is not None:
        try:
            has_deadline = await services.call(
                services.assistant._parse_deadline, text, None
            )
        except Exception:  # noqa: BLE001 - routing must never fail a message
            has_deadline = None
        if has_deadline is not None:
            await _run_assistant(context, user_id, chat_id, PENDING_SCHEDULE, text)
            return

    if bool(getattr(services.settings, "chat_free_text", True)):
        if await _run_task_message(
            context, services, user_id, chat_id, text, message
        ):
            return
        await _run_free_chat(context, services, user_id, chat_id, text, message)
        return

    await _send_assistant_reply(context, chat_id, _menu_hint())


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the assistant keyboard with a short usage hint."""

    chat_id = _chat_id_of(update)
    if chat_id is None:
        return
    await context.bot.send_message(
        chat_id=chat_id,
        text=_menu_hint(),
        reply_markup=main_menu_keyboard(),
    )


async def cmd_important(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/important <task>``: store the task without escalation."""

    await _assistant_command(update, context, PENDING_IMPORTANT)


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/search <query>``: find stored messages, photos and files."""

    await _assistant_command(update, context, PENDING_SEARCH)


async def cmd_recap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/recap``: summarize the recent window and open tasks."""

    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    services = _services(context)
    if services.assistant is None:  # pragma: no cover - defensive wiring guard
        await _reply(context, chat_id, _menu_hint())
        return
    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, update),
        reply_markup=main_menu_keyboard(),
    ) as pending:
        result = await services.call(services.assistant.recap, user_id)
        await pending.set(str((result or {}).get("reply") or _menu_hint()))


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/schedule <task with deadline>``."""

    await _assistant_command(update, context, PENDING_SCHEDULE)


async def cmd_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/tasks``: list open tasks ordered by urgency.

    When the multi-task manager is on, the open private-chat threads are
    appended, so ``/tasks`` shows both kinds of task in one place.
    """

    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    services = _services(context)
    if services.assistant is None:  # pragma: no cover - defensive wiring guard
        await _reply(context, chat_id, _menu_hint())
        return
    result = await services.call(services.assistant.list_schedule, user_id)
    reply = str((result or {}).get("reply") or _menu_hint())
    manager = getattr(services, "tasks", None)
    if manager is not None and bool(
        getattr(services.settings, "task_manager_enabled", True)
    ):
        threads = await manager.list_open(user_id)
        if threads:
            lang = _free_chat_lang(services, user_id, "")
            reply = f"{reply}\n\n{_task_list_text(threads, lang)}"
    await _send_assistant_reply(context, chat_id, reply)


#: Words that turn ``/urgent`` into the recipient's own preference command.
_URGENT_PREF_ARGS = frozenset({"on", "off", "status"})

#: Accepted aliases for the recipient-side mute commands.
_URGENT_PREF_ALIASES = {"enable": "on", "mute": "off", "unmute": "on"}

#: Keyboard labels and normalized ``/command`` text resolve to these handlers.
#: The mapping is by name, not by object, so a monkeypatched handler is used.
_LABEL_HANDLERS: dict[str, str] = {
    "ask": "cmd_ask",
    "urgent": "cmd_urgent",
    "important": "cmd_important",
    "search": "cmd_search",
    "recap": "cmd_recap",
    "schedule": "cmd_schedule",
    "mytasks": "cmd_mytasks",
}


async def _run_keyboard_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE, command: str
) -> bool:
    """Run the handler behind a keyboard label or normalized command.

    Returns ``True`` when the command was handled here. An unknown command —
    including ``/ask@otherbot …``, which is deliberately *not* rewritten —
    returns ``False`` so the message continues down the normal private path.
    """

    body = str(command or "").strip().lstrip("/")
    word, _, rest = body.partition(" ")
    handler = globals().get(_LABEL_HANDLERS.get(word.lower(), ""), None)
    if not callable(handler):
        return False
    context.args = rest.split() if rest.strip() else []
    await handler(update, context)
    return True


def _urgent_action_rows(
    lang: str, *, offer_call: bool, delivery_id: int = 0
) -> list[list[InlineKeyboardButton]]:
    """Return the card rows for a delivery id, call button optional.

    ``URGENT_REQUIRE_VERIFIED`` only decides whether the call button is
    offered; the call itself always re-checks that the recipient's number is
    verified, so a visible button can never dial an unverified number.
    """

    rows: list[list[InlineKeyboardButton]] = []
    if offer_call:
        rows.append(
            [
                InlineKeyboardButton(
                    "📞 Call now", callback_data=f"urgent:call:{delivery_id}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "⏰ Schedule", callback_data=f"urgent:sched:{delivery_id}"
            ),
            InlineKeyboardButton(
                "✉️ Send as message", callback_data=f"urgent:send:{delivery_id}"
            ),
        ]
    )
    return rows


def _urgent_card(
    services: "BotServices",
    delivery_id: int,
    recipient_id: int,
    recipient_display: str,
    body: str,
    lang: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render the sender-facing card: availability, body and the buttons."""

    availability = urgent.availability_text(
        services.db, recipient_id, lang=lang
    )
    verified = bool(urgent.verified_phone(services.db, recipient_id))
    offer_call = verified or bool(
        getattr(services.settings, "urgent_require_verified", True)
    )
    lines = [
        f"⚡ Urgent to {recipient_display}",
        availability,
        f"Message: {_excerpt(body, 240)}",
    ]
    if not verified and offer_call:
        lines.append(
            "📞 Call now will ask them to enable calls first "
            "(/callme then /verify)."
        )
    keyboard = InlineKeyboardMarkup(
        _urgent_action_rows(lang, offer_call=offer_call, delivery_id=delivery_id)
    )
    return "\n".join(lines), keyboard


async def cmd_urgent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/urgent``.

    Two shapes share the command:

    * ``/urgent @name <text>`` raises an urgent message to another person and
      answers with their availability plus the call/schedule/send buttons;
    * ``/urgent on|off|status`` is the **recipient's** mute switch, so the same
      command never has to be remembered twice.

    Without an addressee the command keeps its original meaning and triages a
    task of the caller's own, which is also what the ``⚡ Urgent`` keyboard
    label produces.
    """

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return

    args = [str(item) for item in (context.args or [])]
    first = args[0].strip().lower() if args else ""
    if first in _URGENT_PREF_ARGS or first in _URGENT_PREF_ALIASES:
        if await _refuse_unless_private(update, context, chat_id):
            return
        await _urgent_prefs_reply(services, context, chat_id, user_id, first)
        return

    text = " ".join(args).strip()
    recipient, body = urgent.parse_urgent(text)
    if recipient is None:
        # ``/urgent task <text>`` disambiguates the rare case of a task that
        # starts with a person's name; everything else stays byte-for-byte the
        # legacy triage.
        if text.lower().startswith("task "):
            context.args = text[len("task ") :].split()
        await _assistant_command(update, context, PENDING_URGENT)
        return

    # Availability and mute state belong to the recipient, so the message never
    # runs in a shared chat where everyone would read them.
    if await _refuse_unless_private(update, context, chat_id):
        return
    await _raise_urgent(services, context, chat_id, user_id, recipient, body, text)


async def _raise_urgent(
    services: "BotServices",
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    recipient: str,
    body: str,
    text: str,
) -> None:
    """Validate and queue one person-to-person urgent message."""

    lang = secretary.effective_language(services.db, user_id, text, services.settings)
    if not body:
        await _send_with_keyboard(
            context,
            chat_id,
            _urgent_t(
                lang,
                f"What should I tell {recipient}?",
                f"តើខ្ញុំគួរប្រាប់ {recipient} អ្វី?",
            ),
        )
        return

    resolved = urgent.resolve_recipient(services.db, recipient)
    if resolved is None:
        raw = recipient.lstrip("@")
        await _send_with_keyboard(
            context,
            chat_id,
            _urgent_t(
                lang,
                f"I don't know {recipient} yet. Ask them to press /start "
                "in a private chat with me, then try again — or ✉️ send it "
                f"as a normal message mentioning @{raw}, which Telegram links.",
                f"ខ្ញុំមិនទាន់ស្គាល់ {recipient} ទេ។ សូមឱ្យពួកគេចុច /start "
                "ក្នុងជជែកឯកជនជាមួយខ្ញុំ រួចព្យាយាមម្តងទៀត — ឬ ✉️ ផ្ញើសារធម្មតា "
                f"ដោយលើកឡើង @{raw} ដែល Telegram នឹងភ្ជាប់។",
            ),
        )
        return
    if resolved["user_id"] == user_id:
        await _send_with_keyboard(
            context,
            chat_id,
            _urgent_t(
                lang,
                "That is you. Use ⚡ Urgent on the keyboard to save a task "
                "for yourself.",
                "នោះជាអ្នក។ ប្រើ ⚡ Urgent លើក្តារចុច ដើម្បីរក្សាទុកកិច្ចការ "
                "សម្រាប់ខ្លួនអ្នក។",
            ),
        )
        return

    recent = urgent.sends_last_hour(services.db, user_id)
    if recent >= urgent.URGENT_RATE_PER_HOUR:
        await _send_with_keyboard(
            context,
            chat_id,
            _urgent_t(
                lang,
                f"Urgent limit reached: {urgent.URGENT_RATE_PER_HOUR} per hour. "
                "Try again later, or send a normal message.",
                f"ដល់កំណត់សារបន្ទាន់៖ {urgent.URGENT_RATE_PER_HOUR} ក្នុងមួយម៉ោង។ "
                "សូមព្យាយាមពេលក្រោយ ឬផ្ញើសារធម្មតា។",
            ),
        )
        return

    recipient_username = str(resolved.get("username") or "").lstrip("@")
    delivery_id = urgent.create_delivery(
        services.db,
        user_id,
        int(resolved["user_id"]),
        recipient_username,
        body,
    )
    display = f"@{recipient_username}" if recipient_username else recipient
    card, keyboard = _urgent_card(
        services, delivery_id, int(resolved["user_id"]), display, body, lang
    )
    await _send_with_keyboard(context, chat_id, card, keyboard)


async def _urgent_prefs_reply(
    services: "BotServices",
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    choice: str,
) -> None:
    """Apply ``/urgent on|off|status`` for the person who sent it."""

    choice = _URGENT_PREF_ALIASES.get(choice, choice)
    if choice == "status":
        muted = urgent.is_muted(services.db, user_id)
        body = (
            "Urgent calls are muted. /urgent on to turn them back on."
            if muted
            else "Urgent calls are on. /urgent off to mute non-critical pings."
        )
        await _send_with_keyboard(context, chat_id, body)
        return
    muted = urgent.set_muted(services.db, user_id, choice == "off")
    await _send_with_keyboard(
        context,
        chat_id,
        "Urgent calls muted. Scheduled messages still arrive; send /urgent on "
        "to allow calls again."
        if muted
        else "Urgent calls are on again.",
    )


async def cmd_urgent_prefs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/urgent on|off|status`` as the recipient's mute switch."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    args = [str(item) for item in (context.args or [])]
    first = args[0].strip().lower() if args else "status"
    await _urgent_prefs_reply(services, context, chat_id, user_id, first)


async def on_urgent_action(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle the call, schedule, send and snooze buttons on an urgent card."""

    query = getattr(update, "callback_query", None)
    if query is None:
        return
    data = str(getattr(query, "data", "") or "")
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "urgent":
        await query.answer()
        return
    action, raw_id = parts[1], parts[2]
    try:
        delivery_id = int(raw_id)
    except ValueError:
        await query.answer()
        return

    services = _services(context)
    actor = getattr(getattr(query, "from_user", None), "id", None)
    row = urgent.get_delivery(services.db, delivery_id)
    if row is None:
        await query.answer("That urgent message is gone.", show_alert=True)
        return

    sender_id = int(row.get("sender_id") or 0)
    recipient_id = int(row.get("recipient_id") or 0)
    lang = secretary.effective_language(
        services.db, sender_id or None, str(row.get("text") or ""), services.settings
    )

    if action == "snooze":
        if actor != recipient_id:
            await query.answer("Only the recipient can snooze this.", show_alert=True)
            return
        urgent.snooze_delivery(services.db, delivery_id)
        await query.answer("Snoozed for an hour ⏰")
        return

    if actor != sender_id:
        await query.answer("This urgent message is not yours.", show_alert=True)
        return

    if action == "call":
        await _urgent_call(services, context, query, row, lang)
        return
    if action == "sched":
        urgent.schedule_delivery(services.db, delivery_id)
        await query.answer("Scheduled — I will deliver it when they are next active.")
        await _send_with_keyboard(
            context,
            int(getattr(getattr(query, "message", None), "chat_id", 0) or row["sender_id"]),
            "⏰ Scheduled. I will deliver it the next time they are active.",
        )
        return
    if action == "send":
        sent_ok = await urgent.send_delivery(services.db, context.bot, row)
        if not sent_ok:
            await query.answer("Could not send — try again.", show_alert=True)
            return
        urgent.set_delivery_state(services.db, delivery_id, "sent")
        await query.answer("Sent ✉️")
        await _send_with_keyboard(
            context,
            sender_id,
            "✉️ Sent as a private message flagged ⚡Urgent.",
        )
        return
    await query.answer()


async def _urgent_call(
    services: "BotServices",
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    row: dict[str, Any],
    lang: str,
) -> None:
    """Place a guarded call for one urgent card and report the outcome."""

    recipient_id = int(row.get("recipient_id") or 0)
    sender_id = int(row.get("sender_id") or 0)
    label = urgent.recipient_label(services.db, sender_id)
    result = await services.call(
        urgent.place_urgent_call,
        services.db,
        services.calls,
        services.settings,
        recipient_id,
        label,
        str(row.get("text") or ""),
    )
    state = str((result or {}).get("state") or "failed")
    recipient_name = urgent.recipient_label(services.db, recipient_id)

    if state == "called":
        urgent.set_delivery_state(services.db, int(row["id"]), "called")
        phone = urgent.masked_phone((result or {}).get("phone"))
        await query.answer(f"Calling {recipient_name} 📞")
        await _send_with_keyboard(
            context,
            sender_id,
            f"📞 Calling {recipient_name}"
            + (f" ({phone})" if phone else "")
            + ". They hear your urgent message.",
        )
        return

    refusal = urgent.call_refusal(state, recipient_name, services.settings, lang)
    await query.answer(refusal, show_alert=True)
    await _send_with_keyboard(context, sender_id, refusal)


def _urgent_t(lang: str, en: str, km: str) -> str:
    """Pick the Khmer or English wording for one urgent reply."""

    return km if lang == "km" else en


async def _send_with_keyboard(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    markup: Any = None,
) -> None:
    """Send ``text`` in chunks, keeping the reply keyboard unless replaced."""

    for chunk in chunk_text(text):
        await context.bot.send_message(
            chat_id=chat_id,
            text=chunk,
            reply_markup=markup if markup is not None else main_menu_keyboard(),
        )


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/done <id>``: mark one of the user's tasks as done."""

    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    args = " ".join(context.args or []).strip()
    services = _services(context)
    manager = getattr(services, "tasks", None)
    thread = _TASK_CLOSE_RE.match(args)
    if thread is not None and manager is not None:
        # ``/done Task1`` closes an open private-chat thread, not a deadline.
        task_id = int(thread.group(1))
        label = f"Task{task_id}"
        lang = _free_chat_lang(services, user_id, "")
        if await manager.close(user_id, task_id):
            en = TASK_CLOSED_EN.format(label=label)
            km = TASK_CLOSED_KM.format(label=label)
        else:
            en = TASK_UNKNOWN_EN.format(label=label)
            km = TASK_UNKNOWN_KM.format(label=label)
        await _send_assistant_reply(context, chat_id, _secretary_t(lang, en, km))
        return
    if services.assistant is None:  # pragma: no cover - defensive wiring guard
        await _reply(context, chat_id, _menu_hint())
        return
    try:
        task_id = int(args)
    except (TypeError, ValueError):
        await _reply(context, chat_id, "Usage: /done <task id>")
        return
    result = await services.call(services.assistant.complete_task, user_id, task_id)
    await _send_assistant_reply(
        context, chat_id, str((result or {}).get("reply") or _menu_hint())
    )


async def _assistant_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE, action: str
) -> None:
    """Shared body for commands that forward ``context.args`` to the assistant."""

    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await _send_assistant_reply(
            context, chat_id, _BUTTON_PROMPTS.get(action, _menu_hint())
        )
        return
    await _run_assistant(context, user_id, chat_id, action, text)


async def reminder_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send every reminder that came due since the previous tick.

    Registered as a repeating job when the application has a job queue. The
    handler is safe to call directly: with no services or no due reminders it
    simply does nothing.
    """

    services = getattr(context, "bot_data", {}).get("services")
    if services is None or getattr(services, "assistant", None) is None:
        return

    assistant = services.assistant
    try:
        # Nothing is flagged sent yet: a reminder is only retired once Telegram
        # accepted the whole message, so a send failure stays retryable.
        notifications = await services.call(assistant.tick, mark=False)
    except Exception:  # noqa: BLE001 - the loop must survive a bad tick
        logger.exception("Reminder tick failed")
        return

    delivered: list[int] = []
    for notification in notifications or []:
        chat_id = notification.get("chat_id")
        text = str(notification.get("text") or "")
        if not chat_id or not text:
            continue
        sent_ok = True
        for chunk in chunk_text(text):
            try:
                await context.bot.send_message(chat_id=chat_id, text=chunk)
            except Exception:  # pragma: no cover - the user may block the bot
                sent_ok = False
                logger.debug("Could not deliver a reminder to chat %s", chat_id)
                break
        if sent_ok:
            try:
                delivered.append(int(notification.get("reminder_id") or 0))
            except (TypeError, ValueError):
                continue

    if delivered:
        try:
            await services.call(assistant.mark_delivered, delivered)
        except Exception:  # noqa: BLE001 - a retry next tick is acceptable
            logger.exception("Could not mark %d reminders as delivered", len(delivered))
    record_tick()


def _format_assignments(
    rows: Iterable[dict[str, Any]],
    username_lookup: Callable[[int], str] | None = None,
) -> str:
    """Render assignment rows as numbered lines with status and source link.

    Args:
        rows: Assignment rows with ``source_chat_id``/``source_message_id``.
        username_lookup: Optional ``chat_id -> str`` callable resolving a group's
            public username so source links are ``t.me/<username>/<id>`` instead
            of the unresolvable ``/c/`` form. Omitted, output is unchanged.
    """

    lines: list[str] = []
    for row in rows:
        aid = row.get("id")
        status = row.get("status", "candidate")
        title = row.get("title", "")
        due = row.get("due_date") or "no due date"
        line = f"#{aid} [{status}] {title}\nDue: {due}"
        src_chat = row.get("source_chat_id")
        src_msg = row.get("source_message_id")
        if src_chat and src_msg:
            username = ""
            if callable(username_lookup):
                try:
                    raw = username_lookup(src_chat)
                except Exception:  # noqa: BLE001 - links are best effort
                    raw = ""
                if isinstance(raw, str):
                    username = raw
            link = message_link(src_chat, src_msg, username)
            if link:
                line += f"\n{link}"
        lines.append(line)
    return "\n\n".join(lines)


async def cmd_assignments(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/assignments [status]`` (or ``/deadlines``)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or services.assignments is None:
        return

    chat = getattr(update, "effective_chat", None)
    is_private = _chat_type(chat) == "private"
    if not is_private:
        allowed, reason = await services.call(
            services.access.check_query, user_id, chat_id
        )
        if not allowed:
            await _reply(context, chat_id, reason)
            return

    arg = (context.args[0].strip().lower() if context.args else "")
    status_filter = None if arg in {"", "all"} else arg
    scope_chat = None if is_private else chat_id
    rows = await services.call(services.assignments.list_tasks, scope_chat, status_filter)
    if is_private:
        # In a private chat ``scope_chat`` is None, which would list every
        # group's tasks. Show only tasks the caller owns plus unscoped ones.
        rows = [
            row
            for row in rows
            if row.get("owner_user_id") == user_id or row.get("source_chat_id") is None
        ]
    if not rows:
        await _reply(context, chat_id, "No tracked assignments found.")
        return

    body = (
        "Tracked assignments:\n\n"
        f"{_format_assignments(rows, services.db.get_group_username)}"
    )
    await _reply(context, chat_id, body)


async def cmd_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/confirm <assignment_id>``: confirm task & schedule reminder."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None or services.assignments is None:
        return
    if not context.args:
        await _reply(context, chat_id, "Usage: /confirm <assignment_id>")
        return
    try:
        assignment_id = int(context.args[0])
    except ValueError:
        await _reply(context, chat_id, "Assignment id must be a number.")
        return

    _, message = await services.call(
        services.assignments.confirm_task,
        assignment_id,
        _sender_id(update),
        chat_id,
    )
    await _reply(context, chat_id, message)


async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/remind <id> [minutes]`` or ``/remind lead <minutes>``."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None or services.reminders is None:
        return

    args = context.args or []
    if not args:
        await _reply(
            context,
            chat_id,
            "Usage: /remind <assignment_id> [minutes] or /remind lead <minutes>",
        )
        return

    if args[0].lower() == "lead":
        if len(args) < 2:
            await _reply(context, chat_id, "Usage: /remind lead <minutes>")
            return
        try:
            minutes = int(args[1])
        except ValueError:
            await _reply(context, chat_id, "Minutes must be a number.")
            return
        username = getattr(getattr(update, "effective_user", None), "username", "") or ""
        _, message = await services.call(
            services.reminders.set_user_lead_minutes, user_id, minutes, username
        )
        await _reply(context, chat_id, message)
        return

    try:
        assignment_id = int(args[0])
    except ValueError:
        await _reply(context, chat_id, "Assignment id must be a number.")
        return

    lead_override: int | None = None
    if len(args) >= 2:
        try:
            lead_override = int(args[1])
        except ValueError:
            await _reply(context, chat_id, "Lead minutes must be a number.")
            return

    _, message = await services.call(
        services.reminders.schedule_reminder,
        assignment_id,
        user_id,
        lead_override,
        _sender_id(update),
        chat_id,
    )
    await _reply(context, chat_id, message)


async def _check_group_access(
    update: Update, context: ContextTypes.DEFAULT_TYPE, services: "BotServices", chat_id: int
) -> bool:
    """Allow private chats or authorized groups; reply with denial reason otherwise."""

    chat = getattr(update, "effective_chat", None)
    if _chat_type(chat) == "private":
        return True
    allowed, reason = await services.call(
        services.access.check_query, _sender_id(update), chat_id
    )
    if not allowed:
        await _reply(context, chat_id, reason)
        return False
    return True


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Parse and store uploaded study documents (SCRUM-47)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    message = getattr(update, "effective_message", None)
    doc = getattr(message, "document", None) if message is not None else None
    if chat_id is None or doc is None or services.study is None:
        return
    if not await _check_group_access(update, context, services, chat_id):
        return

    tg_file = await doc.get_file()
    raw = bytes(await tg_file.download_as_bytearray())
    filename = getattr(doc, "file_name", None) or "study_note.txt"
    _, reply = await services.call(
        services.study.upload_document, chat_id, filename, raw, _sender_id(update) or 0
    )
    await _reply(context, chat_id, reply)


async def cmd_explain(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/explain <topic>`` (SCRUM-48)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None or services.study is None:
        return
    if not await _check_group_access(update, context, services, chat_id):
        return
    topic = " ".join(context.args or []).strip()
    scope_chat = None if _chat_type(getattr(update, "effective_chat", None)) == "private" else chat_id
    # In private chats chat_id is the user's own id, so it is a safe fallback
    # when the update carries no effective_user: never fall back to unscoped.
    owner = (_sender_id(update) or chat_id) if scope_chat is None else None
    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, update),
    ) as pending:
        answer = await services.call(
            services.study.explain_concept, topic, scope_chat, owner_user_id=owner
        )
        await pending.set(answer)


async def cmd_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/quiz [topic]`` (SCRUM-54)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None or services.study is None:
        return
    if not await _check_group_access(update, context, services, chat_id):
        return
    topic = " ".join(context.args or []).strip()
    scope_chat = None if _chat_type(getattr(update, "effective_chat", None)) == "private" else chat_id
    owner = (_sender_id(update) or chat_id) if scope_chat is None else None
    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, update),
    ) as pending:
        answer = await services.call(
            services.study.generate_quiz, topic, scope_chat, owner_user_id=owner
        )
        await pending.set(answer)


async def cmd_flashcards(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/flashcards [topic]`` (SCRUM-55)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None or services.study is None:
        return
    if not await _check_group_access(update, context, services, chat_id):
        return
    topic = " ".join(context.args or []).strip()
    scope_chat = None if _chat_type(getattr(update, "effective_chat", None)) == "private" else chat_id
    owner = (_sender_id(update) or chat_id) if scope_chat is None else None
    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, update),
    ) as pending:
        answer = await services.call(
            services.study.generate_flashcards, topic, scope_chat, owner_user_id=owner
        )
        await pending.set(answer)


async def cmd_decisions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/decisions`` (SCRUM-57): summarize team meeting decisions."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None or services.study is None:
        return
    if not await _check_group_access(update, context, services, chat_id):
        return
    async with thinking(
        context,
        chat_id,
        enabled=_thinking_enabled(services),
        lang=_thinking_lang(services, update),
    ) as pending:
        answer = await services.call(services.study.summarize_decisions, chat_id)
        await pending.set(answer)


async def cmd_assign(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/assign <assignment_id> [user_id]`` (SCRUM-58)."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    if chat_id is None or services.study is None:
        return
    args = context.args or []
    if not args:
        await _reply(context, chat_id, "Usage: /assign <assignment_id> [user_id] (or reply to a user)")
        return
    try:
        assignment_id = int(args[0])
    except ValueError:
        await _reply(context, chat_id, "Assignment id must be a number.")
        return

    target_user: int | None = None
    if len(args) >= 2:
        try:
            target_user = int(args[1])
        except ValueError:
            await _reply(context, chat_id, "User id must be a number.")
            return
    else:
        reply_msg = getattr(getattr(update, "effective_message", None), "reply_to_message", None)
        reply_user = getattr(reply_msg, "from_user", None)
        target_user = getattr(reply_user, "id", None) or _sender_id(update)

    if target_user is None:
        await _reply(context, chat_id, "Could not determine target user id.")
        return
    _, msg = await services.call(
        services.study.assign_owner,
        assignment_id,
        target_user,
        _sender_id(update),
        chat_id,
    )
    await _reply(context, chat_id, msg)


async def cmd_mytasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/mytasks`` (SCRUM-58): list tasks owned by the caller."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None or services.study is None:
        return
    rows = await services.call(services.study.list_my_tasks, user_id)
    if not rows:
        await _reply(context, chat_id, "You have no assigned tasks.")
        return
    body = (
        "Your assigned tasks:\n\n"
        f"{_format_assignments(rows, services.db.get_group_username)}"
    )
    await _reply(context, chat_id, body)


async def _refuse_unless_private(
    update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int
) -> bool:
    """Reply a private-chat-only notice and return True for shared chats.

    Phone opt-in commands carry a number and a one-time code, so they must
    never run in a group where the whole chat would read (and retain) them.
    Missing chat metadata is treated as *not* private (fail closed).
    """

    if _chat_type(getattr(update, "effective_chat", None)) == "private":
        return False
    await _reply(
        context,
        chat_id,
        "That command only works in a private chat with me \u2014 "
        "tap my name and send it there.",
    )
    return True


async def cmd_callme(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/callme <phone>``: store a number and send a verify code."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    if await _refuse_unless_private(update, context, chat_id):
        return

    phone_text = " ".join(context.args or []).strip()
    if not phone_text:
        await _reply(
            context,
            chat_id,
            "Usage: /callme <phone in E.164, e.g. +85512345678>\n"
            "You will get a code to confirm with /verify <code>.",
        )
        return

    result = await services.call(
        handle_callme, user_id, phone_text, services.db, services.settings
    )
    await _reply(context, chat_id, str(result.get("reply") or "Could not save that number."))


async def cmd_verify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/verify <code>``: confirm the number saved by ``/callme``."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    if await _refuse_unless_private(update, context, chat_id):
        return

    code = " ".join(context.args or []).strip()
    if not code:
        await _reply(context, chat_id, "Usage: /verify <code from /callme>")
        return

    result = await services.call(handle_verify, user_id, code, services.db)
    await _reply(context, chat_id, str(result.get("reply") or "Could not verify."))


async def cmd_stopcalls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/stopcalls``: forget the caller's number and pending code."""

    services = _services(context)
    chat_id = _chat_id_of(update)
    user_id = _sender_id(update)
    if chat_id is None or user_id is None:
        return
    if await _refuse_unless_private(update, context, chat_id):
        return

    result = await services.call(handle_stopcalls, user_id, services.db)
    await _reply(context, chat_id, str(result.get("reply") or "Calls already off."))


async def on_error(update: Any, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log an update-processing failure and reply briefly, never re-raising.

    The failure reason is logged redacted and length-capped: without it the
    only clue used to be the exception class, which made a real Telegram
    rejection (for example a 400 from ``editMessageText``) unidentifiable.
    Unredacted text is never logged because Telegram errors such as
    ``InvalidToken`` embed the token in their message.
    """

    error = getattr(context, "error", None)
    logger.error(
        "Unhandled error while processing an update (%s): %s",
        type(error).__name__,
        _error_reason(error, secrets=_configured_secrets(context)),
    )

    chat_id = _chat_id_of(update) if update is not None else None
    if chat_id is None:
        return
    try:
        await context.bot.send_message(chat_id=chat_id, text=ERROR_TEXT)
    except Exception:  # pragma: no cover - Telegram may be unreachable
        logger.debug("Could not deliver the error notice to chat %s", chat_id)


# ---------------------------------------------------------------------------
# Inline mention picker
# ---------------------------------------------------------------------------


async def on_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Answer an ``@mention`` inline query with the shortcut menu.

    Telegram shows nothing unless the query is answered within a few seconds,
    so build failures degrade to an empty answer instead of an exception. An
    inline query carries no chat id, only ``chat_type``; the search preview is
    scoped to the chats the asker may read.
    """

    inline_query = getattr(update, "inline_query", None)
    if inline_query is None:
        return

    services = _services(context)
    user = getattr(inline_query, "from_user", None)
    chat_type = getattr(inline_query, "chat_type", None) or ""
    try:
        # ``services.call`` reserves the ``user_id`` keyword for AI quota
        # attribution, so the reader id is bound into the call itself.
        build = partial(
            inline_mention.build_results,
            str(getattr(inline_query, "query", "") or ""),
            user_id=getattr(user, "id", 0),
            chat_type=str(chat_type),
            db=services.db,
            settings=services.settings,
            lang="",
        )
        results = await services.call(build)
    except Exception:  # noqa: BLE001 - the picker must still answer
        logger.exception("Could not build inline results")
        results = []

    try:
        await inline_query.answer(results, cache_time=10)
    except Exception as error:  # noqa: BLE001 - a Telegram failure must not crash
        # The error text may embed the token, so only its type is logged.
        logger.warning(
            "Could not answer an inline query (%s)", type(error).__name__
        )


async def on_chosen_inline_result(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Log which shortcut a user picked, for the usage meter (no PII)."""

    result = getattr(update, "chosen_inline_result", None)
    if result is None:
        return
    result_id = str(getattr(result, "result_id", "") or "")[:32]
    if result_id:
        logger.info("Inline shortcut chosen: %s", result_id)


# ---------------------------------------------------------------------------
# Secretary mode
# ---------------------------------------------------------------------------


def _secretary_settings(services: "BotServices") -> Any:
    """Return the settings that go with ``services.db`` (never ``None``)."""

    return getattr(services, "settings", None)


def _secretary_enabled(services: "BotServices", user_id: int | None) -> bool:
    """Return whether secretary mode routes this user's private messages."""

    return secretary.is_enabled(
        getattr(services, "db", None), user_id, _secretary_settings(services)
    )


def _secretary_t(lang: str, en: str, km: str) -> str:
    """Pick the Khmer or English wording for one reply."""

    return km if lang == "km" else en


def _target_row(db: Any, user_id: int, kind: str) -> dict[str, Any] | None:
    """Return the newest still-open row the bare action should act on.

    ``done`` closes the newest task the user is working on (confirmed first,
    then candidates); ``dismiss`` closes the newest candidate, which is what a
    false-positive deadline prompt leaves behind.
    """

    order = {"confirmed": 0, "candidate": 1, "pending": 2}
    try:
        rows = db.list_tasks(user_id=user_id)
    except Exception:  # noqa: BLE001 - an unreadable store means no target
        return None
    open_rows = [
        row for row in rows if str(row.get("status") or "") in order
    ]
    if kind == "dismiss":
        candidates = [
            row for row in open_rows if row.get("status") == "candidate"
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda row: int(row.get("id") or 0))
    if not open_rows:
        return None
    return sorted(
        open_rows,
        key=lambda row: (
            order.get(str(row.get("status") or ""), 9),
            -int(row.get("id") or 0),
        ),
    )[0]


def _active_follow_up(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
) -> tuple[Any, dict[str, Any]] | None:
    """Return ``(manager, row)`` for the user's newest active follow-up."""

    try:
        manager = manager_for(context)
    except Exception:  # noqa: BLE001 - a broken store means no follow-up
        return None
    if manager is None:
        return None
    try:
        active = manager.list_active(user_id)
    except Exception:  # noqa: BLE001 - a missing table means no follow-up
        return None
    return (manager, active[-1]) if active else None


async def cmd_secretary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/sec [on|off|status]`` (alias ``/secretary``)."""

    chat_id = _chat_id_of(update) if update is not None else None
    user_id = _sender_id(update) if update is not None else None
    services = getattr(context, "bot_data", {}).get("services")
    if services is None:
        await _reply(context, chat_id, "Secretary mode is not available right now.")
        return
    settings = _secretary_settings(services)
    args = [str(arg).strip().lower() for arg in (context.args or [])]
    action = args[0] if args else "status"

    if user_id is None:
        await _reply(context, chat_id, "I could not tell who you are.")
        return
    if action not in {"on", "off", "status", "en", "km", "auto"}:
        await _reply(
            context,
            chat_id,
            "Usage: /sec on, /sec off or /sec status.",
        )
        return

    db = getattr(services, "db", None)
    if action in {"en", "km", "auto"}:
        secretary.set_language(db, user_id, action)
    elif action in {"on", "off"}:
        secretary.set_enabled(db, user_id, action == "on")

    enabled = secretary.is_enabled(db, user_id, settings)
    lang = secretary.effective_language(db, user_id, "", settings)
    if action == "status":
        state = "on" if enabled else "off"
        await _reply(
            context,
            chat_id,
            f"Secretary mode is {state}. Language: {lang}.\n"
            "Send /sec off to hand private chat back to the assistant.",
        )
        return
    if action in {"en", "km", "auto"}:
        await _reply(context, chat_id, f"Secretary language set to {lang}.")
        return

    if not enabled:
        await _reply(
            context,
            chat_id,
            "Secretary mode is off. Private messages go to the assistant again.",
        )
        return
    await _reply(
        context,
        chat_id,
        "Secretary mode is on.\n"
        "Try: meeting with Dara tomorrow 3pm, remind me to reply to @dara "
        "by friday, every monday 8am send me this week's deadlines, or /sec status.",
    )


async def _secretary_capture(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    intent: Any,
    message_id: int | None,
) -> None:
    """Store a candidate task and ask the user to confirm it."""

    db = services.db
    due_iso = intent.due_at.astimezone(timezone.utc).isoformat() if intent.due_at else None
    assignment_id = await services.call(
        db.add_assignment,
        intent.title,
        due_iso,
        source_chat_id=chat_id,
        source_message_id=message_id,
        owner_user_id=user_id,
        status="candidate",
    )
    if not assignment_id:
        await _reply(context, chat_id, "I could not save that task.")
        return
    row = await services.call(db.get_assignment, int(assignment_id))
    if not row:
        await _reply(context, chat_id, "I could not save that task.")
        return
    tz_name = getattr(services.settings, "default_timezone", "UTC") or "UTC"
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=_deadline_prompt(row, tz_name),
            parse_mode="HTML",
            reply_markup=_deadline_keyboard(int(assignment_id)),
        )
    except Exception:  # pragma: no cover - the user may have blocked the bot
        logger.debug("Could not send the secretary card to chat %s", chat_id)


async def _secretary_list(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    lang: str,
) -> None:
    """Reply with the caller's open tasks, one 🔗 per sourced row."""

    rows = await services.call(services.db.list_tasks, user_id=user_id)
    body = _format_assignments(rows or [], services.db.get_group_username)
    if not body:
        await _reply(
            context,
            chat_id,
            _secretary_t(
                lang,
                "Nothing open right now. Send me a sentence with a date to add one.",
                "មិនមានការងារនៅសល់ទេ។ ផ្ញើប្រយោគដែលមានកាលបរិច្ឆេទមកខ្ញុំ។",
            ),
        )
        return
    header = _secretary_t(lang, "On your plate:", "ការងាររបស់អ្នក៖")
    await _reply(context, chat_id, f"{header}\n\n{body}")


async def _secretary_one_line(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    intent: Any,
) -> None:
    """Apply reply/done/dismiss/snooze to one target and confirm in a line."""

    lang = intent.lang if intent is not None else "en"
    target = _active_follow_up(context, user_id)

    if intent.kind == "reply":
        if target is None:
            await _reply(
                context,
                chat_id,
                _secretary_t(lang, "No open follow-up to mark as replied.", "មិនមានការតាមដានបើកទេ។"),
            )
            return
        manager, row = target
        done = await services.call(
            manager.mark_replied, user_id, int(row["id"])
        )
        await _reply(
            context,
            chat_id,
            _secretary_t(lang, "Marked replied.", "បានសម្គាល់ថាឆ្លើយរួច។")
            if done
            else _secretary_t(lang, "I could not update that follow-up.", "មិនអាចធ្វើបច្ចុប្បន្នភាពបានទេ។"),
        )
        return

    if intent.kind == "snooze":
        if target is not None:
            manager, follow_up = target
            hours = 1
            if intent.due_at is not None:
                delta = intent.due_at - datetime.now(timezone.utc)
                hours = max(1, int(delta.total_seconds() // 3600))
            await services.call(
                manager.snooze, user_id, int(follow_up["id"]), hours
            )
            await _reply(
                context,
                chat_id,
                _secretary_t(lang, "Snoozed. I will nudge you later.", "បានពន្យារ។ ខ្ញុំនឹងរំលឹកពេលក្រោយ។"),
            )
            return
        task = _target_row(services.db, user_id, "snooze")
        if task is None:
            await _reply(
                context,
                chat_id,
                _secretary_t(lang, "Nothing open to snooze.", "មិនមានអ្វីត្រូវពន្យារទេ។"),
            )
            return
        new_due = intent.due_at or (datetime.now(timezone.utc) + timedelta(hours=24))
        await services.call(
            services.db.update_assignment,
            int(task["id"]),
            due_date=new_due.astimezone(timezone.utc).isoformat(),
        )
        await _reply(
            context,
            chat_id,
            _secretary_t(lang, "Snoozed.", "បានពន្យារ។"),
        )
        return

    task = _target_row(services.db, user_id, intent.kind)
    if task is None:
        if intent.kind == "dismiss":
            await _reply(
                context,
                chat_id,
                _secretary_t(lang, "No candidate to dismiss.", "មិនមានអ្វីត្រូវបោះបង់ទេ។"),
            )
        else:
            await _reply(
                context,
                chat_id,
                _secretary_t(lang, "Nothing open to close.", "មិនមានការងារបើកទេ។"),
            )
        return
    status = "done" if intent.kind == "done" else "dismissed"
    await services.call(services.db.update_assignment, int(task["id"]), status=status)
    title = " ".join(str(task.get("title") or "").split())[:60]
    verb = "Done" if status == "done" else "Dismissed"
    await _reply(context, chat_id, f"{verb}: {title}" if title else verb)


async def _secretary_automation(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    intent: Any,
) -> None:
    """Store a recurring rule and summarise it in one reply."""

    engine = AutomationEngine(
        services.db, getattr(services, "settings", None)
    )
    try:
        result = await services.call(engine.create, user_id, intent.raw, scope_chat_id=None)
    except Exception:  # noqa: BLE001 - never break the private text loop
        logger.exception("Could not create a secretary automation")
        await _reply(context, chat_id, "I could not save that automation.")
        return
    result = result or {}
    rule = result.get("automation") or {}
    if not result.get("ok"):
        await _reply(
            context, chat_id, str(result.get("message") or "I could not read that rule.")
        )
        return
    summary = str(rule.get("summary") or (intent.rule or {}).get("summary") or "")
    note = " (already saved)" if result.get("deduped") else ""
    await _reply(
        context,
        chat_id,
        f"Automation #{rule.get('id')} created{note}.\n{summary}\n\n"
        "Use /automations to manage it.",
    )


async def _secretary_follow_up(
    context: ContextTypes.DEFAULT_TYPE,
    services: "BotServices",
    user_id: int,
    chat_id: int,
    intent: Any,
    message: Any,
) -> None:
    """Store a follow-up from the trigger sentence and send its card."""

    manager = manager_for(context)
    if manager is None:
        await _reply(context, chat_id, "I could not save that follow-up.")
        return
    try:
        if is_forwarded(message):
            row = await services.call(
                manager.create_from_forward, user_id, message, intent.raw, None
            )
        else:
            row = await services.call(
                manager.create_from_text, user_id, intent.raw, None
            )
    except Exception:  # noqa: BLE001 - a store failure must not kill the loop
        logger.exception("Could not store a secretary follow-up")
        await _reply(context, chat_id, "I could not save that follow-up.")
        return
    if not row:
        await _reply(
            context,
            chat_id,
            "I can keep track of that, but I need to know who and what.\n"
            "Try: remind me to reply to @dara about the lab report by Friday",
        )
        return
    try:
        text, markup = manager.card(row)
        await context.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup
        )
    except Exception:  # pragma: no cover - the user may have blocked the bot
        logger.debug("Could not deliver a secretary follow-up card")


async def on_secretary_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route one private text message through secretary mode.

    Registered in the same handler group as, and immediately before,
    :func:`on_private_message`. A message that is not a secretary intent is
    delegated to that handler byte-for-byte, so the assistant route is
    unchanged. Nothing here ever confirms a task on the user's behalf.
    """

    services = getattr(context, "bot_data", {}).get("services")
    message = getattr(update, "effective_message", None)
    if message is None:
        message = getattr(update, "message", None)
    text = getattr(message, "text", None)
    if text is None:
        text = getattr(message, "caption", None)
    text = (text or "").strip()

    user_id = _sender_id(update)
    chat_id = _chat_id_of(update)
    if (
        services is None
        or user_id is None
        or chat_id is None
        or not _secretary_enabled(services, user_id)
    ):
        await on_private_message(update, context)
        return

    settings = services.settings
    # Deliver any urgent text that came due while this person was away. The
    # recipient's own activity is the only presence signal Telegram gives us.
    try:
        await urgent.deliver_pending(services.db, context.bot, user_id)
    except Exception:  # noqa: BLE001 - delivery must never block the message
        logger.exception("Could not deliver pending urgent messages")

    # Telegram's autocomplete sends ``/ask@jumnuybot …``; the mention is noise
    # once the update is here, so it is stripped before any routing decision.
    # A mention of a different bot is left alone and never executed as ours.
    text = urgent.normalize_command_mention(text, _bot_username(services))

    # Reply-keyboard labels arrive as plain text, so a tap means exactly what
    # the matching command means, including any inline argument. A normalized
    # ``/ask …`` from Telegram autocomplete is routed the same way; a message
    # that targets a different bot keeps falling through to the assistant.
    command = urgent.command_for_label(text)
    if command is None and text.startswith("/"):
        command = text
    if command is not None and await _run_keyboard_command(update, context, command):
        return

    intent = secretary.detect_intent(
        text,
        now=datetime.now(timezone.utc),
        tz=str(getattr(settings, "default_timezone", "UTC") or "UTC"),
        user_id=user_id,
        db=services.db,
    )

    if intent.kind in {"task", "reminder"}:
        await _secretary_capture(
            context,
            services,
            user_id,
            chat_id,
            intent,
            getattr(message, "message_id", None),
        )
        return
    if intent.kind == "follow_up":
        await _secretary_follow_up(
            context, services, user_id, chat_id, intent, message
        )
        return
    if intent.kind == "automation":
        await _secretary_automation(context, services, user_id, chat_id, intent)
        return
    if intent.kind == "list":
        await _secretary_list(context, services, user_id, chat_id, intent.lang)
        return
    if intent.kind in {"reply", "done", "dismiss", "snooze"}:
        await _secretary_one_line(context, services, user_id, chat_id, intent)
        return
    if (
        intent.kind == "chat"
        and bool(getattr(settings, "chat_free_text", True))
        and getattr(services, "chat", None) is not None
    ):
        # Free-form answers stay in the private archive; with the feature off,
        # or with every other intent kind, the assistant below keeps owning
        # the message exactly as before.
        await _run_free_chat(context, services, user_id, chat_id, text, message)
        return

    await on_private_message(update, context)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def _registration_settings(app: Any) -> Any:
    """Return the settings behind ``app``, or ``None`` when unavailable.

    ``register_handlers`` also runs against minimal test recorders that carry
    no ``bot_data``; those simply fall back to the default feature set.
    """

    bot_data = getattr(app, "bot_data", None)
    if not isinstance(bot_data, dict):
        return None
    services = bot_data.get("services")
    return getattr(services, "settings", None)


def register_handlers(app: Any) -> None:
    """Attach every command, callback, membership and group-text handler."""

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("ask", cmd_ask))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("week", cmd_week))
    app.add_handler(CommandHandler("month", cmd_month))
    app.add_handler(CommandHandler("authorize", cmd_authorize))
    app.add_handler(CommandHandler("revoke", cmd_revoke))
    app.add_handler(CommandHandler("purge", cmd_purge))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("urgent", cmd_urgent))
    app.add_handler(CommandHandler("important", cmd_important))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("recap", cmd_recap))
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("tasks", cmd_tasks))
    app.add_handler(CommandHandler(["assignments", "deadlines"], cmd_assignments))
    app.add_handler(CommandHandler("automation", cmd_automation))
    app.add_handler(CommandHandler("automations", cmd_automations))
    app.add_handler(CommandHandler("confirm", cmd_confirm))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("remind", cmd_remind))
    app.add_handler(CommandHandler("explain", cmd_explain))
    app.add_handler(CommandHandler("quiz", cmd_quiz))
    app.add_handler(CommandHandler("flashcards", cmd_flashcards))
    app.add_handler(CommandHandler("decisions", cmd_decisions))
    app.add_handler(CommandHandler("assign", cmd_assign))
    app.add_handler(CommandHandler("mytasks", cmd_mytasks))
    app.add_handler(CommandHandler("callme", cmd_callme, filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("verify", cmd_verify, filters.ChatType.PRIVATE))
    app.add_handler(
        CommandHandler("stopcalls", cmd_stopcalls, filters.ChatType.PRIVATE)
    )
    app.add_handler(CommandHandler("pricing", cmd_pricing))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler(["sec", "secretary"], cmd_secretary))

    # The inline picker is a distinct update type, so it lives in the default
    # group 0 alongside the other update kinds without competing for messages.
    # It is skipped entirely when shortcuts are disabled: no handler means the
    # bot never appears in Telegram's @mention list.
    settings = _registration_settings(app)
    if settings is None or bool(getattr(settings, "inline_shortcuts", True)):
        app.add_handler(InlineQueryHandler(on_inline_query))
        app.add_handler(ChosenInlineResultHandler(on_chosen_inline_result))
    app.add_handler(
        ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER)
    )
    app.add_handler(CallbackQueryHandler(on_approve, pattern=_APPROVE_PATTERN))
    app.add_handler(CallbackQueryHandler(on_task_action, pattern=_TASK_PATTERN))
    app.add_handler(CallbackQueryHandler(on_task_attach, pattern=_TASK_ATTACH_PATTERN))
    app.add_handler(CallbackQueryHandler(on_followup_action, pattern=FOLLOWUP_PATTERN))
    app.add_handler(CallbackQueryHandler(on_purge_action, pattern=_PURGE_PATTERN))
    app.add_handler(
        CallbackQueryHandler(on_automation_action, pattern=AUTOMATION_CALLBACK_PATTERN)
    )
    app.add_handler(
        CallbackQueryHandler(
            on_urgent_action, pattern=urgent.URGENT_CALLBACK_PATTERN
        )
    )

    # Event automations inspect group traffic before the normal group handlers.
    # python-telegram-bot handles at most one handler per group, so this handler
    # owns the group slot: it delegates text to ``on_group_text`` and documents
    # to ``on_document`` exactly once, then returns. Registering it in a separate
    # group would run both and double-ingest every group message.
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS
            & ~filters.COMMAND
            & ~filters.UpdateType.EDITED
            & (filters.Document.ALL | filters.TEXT | filters.CAPTION),
            on_automation_group_message,
        )
    )

    # Study-document uploads are handled outside private chats; the private
    # handler below already covers documents in one-to-one conversations.
    app.add_handler(MessageHandler(filters.Document.ALL & filters.ChatType.GROUPS, on_document))

    # Edits are routed before the private and group handlers: an edited message
    # must update the archive instead of being ingested as a brand-new one.
    app.add_handler(
        MessageHandler(filters.UpdateType.EDITED_MESSAGE, on_edited_message)
    )

    # Private chats carry the assistant keyboard, so they are routed before the
    # group handler: a private message must never be treated as group chatter.
    #
    # The follow-up intake sits in the same group and just before the private
    # handler: python-telegram-bot runs at most one handler per group, so this
    # handler sees the message first and, when no follow-up phrase is present,
    # delegates to ``on_private_message``. A separate group would be evaluated
    # *in addition* to group 0 and the private message would be handled twice.
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE
            & (filters.TEXT | filters.FORWARDED)
            & ~filters.COMMAND,
            on_followup_text,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE
            & ~filters.COMMAND
            & (filters.TEXT | filters.CaptionRegex(r".*") | filters.PHOTO
               | filters.Document.ALL | filters.VIDEO | filters.AUDIO
               | filters.VOICE),
            on_private_message,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            on_group_text,
        )
    )
    app.add_error_handler(on_error)
    _register_reminder_job(app)
    _register_retention_job(app)


def _register_reminder_job(app: Any) -> None:
    """Schedule the repeating reminder tick when a job queue is available.

    ``python-telegram-bot`` only installs a :class:`JobQueue` when the
    ``job-queue`` extra is installed. Tests and dependency-light deployments
    have no queue, so a missing queue is a logged no-op rather than an error.
    """

    job_queue = None
    with warnings.catch_warnings():
        # PTB warns when the ``job-queue`` extra is absent. That is an expected
        # deployment shape, so the warning is suppressed here and reported once
        # through the log line below instead.
        warnings.simplefilter("ignore")
        job_queue = getattr(app, "job_queue", None)
    if job_queue is None:
        logger.info(
            "No job queue available; reminders will not be delivered "
            "automatically. Install python-telegram-bot[job-queue] to enable it."
        )
        return
    try:
        job_queue.run_repeating(reminder_tick, interval=60, first=10)
    except Exception:  # noqa: BLE001 - a queue failure must not stop the bot
        logger.exception("Could not schedule the reminder job")
    try:
        job_queue.run_repeating(followup_tick, interval=300, first=20)
    except Exception:  # noqa: BLE001 - a queue failure must not stop the bot
        logger.exception("Could not schedule the follow-up job")
    try:
        job_queue.run_repeating(automation_tick, interval=300, first=30)
    except Exception:  # noqa: BLE001 - a queue failure must not stop the bot
        logger.exception("Could not schedule the automation job")


def _register_retention_job(app: Any) -> None:
    """Schedule the daily retention purge when a job queue is available.

    Retention runs once a day rather than every minute: it deletes rows older
    than a 180-day window, so hourly runs would only add writes without ever
    finding more to remove. The first run is delayed ten minutes so startup is
    never blocked by a large purge.
    """

    job_queue = None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        job_queue = getattr(app, "job_queue", None)
    if job_queue is None:
        logger.info(
            "No job queue available; retention purges will not run "
            "automatically. Install python-telegram-bot[job-queue] to enable it."
        )
        return
    try:
        job_queue.run_repeating(retention_tick, interval=86400, first=600)
    except Exception:  # noqa: BLE001 - a queue failure must not stop the bot
        logger.exception("Could not schedule the retention job")
