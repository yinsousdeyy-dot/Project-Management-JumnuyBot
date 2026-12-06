"""Offline tests for the persistent reply keyboard and its label routing.

The keyboard lives in the bot's private chat; a button press arrives as plain
text carrying the label. These tests pin the six labels, the exact command each
label maps to, the ``/cmd@bot`` normalization Telegram autocomplete produces,
and the rule that the keyboard is only sent for private chats when
``REPLY_KEYBOARD`` is enabled.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from telegram import Chat, Message, ReplyKeyboardMarkup, Update, User

from src import bot_handlers, secretary, urgent
from src.bot_services import build_services
from src.config import Database, Settings
from src.personal_assistant import (
    BTN_IMPORTANT,
    BTN_SCHEDULE,
    BTN_SEARCH,
    BTN_SUMMARY,
    BTN_URGENT,
)

USER = 500
NOW = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc)

EXPECTED_LABELS = [
    BTN_URGENT,
    BTN_IMPORTANT,
    BTN_SEARCH,
    BTN_SUMMARY,
    BTN_SCHEDULE,
    urgent.BTN_MYTASKS,
]

EXPECTED_ROWS = [
    [BTN_URGENT, BTN_IMPORTANT],
    [BTN_SEARCH, BTN_SUMMARY],
    [BTN_SCHEDULE, urgent.BTN_MYTASKS],
]


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings with the reply keyboard enabled."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "bot_username": "jumnuybot",
        "default_timezone": "UTC",
        "secretary_mode": True,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_services(settings: Settings | None = None) -> Any:
    """Build BotServices over an isolated in-memory database."""

    return build_services(settings or make_settings(), db=Database(":memory:"))


def make_message(text: str | None, *, chat_type: str = "private", message_id: int = 1) -> Message:
    """Return a private-chat message shaped like a real update."""

    return Message(
        message_id=message_id,
        date=NOW,
        chat=Chat(id=USER if chat_type == "private" else -100500, type=chat_type),
        from_user=User(id=USER, first_name="Student", is_bot=False),
        text=text,
    )


def make_context(services: Any) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    bot = AsyncMock()
    bot.id = 999
    return SimpleNamespace(bot=bot, bot_data={"services": services}, args=[], error=None)


def sent(context: SimpleNamespace) -> list[dict[str, Any]]:
    """Return every ``send_message`` call's keyword arguments."""

    return [dict(call.kwargs) for call in context.bot.send_message.await_args_list]


# ---------------------------------------------------------------------------
# Keyboard shape
# ---------------------------------------------------------------------------


def test_reply_keyboard_has_the_three_rows_and_is_persistent() -> None:
    """The keyboard exposes exactly the product's six labels in three rows."""

    keyboard = urgent.reply_keyboard()

    assert isinstance(keyboard, ReplyKeyboardMarkup)
    labels = [[button.text for button in row] for row in keyboard.keyboard]
    assert labels == EXPECTED_ROWS
    assert [text for row in labels for text in row] == EXPECTED_LABELS
    assert keyboard.resize_keyboard is True
    assert keyboard.is_persistent is True


def test_main_menu_keyboard_uses_the_same_labels() -> None:
    """Every assistant reply keeps the six-button keyboard visible."""

    keyboard = bot_handlers.main_menu_keyboard()

    labels = [button.text for row in keyboard.keyboard for button in row]
    assert labels == EXPECTED_LABELS


def test_each_label_maps_to_its_command() -> None:
    """A button label maps to exactly one slash command."""

    assert urgent.command_for_label(BTN_URGENT) == "/urgent"
    assert urgent.command_for_label(BTN_IMPORTANT) == "/important"
    assert urgent.command_for_label(BTN_SEARCH) == "/search"
    assert urgent.command_for_label(BTN_SUMMARY) == "/recap"
    assert urgent.command_for_label(BTN_SCHEDULE) == "/schedule"
    assert urgent.command_for_label(urgent.BTN_MYTASKS) == "/mytasks"
    assert urgent.command_for_label("hello there") is None
    assert urgent.command_for_label("") is None


def test_label_with_inline_argument_keeps_the_argument() -> None:
    """``⚡ Urgent submit report`` behaves like ``/urgent submit report``."""

    assert (
        urgent.command_for_label(f"{BTN_URGENT} submit report")
        == "/urgent submit report"
    )
    assert urgent.command_for_label(f"  {BTN_SCHEDULE}   essay  ") == "/schedule essay"


def test_command_mention_is_normalized_case_insensitively() -> None:
    """``/ask@JumnuyBot`` is rewritten to ``/ask`` before routing."""

    assert (
        urgent.normalize_command_mention(
            "/ask@jumnuybot what is photosynthesis", "jumnuybot"
        )
        == "/ask what is photosynthesis"
    )
    assert (
        urgent.normalize_command_mention("/ASK@JumnuyBot why", "jumnuybot")
        == "/ASK why"
    )
    assert (
        urgent.normalize_command_mention("/ask@otherbot why", "jumnuybot")
        == "/ask@otherbot why"
    )
    assert urgent.normalize_command_mention("/ask why", "jumnuybot") == "/ask why"
    assert urgent.normalize_command_mention("hello", "jumnuybot") == "hello"


# ---------------------------------------------------------------------------
# /start gating
# ---------------------------------------------------------------------------


def test_private_start_sends_the_keyboard_when_enabled() -> None:
    """A private /start attaches the six-button keyboard."""

    services = make_services(make_settings(reply_keyboard=True))
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_start(
            Update(update_id=1, message=make_message("/start")), context
        )
    )

    keyboard = sent(context)[0]["reply_markup"]
    assert isinstance(keyboard, ReplyKeyboardMarkup)
    labels = [button.text for row in keyboard.keyboard for button in row]
    assert labels == EXPECTED_LABELS


def test_private_start_skips_the_keyboard_when_disabled() -> None:
    """``REPLY_KEYBOARD=0`` leaves the chat without a reply keyboard."""

    services = make_services(make_settings(reply_keyboard=False))
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_start(
            Update(update_id=1, message=make_message("/start")), context
        )
    )

    for call in sent(context):
        assert not isinstance(call.get("reply_markup"), ReplyKeyboardMarkup)


def test_group_start_never_gets_the_reply_keyboard() -> None:
    """The keyboard is a private-chat affordance only."""

    services = make_services(make_settings(reply_keyboard=True))
    context = make_context(services)
    message = make_message("/start", chat_type="supergroup", message_id=2)

    asyncio.run(bot_handlers.cmd_start(Update(update_id=1, message=message), context))

    for call in sent(context):
        assert not isinstance(call.get("reply_markup"), ReplyKeyboardMarkup)


# ---------------------------------------------------------------------------
# Label routing inside the private text chain
# ---------------------------------------------------------------------------


def drive_private(text: str, services: Any, *, message_id: int = 1) -> SimpleNamespace:
    """Run ``on_secretary_text`` for one private message."""

    context = make_context(services)
    update = Update(
        update_id=message_id, message=make_message(text, message_id=message_id)
    )
    asyncio.run(bot_handlers.on_secretary_text(update, context))
    return context


def test_tapping_mytasks_reaches_the_command(monkeypatch: Any) -> None:
    """A ``📋 My Tasks`` tap runs ``cmd_mytasks`` like typing the command."""

    calls: list[list[str]] = []

    async def fake(update: Any, context: Any) -> None:
        calls.append(list(context.args or []))

    monkeypatch.setattr(bot_handlers, "cmd_mytasks", fake)
    drive_private(urgent.BTN_MYTASKS, make_services())

    assert calls == [[]]


def test_tapping_urgent_with_text_reaches_the_command(monkeypatch: Any) -> None:
    """A label plus inline argument forwards the words as command arguments."""

    calls: list[list[str]] = []

    async def fake(update: Any, context: Any) -> None:
        calls.append(list(context.args or []))

    monkeypatch.setattr(bot_handlers, "cmd_urgent", fake)
    drive_private(f"{BTN_URGENT} submit report", make_services())

    assert calls == [["submit", "report"]]


def test_command_mention_in_private_reaches_cmd_ask_cleanly(monkeypatch: Any) -> None:
    """``/ask@jumnuybot ...`` reaches ``cmd_ask`` with the mention stripped."""

    calls: list[list[str]] = []

    async def fake(update: Any, context: Any) -> None:
        calls.append(list(context.args or []))

    monkeypatch.setattr(bot_handlers, "cmd_ask", fake)
    services = make_services()

    drive_private("/ask@jumnuybot what is photosynthesis", services)

    assert calls == [["what", "is", "photosynthesis"]]
    assert services.db.list_tasks(user_id=USER) == []


def test_mention_for_another_bot_is_not_rewritten(monkeypatch: Any) -> None:
    """A command aimed at a different bot is never executed as ours.

    With free-form chat on (the default) such text is answered, never run as a
    command; this pins the delegation route to ``CHAT_FREE_TEXT=0``.
    """

    calls: list[list[str]] = []

    async def fake(update: Any, context: Any) -> None:
        calls.append(list(context.args or []))

    async def delegate(update: Any, context: Any) -> None:
        calls.append(["delegated"])

    monkeypatch.setattr(bot_handlers, "cmd_ask", fake)
    monkeypatch.setattr(bot_handlers, "on_private_message", delegate)

    drive_private(
        "/ask@otherbot what is photosynthesis",
        make_services(make_settings(chat_free_text=False)),
    )

    assert calls == [["delegated"]]


def test_secretary_intent_still_wins_for_plain_text() -> None:
    """Ordinary text keeps flowing through secretary detection."""

    services = make_services()
    drive_private("meeting with Dara tomorrow 3pm", services)

    rows = services.db.list_tasks(USER)
    assert len(rows) == 1
    assert secretary.detect_intent(
        "meeting with Dara tomorrow 3pm",
        now=NOW,
        tz="UTC",
        user_id=USER,
        db=services.db,
    ).kind in {"task", "reminder", "chat"}
