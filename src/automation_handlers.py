"""Telegram wiring for user-defined automations (master plan §5.1).

The handler layer is deliberately thin: every rule lives in
:class:`src.automations.AutomationEngine`, and this module only translates
between Telegram updates and engine calls.

Four entry points:

* :func:`cmd_automation` creates a rule from one sentence of text.
* :func:`cmd_automations` lists the caller's rules with Pause/Resume/Delete
  buttons (callback data ``auto:<action>:<id>``).
* :func:`on_automation_action` applies those button presses.
* :func:`automation_tick` is the repeating job that delivers due rules.

Group event rules are inspected by a handler that owns the group slot:
:func:`on_automation_group_message`. python-telegram-bot handles a maximum of
one handler per group, so that handler forwards text to ``on_group_text`` and
documents to ``on_document`` exactly once after checking the event rules. It
never replies in the group and never raises.
"""

from __future__ import annotations

import logging
import weakref
from datetime import datetime, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from src.automations import MAX_AUTOMATIONS_PER_OWNER, AutomationEngine

__all__ = [
    "AUTOMATION_CALLBACK_PATTERN",
    "automation_tick",
    "cmd_automation",
    "cmd_automations",
    "on_automation_action",
    "on_automation_group_message",
]

logger = logging.getLogger(__name__)

#: Callback data emitted by the management keyboard.
AUTOMATION_CALLBACK_PATTERN = r"^auto:(?:pause|resume|delete):-?\d+$"

#: How many rules one ``/automations`` listing renders.
_LIST_LIMIT = 20

USAGE_TEXT = (
    "Create an automation with one sentence:\n"
    "\n"
    "/automation every monday 8am send me this week's deadlines\n"
    "/automation every day at 9am digest\n"
    "/automation every 12 hours send me this week's deadlines\n"
    "/automation in 2 hours remind me to check the portal\n"
    "/automation when a lecturer posts a PDF in this group tell me\n"
    "\n"
    "Use /automations to pause, resume or delete a rule."
)

EMPTY_TEXT = (
    "You have no automations yet.\n\n"
    "Create one with /automation, for example:\n"
    "/automation every monday 8am send me this week's deadlines"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _services(context: ContextTypes.DEFAULT_TYPE) -> Any:
    """Return the service bundle stored on ``context.bot_data``."""

    bot_data = getattr(context, "bot_data", None) or {}
    return bot_data.get("services")


#: Engines memoised per service bundle so the table is created once per run.
#: ``BotServices`` is an unhashable dataclass, so the cache is keyed by
#: ``id()`` and pruned through a weak reference to the bundle.
_ENGINES: dict[int, tuple[Any, int, AutomationEngine]] = {}


def _engine(services: Any) -> AutomationEngine | None:
    """Return the automation engine for ``services``, building it on demand.

    :class:`src.bot_services.BotServices` is owned by another module and does
    not carry an ``automations`` attribute, so the engine is derived from the
    shared database and settings and memoised per service bundle. An explicit
    ``services.automations`` always wins, which is how tests inject a prepared
    engine.
    """

    attached = getattr(services, "automations", None)
    if isinstance(attached, AutomationEngine):
        return attached

    db = getattr(services, "db", None)
    if db is None:
        return None

    key = id(services)
    for stale in [k for k, (ref, _, _) in _ENGINES.items() if ref() is None]:
        del _ENGINES[stale]

    entry = _ENGINES.get(key)
    if entry is not None and entry[0]() is services and entry[1] == id(db):
        return entry[2]

    engine = AutomationEngine(db, getattr(services, "settings", None))
    try:
        reference = weakref.ref(services)
    except TypeError:  # pragma: no cover - non-weak-referenceable fake
        return engine
    _ENGINES[key] = (reference, id(db), engine)
    return engine


def _chat_id(update: Update) -> int | None:
    """Return the update's chat id, or ``None`` when it carries none."""

    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    return chat_id if isinstance(chat_id, int) and not isinstance(chat_id, bool) else None


def _user_id(update: Update) -> int | None:
    """Return the sender's user id, or ``None`` when it is unknown."""

    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    return user_id if isinstance(user_id, int) and not isinstance(user_id, bool) else None


def _chat_type(update: Update) -> str:
    """Return the chat type as a lowercase string."""

    raw = getattr(getattr(update, "effective_chat", None), "type", "")
    return str(getattr(raw, "value", raw)).lower()


async def _send(context: ContextTypes.DEFAULT_TYPE, chat_id: int | None, text: str) -> None:
    """Send ``text`` in one message, swallowing delivery errors."""

    if chat_id is None or not text:
        return
    try:
        await context.bot.send_message(chat_id=chat_id, text=text)
    except Exception:  # pragma: no cover - the user may have blocked the bot
        logger.debug("Could not deliver an automation message to chat %s", chat_id)


def _format_rule(rule: dict[str, Any]) -> str:
    """Render one rule as a single list line."""

    summary = _summarise(rule)
    state = str(rule.get("state") or "")
    marker = "" if state == "active" else f" [{state}]"
    runs = int(rule.get("run_count") or 0)
    tail = f" (ran {runs}x)" if runs else ""
    return f"#{rule.get('id')}{marker} {summary}{tail}"


def _summarise(rule: dict[str, Any]) -> str:
    """Rebuild a human-readable line without re-parsing free text."""

    trigger = rule.get("trigger_spec") or {}
    action = rule.get("action_spec") or {}
    kind = str(trigger.get("kind") or "")
    if kind == "weekly":
        weekdays = (
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
            "Sunday",
        )
        day = weekdays[int(trigger.get("weekday", 0)) % 7]
        when = f"every {day} at {_clock(trigger)}"
    elif kind == "daily":
        when = f"every day at {_clock(trigger)}"
    elif kind == "interval":
        seconds = int(trigger.get("seconds") or 0)
        when = f"every {_duration(seconds)}"
    elif kind == "once":
        when = f"once at {trigger.get('at', '')}"
    elif kind == "keyword":
        when = f"when \u201c{trigger.get('keyword', '')}\u201d appears"
    elif kind == "document":
        label = "PDF" if trigger.get("file_type") == "pdf" else "document"
        when = f"when a {label} is posted"
    else:
        when = "on a schedule"

    action_kind = str(rule.get("action_kind") or "")
    if action_kind == "send_deadlines_week":
        hours = int(action.get("window_hours") or 168)
        what = f"deadlines in {_duration(hours * 3600)}"
    elif action_kind == "send_digest":
        what = "a digest"
    elif action_kind == "notify_keyword":
        what = "tell me"
    elif action_kind == "notify_new_document":
        what = "tell me"
    else:
        what = f"\u201c{action.get('text', '')}\u201d"
    return f"{when} \u2192 {what}"


def _clock(trigger: dict[str, Any]) -> str:
    """Render a trigger's wall-clock time as ``HH:MM``."""

    hour = int(trigger.get("hour", 0))
    minute = int(trigger.get("minute", 0))
    return f"{hour:02d}:{minute:02d}"


def _duration(seconds: int) -> str:
    """Render a duration compactly (``1 day``, ``12 hours``)."""

    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} seconds"


def _rule_keyboard(rule: dict[str, Any]) -> list[InlineKeyboardButton]:
    """Build the button row for one rule."""

    rule_id = int(rule.get("id") or 0)
    state = str(rule.get("state") or "")
    if state == "active":
        first = InlineKeyboardButton("Pause", callback_data=f"auto:pause:{rule_id}")
    else:
        first = InlineKeyboardButton("Resume", callback_data=f"auto:resume:{rule_id}")
    second = InlineKeyboardButton("Delete", callback_data=f"auto:delete:{rule_id}")
    return [first, second]


def _keyboard(rules: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    """Build one Pause/Resume+Delete row per rule."""

    rows = [_rule_keyboard(rule) for rule in rules[:_LIST_LIMIT]]
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


async def cmd_automation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/automation <rule text>`` and create the rule."""

    chat_id = _chat_id(update)
    user_id = _user_id(update)
    services = _services(context)
    engine = _engine(services)
    text = " ".join(context.args or []).strip()

    if engine is None:
        await _send(
            context,
            chat_id,
            "Automations are not available right now.",
        )
        return
    if not text:
        await _send(context, chat_id, USAGE_TEXT)
        return
    if user_id is None:
        await _send(context, chat_id, "I could not tell who you are.")
        return

    scope = None if _chat_type(update) == "private" else chat_id
    try:
        result = await services.call(
            engine.create, user_id, text, scope_chat_id=scope
        )
    except Exception:  # noqa: BLE001 - never break the command loop
        logger.exception("Could not create an automation")
        await _send(context, chat_id, "I could not save that automation.")
        return

    result = result or {}
    if not result.get("ok"):
        await _send(
            context,
            chat_id,
            str(result.get("message") or "I could not read that rule."),
        )
        return

    rule = result.get("automation") or {}
    if result.get("deduped"):
        await _send(
            context,
            chat_id,
            f"You already have that automation: #{rule.get('id')}\n"
            f"{_summarise(rule)}",
        )
        return
    await _send(
        context,
        chat_id,
        f"Automation #{rule.get('id')} created.\n{_summarise(rule)}\n\n"
        "Use /automations to manage it.",
    )


async def cmd_automations(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/automations``: list rules with management buttons."""

    chat_id = _chat_id(update)
    user_id = _user_id(update)
    services = _services(context)
    engine = _engine(services)
    if user_id is None:
        await _send(context, chat_id, "I could not tell who you are.")
        return
    if engine is None:
        await _send(context, chat_id, "Automations are not available right now.")
        return

    try:
        rules = await services.call(engine.list, user_id, include_paused=True)
    except Exception:  # noqa: BLE001
        logger.exception("Could not list automations")
        await _send(context, chat_id, "I could not read your automations.")
        return

    rules = list(rules or [])
    if not rules:
        await _send(context, chat_id, EMPTY_TEXT)
        return

    lines = [
        f"Your automations ({len(rules)}/{MAX_AUTOMATIONS_PER_OWNER}):",
        "",
    ]
    lines.extend(_format_rule(rule) for rule in rules[:_LIST_LIMIT])
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text="\n".join(lines),
            reply_markup=_keyboard(rules),
        )
    except Exception:  # pragma: no cover - best effort
        logger.debug("Could not send the automation list to chat %s", chat_id)


async def on_automation_action(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Apply a Pause/Resume/Delete button press."""

    query = getattr(update, "callback_query", None)
    if query is None:
        return
    data = str(getattr(query, "data", "") or "")
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "auto":
        await _answer(query, "Unknown action.")
        return
    action, raw_id = parts[1], parts[2]
    try:
        rule_id = int(raw_id)
    except ValueError:
        await _answer(query, "Unknown automation.")
        return

    services = _services(context)
    engine = _engine(services)
    if engine is None:
        await _answer(query, "Automations are not available.")
        return

    user = getattr(query, "from_user", None)
    user_id = getattr(user, "id", None)
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        await _answer(query, "I could not tell who you are.")
        return

    try:
        if action == "pause":
            result = await services.call(engine.pause, rule_id, user_id)
        elif action == "resume":
            result = await services.call(engine.resume, rule_id, user_id)
        elif action == "delete":
            result = await services.call(engine.delete, rule_id, user_id)
        else:
            await _answer(query, "Unknown action.")
            return
    except Exception:  # noqa: BLE001 - a callback must always be answered
        logger.exception("Automation action %s failed for #%s", action, rule_id)
        await _answer(query, "That did not work.")
        return

    result = result or {}
    if not result.get("ok"):
        await _answer(query, str(result.get("message") or "That did not work."))
        return

    labels = {"pause": "paused", "resume": "resumed", "delete": "deleted"}
    await _answer(query, f"Automation #{rule_id} {labels[action]}.")
    await _refresh_listing(context, query, user_id)


async def _answer(query: Any, text: str) -> None:
    """Answer a callback query, ignoring Telegram delivery errors."""

    try:
        await query.answer(text)
    except Exception:  # pragma: no cover - the query may have expired
        logger.debug("Could not answer an automation callback")


async def _refresh_listing(
    context: ContextTypes.DEFAULT_TYPE, query: Any, user_id: int
) -> None:
    """Rewrite the listing message in place so buttons stay accurate."""

    engine = _engine(_services(context))
    if engine is None:
        return
    try:
        rules = await context.bot_data["services"].call(engine.list, user_id, True)
    except Exception:  # noqa: BLE001
        logger.exception("Could not refresh the automation listing")
        return

    rules = list(rules or [])
    message = getattr(query, "message", None)
    if message is None:
        return
    if not rules:
        text = EMPTY_TEXT
        markup = InlineKeyboardMarkup([])
    else:
        lines = [
            f"Your automations ({len(rules)}/{MAX_AUTOMATIONS_PER_OWNER}):",
            "",
        ]
        lines.extend(_format_rule(rule) for rule in rules[:_LIST_LIMIT])
        text = "\n".join(lines)
        markup = _keyboard(rules)
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except Exception:  # pragma: no cover - the message may be unchanged
        logger.debug("Could not refresh the automation listing message")


# ---------------------------------------------------------------------------
# Jobs and event hooks
# ---------------------------------------------------------------------------


async def automation_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deliver every automation that is due, then record the outcome.

    Safe to call directly: with no services, no engine or no due rules it is a
    silent no-op. A rule is only marked as run once Telegram accepted the whole
    message, so a delivery failure is retried on the next tick and counted
    towards the three-strike error transition.
    """

    services = _services(context)
    engine = _engine(services)
    if engine is None:
        return

    now = None
    try:
        now = datetime.now(timezone.utc)
        payloads = await services.call(engine.tick, now)
    except Exception:  # noqa: BLE001 - the loop must survive a bad tick
        logger.exception("Automation tick failed")
        return

    for payload in payloads or []:
        automation_id = payload.get("automation_id")
        chat_id = payload.get("chat_id")
        text = str(payload.get("text") or "")
        if not automation_id or not chat_id or not text:
            continue
        try:
            await context.bot.send_message(chat_id=chat_id, text=text)
        except Exception as error:  # pragma: no cover - user may block the bot
            logger.debug("Could not deliver automation #%s", automation_id)
            try:
                await services.call(
                    engine.mark_run, int(automation_id), False, str(error), now
                )
            except Exception:  # noqa: BLE001
                logger.exception("Could not record an automation failure")
            continue
        try:
            await services.call(engine.mark_run, int(automation_id), True, None, now)
        except Exception:  # noqa: BLE001
            logger.exception("Could not record an automation run")


# ---------------------------------------------------------------------------
# Group event hook
# ---------------------------------------------------------------------------


async def on_automation_group_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Inspect a group message for event rules, then run the normal handler.

    Registered first in handler group ``0``. python-telegram-bot handles at
    most one handler per group, so this handler *must* hand the update on:
    without the delegation at the bottom, ``on_group_text`` and ``on_document``
    would never see group messages again. Delegation happens exactly once, so
    nothing is processed twice.

    It never replies in the group, never raises, and always delegates -- even
    when the automation engine is missing -- so group behaviour is unchanged
    for deployments and tests that do not install automations.
    """

    try:
        services = _services(context)
        engine = _engine(services)
        message = getattr(update, "effective_message", None)
        if engine is not None and message is not None:
            payloads = await services.call(engine.on_message, message)
            for payload in payloads or []:
                chat_id = payload.get("chat_id")
                text = str(payload.get("text") or "")
                if not chat_id or not text:
                    continue
                try:
                    await context.bot.send_message(chat_id=chat_id, text=text)
                except Exception:  # pragma: no cover - owner may block the bot
                    logger.debug("Could not deliver an automation notice")
    except Exception:  # noqa: BLE001 - a broken rule must not swallow the message
        logger.exception("Automation event handling failed")

    await _delegate_group_update(update, context)


async def _delegate_group_update(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Run the group handler this module replaced in handler group ``0``.

    Documents go to :func:`src.bot_handlers.on_document`, text to
    :func:`src.bot_handlers.on_group_text`. The import is deferred because
    ``bot_handlers`` imports this module while it is being set up.
    """

    try:
        from src import bot_handlers

        message = getattr(update, "effective_message", None)
        if message is None:
            return
        if getattr(message, "document", None) is not None:
            await bot_handlers.on_document(update, context)
        else:
            await bot_handlers.on_group_text(update, context)
    except Exception:  # noqa: BLE001 - delegation must never break the update loop
        logger.exception("Could not delegate a group message")
