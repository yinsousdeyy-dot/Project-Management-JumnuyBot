"""Offline tests for the secretary handlers wired into ``bot_handlers``.

The assistant route is spied with a fake ``on_private_message`` so delegation
can be asserted without any AI client or network access.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from telegram import Chat, InlineKeyboardMarkup, Message, Update, User

from src import bot_handlers, secretary
from src.automations import AutomationEngine
from src.bot_services import build_services
from src.config import Database, Settings
from src.follow_ups import FollowUpManager

USER = 500
NOW = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings with the secretary enabled."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "default_timezone": "UTC",
        "secretary_mode": True,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_services(settings: Settings | None = None) -> Any:
    """Build BotServices over an isolated in-memory database."""

    return build_services(
        settings or make_settings(), db=Database(":memory:")
    )


def make_message(
    text: str | None = None,
    *,
    message_id: int = 1,
) -> Message:
    """Return a private-chat message shaped like a real update."""

    return Message(
        message_id=message_id,
        date=NOW,
        chat=Chat(id=USER, type="private"),
        from_user=User(id=USER, first_name="Student", is_bot=False),
        text=text,
    )


def make_context(services: Any, *, args: list[str] | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    bot = AsyncMock()
    bot.id = 999
    return SimpleNamespace(
        bot=bot,
        bot_data={"services": services},
        args=list(args or []),
        error=None,
    )


def sent(context: SimpleNamespace) -> list[dict[str, Any]]:
    """Return every ``send_message`` call's keyword arguments."""

    return [dict(call.kwargs) for call in context.bot.send_message.await_args_list]


def delegate_spy(monkeypatch: Any) -> list[Any]:
    """Replace ``on_private_message`` with a recording async stub."""

    calls: list[Any] = []

    async def fake(update: Any, ctx: Any) -> None:
        calls.append(update)

    monkeypatch.setattr(bot_handlers, "on_private_message", fake)
    return calls


def drive(text: str, services: Any, *, message_id: int = 1) -> tuple[SimpleNamespace, list[Any]]:
    """Run ``on_secretary_text`` for one private message and return its traffic."""

    context = make_context(services)
    update = Update(update_id=message_id, message=make_message(text, message_id=message_id))
    asyncio.run(bot_handlers.on_secretary_text(update, context))
    return context, sent(context)


# ---------------------------------------------------------------------------
# Capture and confirmation
# ---------------------------------------------------------------------------


def test_task_capture_shows_a_card_and_keeps_the_row_candidate(monkeypatch: Any) -> None:
    """A capture prompts for confirmation and never auto-confirms."""

    calls = delegate_spy(monkeypatch)
    services = make_services()

    _context, messages = drive("meeting with Dara tomorrow 3pm", services)

    assert calls == []
    rows = services.db.list_tasks(USER)
    assert len(rows) == 1
    assert rows[0]["status"] == "candidate"
    assert rows[0]["owner_user_id"] == USER
    assert rows[0]["source_message_id"] == 1

    assert len(messages) == 1
    assert "confirm" in messages[0]["text"].lower()
    assert messages[0]["parse_mode"] == "HTML"
    markup = messages[0]["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    assert markup.inline_keyboard[0][0].callback_data.startswith("task:confirm:")


def test_reminder_capture_keeps_the_prefix_out_of_the_title(monkeypatch: Any) -> None:
    """``remind me to`` becomes a candidate with the bare action as title."""

    delegate_spy(monkeypatch)
    services = make_services()

    _context, messages = drive("remind me to call Sok friday", services)

    rows = services.db.list_tasks(USER)
    assert [row["title"] for row in rows] == ["call Sok"]
    assert rows[0]["status"] == "candidate"
    assert len(messages) == 1


def test_follow_up_capture_uses_the_follow_up_card(monkeypatch: Any) -> None:
    """The reply trigger stores a follow-up and renders its own card."""

    delegate_spy(monkeypatch)
    services = make_services()

    _context, messages = drive(
        "remind me to reply to @dara about the lab report by friday", services
    )

    assert services.db.list_tasks(USER) == []
    active = FollowUpManager(services.db, services.settings).list_active(USER)
    assert len(active) == 1
    assert active[0]["subject"] == "lab report"
    assert len(messages) == 1
    callbacks = [
        button.callback_data
        for row in messages[0]["reply_markup"].inline_keyboard
        for button in row
        if button.callback_data
    ]
    assert any(data.startswith("fu:done:") for data in callbacks)


def test_automation_capture_creates_the_rule(monkeypatch: Any) -> None:
    """A recurring sentence stores an automation and summarises it."""

    delegate_spy(monkeypatch)
    services = make_services()

    _context, messages = drive(
        "every monday 8am send me this week's deadlines", services
    )

    engine = AutomationEngine(services.db, services.settings)
    rules = engine.list(USER)
    assert len(rules) == 1
    assert len(messages) == 1
    assert "automation" in messages[0]["text"].lower()


# ---------------------------------------------------------------------------
# Listing and one-line actions
# ---------------------------------------------------------------------------


def test_list_formats_owned_tasks_with_source_links(monkeypatch: Any) -> None:
    """``what's on this week`` lists only the caller's tasks, with a link."""

    delegate_spy(monkeypatch)
    services = make_services()
    services.db.add_assignment(
        "Lab report",
        "2026-12-11T23:59:00+00:00",
        source_chat_id=-1001234567890,
        source_message_id=42,
        owner_user_id=USER,
        status="confirmed",
    )

    _context, messages = drive("what's on this week", services)

    assert len(messages) == 1
    body = messages[0]["text"]
    assert "Lab report" in body
    assert "t.me/c/1234567890/42" in body


def test_list_without_tasks_says_so(monkeypatch: Any) -> None:
    """An empty list is reported instead of an empty message."""

    delegate_spy(monkeypatch)
    services = make_services()

    _context, messages = drive("my tasks", services)

    assert len(messages) == 1
    assert messages[0]["text"].strip()


def test_done_completes_the_latest_task(monkeypatch: Any) -> None:
    """``done`` closes the newest still-open task and confirms in one line."""

    delegate_spy(monkeypatch)
    services = make_services()
    older = services.db.add_assignment(
        "Old task", "2026-12-07T10:00:00+00:00", owner_user_id=USER, status="confirmed"
    )
    newest = services.db.add_assignment(
        "Newest task", "2026-12-09T10:00:00+00:00", owner_user_id=USER, status="confirmed"
    )

    _context, messages = drive("done", services)

    assert services.db.get_assignment(newest)["status"] == "done"
    assert services.db.get_assignment(older)["status"] == "confirmed"
    assert len(messages) == 1
    assert "done" in messages[0]["text"].lower()


def test_done_without_tasks_says_nothing_to_close(monkeypatch: Any) -> None:
    """``done`` with an empty plate is answered, not ignored."""

    delegate_spy(monkeypatch)
    services = make_services()

    _context, messages = drive("done", services)

    assert len(messages) == 1


def test_dismiss_targets_a_candidate(monkeypatch: Any) -> None:
    """``dismiss`` closes the newest candidate instead of completing a task."""

    delegate_spy(monkeypatch)
    services = make_services()
    candidate = services.db.add_assignment(
        "Possible deadline",
        "2026-12-08T10:00:00+00:00",
        owner_user_id=USER,
        status="candidate",
    )

    _context, messages = drive("dismiss", services)

    assert services.db.get_assignment(candidate)["status"] == "dismissed"
    assert len(messages) == 1


def test_reply_marks_the_active_follow_up(monkeypatch: Any) -> None:
    """``reply`` closes the newest active follow-up."""

    delegate_spy(monkeypatch)
    services = make_services()
    manager = FollowUpManager(services.db, services.settings)
    row = manager.create_from_text(
        USER, "remind me to reply to @dara about the lab report", NOW
    )

    _context, messages = drive("reply", services)

    assert manager.list_active(USER) == []
    assert services.db.query(
        "SELECT state FROM follow_ups WHERE id = ?", (row["id"],)
    )[0]["state"] == "replied"
    assert len(messages) == 1


def test_snooze_moves_the_active_follow_up_forward(monkeypatch: Any) -> None:
    """``snooze 2h`` re-arms the follow-up instead of closing it."""

    delegate_spy(monkeypatch)
    services = make_services()
    manager = FollowUpManager(services.db, services.settings)
    row = manager.create_from_text(
        USER, "remind me to reply to @dara about the lab report", NOW
    )

    _context, messages = drive("snooze 2h", services)

    stored = manager.get_follow_up(USER, row["id"])
    assert stored is not None and stored["state"] == "snoozed"
    assert len(messages) == 1


def test_chat_is_delegated_to_the_assistant(monkeypatch: Any) -> None:
    """Ordinary questions keep the existing assistant route.

    With free-form chat on (the default) a ``chat`` intent is answered here;
    this pins the delegation path to ``CHAT_FREE_TEXT=0``.
    """

    calls = delegate_spy(monkeypatch)
    services = make_services(make_settings(chat_free_text=False))
    context = make_context(services)
    update = Update(update_id=9, message=make_message("what is photosynthesis"))

    asyncio.run(bot_handlers.on_secretary_text(update, context))

    assert calls == [update]
    assert sent(context) == []


# ---------------------------------------------------------------------------
# Enablement
# ---------------------------------------------------------------------------


def test_disabled_user_is_delegated_without_capture(monkeypatch: Any) -> None:
    """``SECRETARY_MODE=off`` leaves every private message to the assistant."""

    calls = delegate_spy(monkeypatch)
    services = make_services(make_settings(secretary_mode=False))

    _context, messages = drive("meeting with Dara tomorrow 3pm", services)

    assert len(calls) == 1
    assert messages == []
    assert services.db.list_tasks(USER) == []


def test_sec_off_then_text_delegates(monkeypatch: Any) -> None:
    """``/sec off`` disables capture for the very next message."""

    calls = delegate_spy(monkeypatch)
    services = make_services()
    context = make_context(services, args=["off"])
    update = Update(update_id=10, message=make_message("/sec off"))

    asyncio.run(bot_handlers.cmd_secretary(update, context))

    assert not secretary.is_enabled(services.db, USER, services.settings)
    assert "off" in sent(context)[0]["text"].lower()

    _ctx, messages = drive(
        "meeting with Dara tomorrow 3pm", services, message_id=11
    )
    assert len(calls) == 1
    assert messages == []


def test_sec_on_reenables_capture(monkeypatch: Any) -> None:
    """``/sec on`` restores capture after it was turned off."""

    delegate_spy(monkeypatch)
    services = make_services()
    secretary.set_enabled(services.db, USER, False)
    context = make_context(services, args=["on"])

    asyncio.run(
        bot_handlers.cmd_secretary(
            Update(update_id=12, message=make_message("/sec on")), context
        )
    )

    assert secretary.is_enabled(services.db, USER, services.settings)
    assert "on" in sent(context)[0]["text"].lower()


def test_sec_status_reports_state_and_language(monkeypatch: Any) -> None:
    """``/sec status`` reports on/off plus the resolved language."""

    delegate_spy(monkeypatch)
    services = make_services()
    context = make_context(services, args=["status"])

    asyncio.run(
        bot_handlers.cmd_secretary(
            Update(update_id=13, message=make_message("/sec status")), context
        )
    )

    body = sent(context)[0]["text"].lower()
    assert "on" in body
    assert "en" in body


def test_sec_status_without_argument_reports(monkeypatch: Any) -> None:
    """Bare ``/sec`` behaves like ``/sec status``."""

    delegate_spy(monkeypatch)
    services = make_services()
    context = make_context(services)
    update = Update(update_id=14, message=make_message("/sec"))

    asyncio.run(bot_handlers.cmd_secretary(update, context))

    assert len(sent(context)) == 1


def test_registration_adds_the_secretary_commands() -> None:
    """``/sec`` and ``/secretary`` are registered once as one handler."""

    class Recorder:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []
            self.job_queue = None

        def add_handler(self, handler: Any, group: int = 0) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    app = Recorder()
    bot_handlers.register_handlers(app)

    matches = [
        handler
        for handler in app.handlers
        if isinstance(handler, type(app.handlers[0]))
        and getattr(handler, "commands", None)
        and {"sec", "secretary"} & set(handler.commands)
    ]
    assert len(matches) == 1
    assert set(matches[0].commands) == {"sec", "secretary"}
