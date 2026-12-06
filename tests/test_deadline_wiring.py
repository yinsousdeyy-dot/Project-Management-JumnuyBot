"""Offline tests for the deadline-detection wiring in the group flow (D-03).

``AssignmentManager.detect_from_message`` existed but had no runtime caller.
These tests pin the new human-in-the-loop path end to end:

* an authorized group message naming a deadline creates exactly one candidate
  row and sends exactly one prompt carrying three inline buttons;
* duplicates create nothing and ping nobody;
* unauthorized groups create nothing;
* messages older than ten minutes are recorded but never pinged;
* the confirm/edit/dismiss callbacks respect task ownership;
* ``register_handlers`` wires the callback handler without disturbing the
  command/handler snapshot asserted by ``tests/test_bot_handlers.py``.

Every scenario is offline: storage is ``Database(":memory:")`` and the bot is an
:class:`unittest.mock.AsyncMock`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import CallbackQuery, Chat, Message, Update, User

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings

BOT_ID = 999
BOT_USERNAME = "testbot"
ADMIN_ID = 1
OWNER_ID = 500
STRANGER_ID = 501
CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009876543210

DEADLINE_TEXT = "Reminder: assignment 3 report is due 12 Dec 2026"


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings() -> Settings:
    """Return deterministic settings with one admin and no Rayu key."""

    return Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(ADMIN_ID,),
        bot_username=BOT_USERNAME,
        default_timezone="Asia/Phnom_Penh",
        cache_ttl_seconds=60,
    )


def make_bot() -> AsyncMock:
    """Return an AsyncMock bot that knows its own id."""

    bot = AsyncMock()
    bot.id = BOT_ID
    return bot


def make_user(user_id: int = OWNER_ID, *, is_bot: bool = False) -> User:
    """Return a Telegram user for ``user_id``."""

    return User(
        id=user_id,
        first_name="Owner" if user_id == OWNER_ID else "Stranger",
        is_bot=is_bot,
        username="owner" if user_id == OWNER_ID else "stranger",
    )


def make_group_message(
    text: str = DEADLINE_TEXT,
    *,
    message_id: int = 1,
    chat_id: int = CHAT_ID,
    age: timedelta | None = None,
    user: User | None = None,
) -> Message:
    """Return a group message dated ``age`` before now (fresh when omitted)."""

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc) - (age or timedelta(0)),
        chat=Chat(id=chat_id, type="supergroup", title="CS101"),
        from_user=user if user is not None else make_user(),
        text=text,
    )


def make_update(message: Message) -> Update:
    """Return an update carrying ``message``."""

    return Update(update_id=1, message=message)


def make_callback_update(
    actor_id: int, data: str, bot: AsyncMock, *, chat_id: int = CHAT_ID
) -> Update:
    """Return an update for one deadline inline button press."""

    prompt = Message(
        message_id=77,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="supergroup", title="CS101"),
        from_user=make_user(BOT_ID, is_bot=True),
        text="Possible deadline detected",
    )
    query = CallbackQuery(
        id="callback-1",
        from_user=make_user(actor_id),
        chat_instance="chat-instance",
        message=prompt,
        data=data,
    )
    prompt.set_bot(bot)
    query.set_bot(bot)
    update = Update(update_id=2, callback_query=query)
    update.set_bot(bot)
    return update


def make_context(services: Any, *, bot: AsyncMock | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=bot or make_bot(), bot_data={"services": services}, args=[], error=None
    )


def authorize(services: Any, chat_id: int = CHAT_ID) -> None:
    """Register and authorize a group through the real GroupConnector."""

    assert services.groups.on_bot_added(chat_id, "CS101", ADMIN_ID)["status"] == (
        "consent_required"
    )
    assert services.groups.on_authorize(chat_id, ADMIN_ID)["ok"] is True


def deadline_prompts(context: SimpleNamespace) -> list[Any]:
    """Return only the bot calls that carried an inline keyboard."""

    return [
        call
        for call in context.bot.send_message.await_args_list
        if call.kwargs.get("reply_markup") is not None
    ]


def candidates(services: Any) -> list[dict[str, Any]]:
    """Return every assignment row stored for ``CHAT_ID``."""

    return services.db.list_assignments(chat_id=CHAT_ID)


@pytest.fixture()
def services() -> Any:
    """Provide BotServices on an isolated in-memory database."""

    database = Database(":memory:")
    built = build_services(make_settings(), db=database)
    try:
        yield built
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Detection -> one prompt, three buttons
# ---------------------------------------------------------------------------


def test_group_deadline_creates_one_candidate_and_one_prompt(services: Any) -> None:
    """An authorized group deadline stores one candidate and pings once."""

    authorize(services)
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_group_text(make_update(make_group_message()), context)
    )

    rows = candidates(services)
    assert len(rows) == 1
    assert rows[0]["status"] == "candidate"
    assert rows[0]["source_message_id"] == 1

    prompts = deadline_prompts(context)
    assert len(prompts) == 1
    assert prompts[0].kwargs["chat_id"] == CHAT_ID
    assert "Possible deadline detected" in prompts[0].kwargs["text"]

    buttons = prompts[0].kwargs["reply_markup"].inline_keyboard[0]
    assert [button.callback_data for button in buttons] == [
        f"task:confirm:{rows[0]['id']}",
        f"task:edit:{rows[0]['id']}",
        f"task:dismiss:{rows[0]['id']}",
    ]


def test_due_time_is_rendered_in_the_default_timezone(services: Any) -> None:
    """The prompt shows the deadline in ``default_timezone``, not raw UTC."""

    authorize(services)
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_group_text(make_update(make_group_message()), context)
    )

    row = candidates(services)[0]
    expected = datetime.fromisoformat(row["due_date"]).astimezone(
        bot_handlers._local_timezone("Asia/Phnom_Penh")
    )
    prompt = deadline_prompts(context)[0].kwargs["text"]
    assert expected.strftime("%a %d %b %Y %H:%M") in prompt
    assert row["due_date"] not in prompt


def test_duplicate_group_message_creates_nothing(services: Any) -> None:
    """Replaying the same Telegram message creates no row and sends no prompt."""

    authorize(services)
    message = make_group_message()

    first = make_context(services)
    asyncio.run(bot_handlers.on_group_text(make_update(message), first))
    assert len(candidates(services)) == 1

    second = make_context(services)
    asyncio.run(bot_handlers.on_group_text(make_update(message), second))

    assert len(candidates(services)) == 1
    assert deadline_prompts(second) == []


def test_unauthorized_group_creates_nothing(services: Any) -> None:
    """A group that never granted consent stores no candidate and gets no ping."""

    services.groups.on_bot_added(CHAT_ID, "CS101", ADMIN_ID)
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_group_text(make_update(make_group_message()), context)
    )

    assert services.db.list_assignments(chat_id=CHAT_ID) == []
    assert context.bot.send_message.await_args_list == []


def test_old_message_is_recorded_but_never_pinged(services: Any) -> None:
    """History older than ten minutes is detected silently, with no prompt."""

    authorize(services)
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_group_text(
            make_update(make_group_message(age=timedelta(minutes=11))), context
        )
    )

    rows = candidates(services)
    assert len(rows) == 1
    assert rows[0]["status"] == "candidate"
    assert deadline_prompts(context) == []


def test_non_deadline_chatter_creates_nothing(services: Any) -> None:
    """Ordinary group chatter is ingested but never treated as a deadline."""

    authorize(services)
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_group_text(
            make_update(make_group_message("Good morning everyone!")), context
        )
    )

    assert candidates(services) == []
    assert deadline_prompts(context) == []


# ---------------------------------------------------------------------------
# Confirm / dismiss / edit callbacks
# ---------------------------------------------------------------------------


def _seed_candidate(services: Any) -> int:
    """Store one fresh candidate deadline and return its assignment id."""

    authorize(services)
    asyncio.run(
        bot_handlers.on_group_text(
            make_update(make_group_message()), make_context(services)
        )
    )
    return int(candidates(services)[0]["id"])


def test_confirm_callback_by_owner_confirms_and_schedules_reminder(
    services: Any,
) -> None:
    """The task owner confirms a candidate, which schedules a reminder."""

    assignment_id = _seed_candidate(services)
    bot = make_bot()
    context = make_context(services, bot=bot)

    asyncio.run(
        bot_handlers.on_task_action(
            make_callback_update(OWNER_ID, f"task:confirm:{assignment_id}", bot),
            context,
        )
    )

    row = services.db.get_assignment(assignment_id)
    assert row["status"] == "confirmed"
    assert bot.answer_callback_query.await_args.kwargs["show_alert"] is False
    assert services.db.list_reminders(user_id=OWNER_ID)

    edit = bot.edit_message_text.await_args
    assert edit is not None
    assert "confirmed" in edit.kwargs["text"]
    # An empty keyboard is what removes the old inline buttons.
    assert not edit.kwargs["reply_markup"].inline_keyboard


def test_dismiss_callback_by_owner_dismisses(services: Any) -> None:
    """The owner can dismiss a false-positive candidate."""

    assignment_id = _seed_candidate(services)
    bot = make_bot()

    asyncio.run(
        bot_handlers.on_task_action(
            make_callback_update(OWNER_ID, f"task:dismiss:{assignment_id}", bot),
            make_context(services, bot=bot),
        )
    )

    assert services.db.get_assignment(assignment_id)["status"] == "dismissed"
    assert bot.answer_callback_query.await_args.kwargs["show_alert"] is False
    edit = bot.edit_message_text.await_args
    assert edit is not None
    assert "dismissed" in edit.kwargs["text"]
    assert not edit.kwargs["reply_markup"].inline_keyboard


def test_stranger_cannot_confirm_or_dismiss(services: Any) -> None:
    """A non-owner non-admin in another group chat is denied and changes nothing."""

    assignment_id = _seed_candidate(services)

    confirm_bot = make_bot()
    asyncio.run(
        bot_handlers.on_task_action(
            make_callback_update(
                STRANGER_ID,
                f"task:confirm:{assignment_id}",
                confirm_bot,
                chat_id=OTHER_CHAT_ID,
            ),
            make_context(services, bot=confirm_bot),
        )
    )
    assert services.db.get_assignment(assignment_id)["status"] == "candidate"
    assert confirm_bot.answer_callback_query.await_args.kwargs["show_alert"] is True
    assert confirm_bot.edit_message_text.await_args is None

    dismiss_bot = make_bot()
    asyncio.run(
        bot_handlers.on_task_action(
            make_callback_update(
                STRANGER_ID,
                f"task:dismiss:{assignment_id}",
                dismiss_bot,
                chat_id=OTHER_CHAT_ID,
            ),
            make_context(services, bot=dismiss_bot),
        )
    )
    assert services.db.get_assignment(assignment_id)["status"] == "candidate"
    assert dismiss_bot.answer_callback_query.await_args.kwargs["show_alert"] is True
    assert dismiss_bot.edit_message_text.await_args is None


def test_edit_callback_answers_with_an_alert_and_changes_nothing(
    services: Any,
) -> None:
    """Edit is a deliberate stub: one alert, no state change, no message edit."""

    assignment_id = _seed_candidate(services)
    bot = make_bot()

    asyncio.run(
        bot_handlers.on_task_action(
            make_callback_update(OWNER_ID, f"task:edit:{assignment_id}", bot),
            make_context(services, bot=bot),
        )
    )

    assert services.db.get_assignment(assignment_id)["status"] == "candidate"
    assert bot.answer_callback_query.await_count == 1
    assert bot.answer_callback_query.await_args.kwargs["show_alert"] is True
    assert bot.edit_message_text.await_args is None


def test_unknown_callback_data_answers_once_without_work(services: Any) -> None:
    """A non-matching callback payload is acknowledged and otherwise ignored."""

    bot = make_bot()

    asyncio.run(
        bot_handlers.on_task_action(
            make_callback_update(OWNER_ID, "task:confirm:abc", bot),
            make_context(services, bot=bot),
        )
    )

    assert bot.answer_callback_query.await_count == 1
    assert bot.edit_message_text.await_args is None


def test_prompt_alert_text_stays_under_telegram_limit() -> None:
    """Alerts are clamped so a long task title can never break ``answer``."""

    assert len(bot_handlers._alert_text("x" * 500)) == 200
    assert bot_handlers._alert_text("  done  ") == "done"
    assert bot_handlers._alert_text("") == "Done."


# ---------------------------------------------------------------------------
# Handler registration
# ---------------------------------------------------------------------------


class FakeApplication:
    """Minimal recorder implementing the Application handler API."""

    def __init__(self) -> None:
        self.handlers: list[Any] = []
        self.error_handlers: list[Any] = []

    def add_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def add_error_handler(self, handler: Any) -> None:
        self.error_handlers.append(handler)


def test_register_handlers_adds_the_task_callback_handler() -> None:
    """The deadline callback handler is registered with its own pattern.

    ``tests/test_bot_handlers.py`` owns the exact command/handler snapshot; this
    test records only the delta D-03 adds so both can coexist.
    """

    app = FakeApplication()
    bot_handlers.register_handlers(app)

    task_handlers = [
        handler
        for handler in app.handlers
        if isinstance(handler, bot_handlers.CallbackQueryHandler)
        and handler.callback is bot_handlers.on_task_action
    ]
    assert len(task_handlers) == 1
    assert task_handlers[0].pattern.pattern == bot_handlers._TASK_PATTERN

    approve_index = next(
        index
        for index, handler in enumerate(app.handlers)
        if handler.callback is bot_handlers.on_approve
    )
    assert app.handlers[approve_index + 1] is task_handlers[0]
