"""Telegram handlers for the follow-up memory feature (§5.4).

The bot can only see a private chat with the user and the groups it has been
added to, so capture is limited to what the user explicitly hands over: a
private-chat sentence ("remind me to reply to @dara about the lab report by
Friday") or a forwarded message. Nothing here ever claims that a third party
read anything; "replied" only happens through the ``✅ Replied`` button or the
:class:`~src.follow_ups.FollowUpManager` inference rules.

Three callables are registered by :func:`src.bot_handlers.register_handlers`:

* :func:`on_followup_text` -- private text/forward intake, registered in group
  ``-1`` so it runs before the assistant router. When the sentence carries no
  follow-up trigger it delegates to
  :func:`src.bot_handlers.on_private_message`, so registering this handler does
  not change how any other private message is handled.
* :func:`on_followup_action` -- the ``fu:done:<id>`` / ``fu:snooze:<id>``
  buttons.
* :func:`followup_tick` -- the repeating job that delivers due nudges.

Every handler resolves the manager from :class:`~src.bot_services.BotServices`
and is a silent no-op when that wiring is absent, which keeps the module
import-safe and offline-testable.
"""

from __future__ import annotations

import logging
from typing import Any

from src.follow_ups import (
    DEFAULT_SNOOZE_HOURS,
    TRIGGER_RE,
    FollowUpManager,
    is_forwarded,
)
from src.health import record_tick

__all__ = [
    "FOLLOWUP_PATTERN",
    "followup_tick",
    "note_group_activity",
    "on_followup_action",
    "on_followup_text",
]

logger = logging.getLogger(__name__)

#: Callback pattern for the card buttons (``fu:done:<id>`` / ``fu:snooze:<id>``).
FOLLOWUP_PATTERN = r"^fu:(done|snooze):-?\d+$"

#: ``bot_data`` key holding the lazily built manager for this process.
MANAGER_KEY = "follow_up_manager"

_MISSING_DETAIL = (
    "I can keep track of that, but I need to know who and what.\n"
    'Try: remind me to reply to @dara about the lab report by Friday'
)


def _message_of(update: Any) -> Any:
    """Return the update's effective message, falling back to ``message``."""

    message = getattr(update, "effective_message", None)
    if message is None:
        message = getattr(update, "message", None)
    return message


def _text_of(message: Any) -> str:
    """Return a message's text or caption, stripped, never ``None``."""

    if message is None:
        return ""
    text = getattr(message, "text", None)
    if text is None:
        text = getattr(message, "caption", None)
    return str(text or "").strip()


def _chat_id_of(update: Any) -> int | None:
    """Return the update's chat id, or ``None`` when unknown."""

    chat = getattr(update, "effective_chat", None)
    if chat is None:
        chat = getattr(getattr(update, "message", None), "chat", None)
    chat_id = getattr(chat, "id", None)
    return chat_id if isinstance(chat_id, int) and not isinstance(chat_id, bool) else None


def _user_id_of(update: Any) -> int | None:
    """Return the acting user's id, or ``None`` when unknown."""

    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    return user_id if isinstance(user_id, int) and not isinstance(user_id, bool) else None


def _bot_data(context: Any) -> dict[str, Any] | None:
    """Return the context's mutable ``bot_data`` mapping when there is one."""

    bot_data = getattr(context, "bot_data", None)
    return bot_data if isinstance(bot_data, dict) else None


def manager_for(context: Any) -> FollowUpManager | None:
    """Return the :class:`FollowUpManager` for this context, building it once.

    ``BotServices`` does not own a follow-up component, so the manager is built
    lazily from the shared database and settings and cached on ``bot_data``.
    When services are absent (a bare test context) this returns ``None`` and
    every handler becomes a no-op.
    """

    bot_data = _bot_data(context)
    if bot_data is not None:
        existing = bot_data.get(MANAGER_KEY)
        if isinstance(existing, FollowUpManager):
            return existing
    services = (bot_data or {}).get("services")
    db = getattr(services, "db", None)
    if db is None:
        return None
    try:
        manager = FollowUpManager(db, getattr(services, "settings", None))
    except Exception:  # noqa: BLE001 - a broken store must not break the bot
        logger.exception("Could not open the follow-up store")
        return None
    if bot_data is not None:
        bot_data[MANAGER_KEY] = manager
    return manager


def _matches_trigger(text: str) -> bool:
    """Return whether ``text`` asks the bot to remember a reply."""

    return bool(TRIGGER_RE.search(text or ""))


async def _create(context: Any, user_id: int, message: Any, text: str) -> dict[str, Any]:
    """Create the follow-up through the manager, run off the event loop."""

    manager = manager_for(context)
    if manager is None:
        return {}
    if is_forwarded(message):
        return await _call(
            context,
            manager.create_from_forward,
            user_id,
            message,
            text,
            None,
        ) or {}
    return await _call(context, manager.create_from_text, user_id, text, None) or {}


async def _call(context: Any, fn: Any, *args: Any) -> Any:
    """Run blocking ``fn(*args)`` inside the services lock when available."""

    services = (_bot_data(context) or {}).get("services")
    call = getattr(services, "call", None)
    if call is not None:
        return await call(fn, *args)
    return fn(*args)


async def _send_card(context: Any, chat_id: int, row: dict[str, Any]) -> None:
    """Send one follow-up card, swallowing a blocked-bot send failure."""

    manager = manager_for(context)
    if manager is None or not row:
        return
    try:
        text, markup = manager.card(row)
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    except Exception:  # pragma: no cover - the user may have blocked the bot
        logger.debug("Could not deliver a follow-up card to chat %s", chat_id)


async def on_followup_text(update: Any, context: Any) -> None:
    """Route a private-chat sentence through the secretary intent handler.

    Registered in handler group ``0`` immediately before
    :func:`src.bot_handlers.on_private_message` so it sees private text first.
    Telegram only runs the first matching handler per group, so the secretary
    either acts on the message (task, follow-up, automation, list or a bare
    action) or hands it back to the assistant unchanged.
    """

    from src import bot_handlers  # local import: avoids an import cycle

    await bot_handlers.on_secretary_text(update, context)


async def on_followup_action(update: Any, context: Any) -> None:
    """Handle the ``✅ Replied`` and ``⏰ Snooze 1d`` buttons on a card.

    The acting user must be the follow-up's owner: the manager only resolves
    rows where ``owner_user_id`` matches, so a forwarded card is inert for
    anyone else and the alert says so instead of leaking the contact.
    """

    query = getattr(update, "callback_query", None)
    if query is None:
        return
    data = str(getattr(query, "data", "") or "")
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "fu":
        await query.answer()
        return
    action, raw_id = parts[1], parts[2]
    try:
        follow_up_id = int(raw_id)
    except ValueError:
        await query.answer()
        return

    owner_id = _user_id_of(update)
    manager = manager_for(context)
    if manager is None or owner_id is None:
        await query.answer("Follow-ups are unavailable right now.", show_alert=True)
        return

    if action == "snooze":
        ok = await _call(
            context, manager.snooze, owner_id, follow_up_id, DEFAULT_SNOOZE_HOURS
        )
        if not ok:
            await query.answer("That follow-up is no longer active.", show_alert=True)
            return
        await query.answer("Snoozed for 1 day \u23f0")
        await _edit_card(
            query,
            "\u23f0 Snoozed for 1 day. I will remind you again tomorrow.",
        )
        return

    ok = await _call(context, manager.mark_replied, owner_id, follow_up_id)
    if not ok:
        await query.answer("That follow-up is no longer active.", show_alert=True)
        return
    await query.answer("Marked as replied \u2705")
    await _edit_card(query, "\u2705 Marked as replied. Nice work.")


async def _edit_card(query: Any, note: str) -> None:
    """Replace a card's buttons with a short resolution line (best effort)."""

    original = str(getattr(getattr(query, "message", None), "text", "") or "")
    body = f"{original}\n\n{note}" if original else note
    try:
        await query.edit_message_text(body)
    except Exception:  # pragma: no cover - the message may be too old to edit
        logger.debug("Could not edit a follow-up card")


async def followup_tick(context: Any) -> None:
    """Deliver every follow-up nudge that is due.

    Registered as a repeating job when the application has a job queue. Like
    :func:`src.bot_handlers.reminder_tick` it is safe to call directly: with no
    manager or nothing due it does nothing.
    """

    manager = manager_for(context)
    if manager is None:
        return
    try:
        # Nothing is recorded yet: like the reminder path, a nudge is only
        # consumed once Telegram accepted the card, so a failed send stays due.
        payloads = await _call(context, manager.tick, None, False)
    except Exception:  # noqa: BLE001 - the loop must survive a bad tick
        logger.exception("Follow-up tick failed")
        return

    delivered: list[tuple[int, int]] = []
    for payload in payloads or []:
        chat_id = payload.get("chat_id")
        text = str(payload.get("text") or "")
        if not chat_id or not text:
            continue
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        except Exception:  # pragma: no cover - the user may block the bot
            logger.debug("Could not deliver a follow-up nudge to chat %s", chat_id)
            continue
        try:
            delivered.append((int(payload["follow_up_id"]), int(chat_id)))
        except (KeyError, TypeError, ValueError):
            continue

    for follow_up_id, owner in delivered:
        try:
            await _call(context, manager.mark_nudged, follow_up_id, owner)
        except Exception:  # noqa: BLE001 - a retry next tick is acceptable
            logger.exception("Could not record nudge #%s", follow_up_id)
    record_tick()


async def note_group_activity(update: Any, context: Any) -> None:
    """Close follow-ups answered by a group message the bot can actually see.

    This is the only automatic "replied" signal outside the button: the user
    posted in a chat the bot is a member of, after the message they meant to
    answer. Views, read receipts and private chats with third parties are never
    observable, so they are never consulted.

    Called from :func:`src.bot_handlers.on_group_text` rather than registered
    as its own handler, which keeps group routing unchanged.
    """

    message = _message_of(update)
    chat_id = _chat_id_of(update)
    user_id = _user_id_of(update)
    message_id = getattr(message, "message_id", None)
    if chat_id is None or user_id is None or not isinstance(message_id, int):
        return
    if bool(getattr(getattr(message, "from_user", None), "is_bot", False)):
        return

    manager = manager_for(context)
    if manager is None:
        return
    try:
        await _call(context, manager.detect_replies, chat_id, user_id, message_id, None)
    except Exception:  # noqa: BLE001 - a reply hint must never break ingestion
        logger.exception("Could not reconcile follow-ups for chat %s", chat_id)
