"""Assignment re-sync when a group message is edited (SCRUM-47).

An edit used to rewrite only the stored message body, leaving the assignment
created from that message pinned to the retracted date -- so a reminder could
fire for a deadline the lecturer had already moved. These tests pin the
re-sync contract:

* a ``candidate`` follows the edit: title and due date are re-derived and a
  fresh confirmation card is posted exactly once, but only when the due date
  actually moved;
* a ``candidate`` whose new body names no deadline is deleted together with its
  reminders, and nothing is posted;
* a ``confirmed`` task is never changed silently: the chat gets one short
  notice naming the old and the new deadline (or saying the deadline is gone);
* an edit of a message that never produced an assignment stays silent.

Everything is offline: storage is ``Database(":memory:")`` and the bot is an
:class:`unittest.mock.AsyncMock`.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from telegram import Chat, Message, Update, User

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings

ADMIN_ID = 1
OWNER_ID = 500
CHAT_ID = -1001234567890
TZ_NAME = "Asia/Phnom_Penh"

ORIGINAL_TEXT = "homework submission due 28/12/2026 at 9am"
MOVED_TEXT = "homework submission due 30/12/2026 at 11am"
RETRACTED_TEXT = "homework is cancelled, no submission needed"
UNRELATED_TEXT = "Good morning everyone!"

MESSAGE_ID = 5
UNRELATED_MESSAGE_ID = 77


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings() -> Settings:
    """Return deterministic settings with one admin and no Rayu key."""

    return Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(ADMIN_ID,),
        bot_username="testbot",
        default_timezone=TZ_NAME,
        cache_ttl_seconds=60,
    )


def make_bot() -> AsyncMock:
    """Return an AsyncMock bot that knows its own id."""

    bot = AsyncMock()
    bot.id = 999
    return bot


def make_user(user_id: int = OWNER_ID) -> User:
    """Return a Telegram user."""

    return User(id=user_id, first_name="Owner", is_bot=False, username="owner")


def make_group_message(
    text: str,
    *,
    message_id: int = MESSAGE_ID,
    edit_date: datetime | None = None,
    chat_id: int = CHAT_ID,
) -> Message:
    """Return a fresh group message shaped like a real Telegram update."""

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="supergroup", title="CS101"),
        from_user=make_user(),
        text=text,
        edit_date=edit_date,
    )


def make_update(message: Message, bot: AsyncMock) -> Update:
    """Return an update carrying ``message`` as a new message."""

    update = Update(update_id=1, message=message)
    update.set_bot(bot)
    return update


def make_edit_update(message: Message, bot: AsyncMock) -> Update:
    """Return an update carrying ``message`` as ``edited_message``."""

    update = Update(update_id=2, edited_message=message)
    update.set_bot(bot)
    return update


def make_context(services: Any) -> SimpleNamespace:
    """Return a handler context backed by ``services`` and a fresh bot."""

    return SimpleNamespace(
        bot=make_bot(), bot_data={"services": services}, args=[], error=None
    )


def authorize(services: Any) -> None:
    """Register and authorize the group through the real GroupConnector."""

    services.groups.on_bot_added(CHAT_ID, "CS101", ADMIN_ID)
    assert services.groups.on_authorize(CHAT_ID, ADMIN_ID)["ok"] is True


def local_stamp(value: str) -> str:
    """Render a stored UTC due date in the configured zone as YYYY-MM-DD HH:MM."""

    return datetime.fromisoformat(value).astimezone(ZoneInfo(TZ_NAME)).strftime(
        "%Y-%m-%d %H:%M"
    )


@pytest.fixture()
def services() -> Any:
    """Provide BotServices on an isolated in-memory database."""

    database = Database(":memory:")
    try:
        yield build_services(make_settings(), db=database)
    finally:
        database.close()


def seed_candidate(
    services: Any, text: str = ORIGINAL_TEXT, *, message_id: int = MESSAGE_ID
) -> int:
    """Store one candidate from ``text`` through the real group handler."""

    authorize(services)
    context = make_context(services)
    asyncio.run(
        bot_handlers.on_group_text(
            make_update(make_group_message(text, message_id=message_id), context.bot),
            context,
        )
    )
    rows = services.db.list_assignments(chat_id=CHAT_ID)
    assert len(rows) == 1
    assert rows[0]["status"] == "candidate"
    return int(rows[0]["id"])


def run_edit(services: Any, text: str, *, message_id: int = MESSAGE_ID) -> SimpleNamespace:
    """Deliver an edit of ``message_id`` and return the recording context."""

    context = make_context(services)
    asyncio.run(
        bot_handlers.on_edited_message(
            make_edit_update(make_group_message(text, message_id=message_id), context.bot),
            context,
        )
    )
    return context


# ---------------------------------------------------------------------------
# candidate: follows the edit
# ---------------------------------------------------------------------------


def test_candidate_edit_updates_row_and_resends_one_card(services: Any) -> None:
    """A moved candidate deadline is rewritten and re-confirmed exactly once."""

    assignment_id = seed_candidate(services)

    context = run_edit(services, MOVED_TEXT)

    rows = services.db.list_assignments(chat_id=CHAT_ID)
    assert len(rows) == 1
    row = rows[0]
    assert int(row["id"]) == assignment_id
    assert row["status"] == "candidate"
    assert local_stamp(row["due_date"]) == "2026-12-30 11:00"

    calls = context.bot.send_message.await_args_list
    assert len(calls) == 1
    assert calls[0].kwargs["chat_id"] == CHAT_ID
    assert "Possible deadline detected" in calls[0].kwargs["text"]
    assert "30 Dec 2026" in calls[0].kwargs["text"]

    buttons = calls[0].kwargs["reply_markup"].inline_keyboard[0]
    assert [button.callback_data for button in buttons] == [
        f"task:confirm:{assignment_id}",
        f"task:edit:{assignment_id}",
        f"task:dismiss:{assignment_id}",
    ]


def test_candidate_edit_without_deadline_deletes_row_and_reminders(
    services: Any,
) -> None:
    """A retracted deadline removes the candidate and never nags."""

    assignment_id = seed_candidate(services)
    services.db.add_reminder(assignment_id, OWNER_ID, "2026-12-28T02:00:00+00:00")

    context = run_edit(services, RETRACTED_TEXT)

    assert services.db.list_assignments(chat_id=CHAT_ID) == []
    assert services.db.get_assignment(assignment_id) is None
    assert services.db.list_reminders() == []
    assert context.bot.send_message.await_args_list == []


# ---------------------------------------------------------------------------
# confirmed: notice only, never a silent rewrite
# ---------------------------------------------------------------------------


def test_confirmed_edit_leaves_row_untouched_and_notifies_once(services: Any) -> None:
    """A confirmed task keeps its reminder and the chat gets one notice."""

    assignment_id = seed_candidate(services)
    ok, _ = services.assignments.confirm_task(assignment_id, OWNER_ID, CHAT_ID)
    assert ok is True
    before = services.db.get_assignment(assignment_id)
    reminders_before = services.db.list_reminders()

    context = run_edit(services, MOVED_TEXT)

    after = services.db.get_assignment(assignment_id)
    assert after["status"] == "confirmed"
    assert after["title"] == before["title"]
    assert after["due_date"] == before["due_date"]
    assert local_stamp(after["due_date"]) == "2026-12-28 09:00"
    assert services.db.list_reminders() == reminders_before

    calls = context.bot.send_message.await_args_list
    assert len(calls) == 1
    text = calls[0].kwargs["text"]
    assert "28 Dec 2026" in text
    assert "30 Dec 2026" in text
    assert f"#{assignment_id}" in text
    # These are the affordances that actually exist: the /remind command and
    # the inline Edit button (there is no /edit command in this bot).
    assert f"/remind {assignment_id}" in text
    assert "\u270f\ufe0f" in text
    assert calls[0].kwargs.get("reply_markup") is None


def test_confirmed_edit_without_deadline_keeps_old_reminder_and_says_so(
    services: Any,
) -> None:
    """A retracted deadline on a confirmed task warns instead of rescheduling."""

    assignment_id = seed_candidate(services)
    ok, _ = services.assignments.confirm_task(assignment_id, OWNER_ID, CHAT_ID)
    assert ok is True
    before = services.db.get_assignment(assignment_id)

    context = run_edit(services, RETRACTED_TEXT)

    after = services.db.get_assignment(assignment_id)
    assert after["due_date"] == before["due_date"]
    assert after["title"] == before["title"]
    assert services.db.list_reminders()

    calls = context.bot.send_message.await_args_list
    assert len(calls) == 1
    text = calls[0].kwargs["text"]
    assert "no longer mentions a deadline" in text
    assert "28 Dec 2026" in text


# ---------------------------------------------------------------------------
# unrelated messages stay silent
# ---------------------------------------------------------------------------


def test_edit_of_message_without_assignment_creates_nothing(services: Any) -> None:
    """An edit must never manufacture an assignment for an unrelated message."""

    authorize(services)
    services.ingestor.ingest(
        CHAT_ID,
        UNRELATED_MESSAGE_ID,
        UNRELATED_TEXT,
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )

    context = run_edit(services, MOVED_TEXT, message_id=UNRELATED_MESSAGE_ID)

    assert services.db.list_assignments(chat_id=CHAT_ID) == []
    assert context.bot.send_message.await_args_list == []


# ---------------------------------------------------------------------------
# title is re-derived, not copied verbatim
# ---------------------------------------------------------------------------


def test_edit_title_is_rederived_without_the_date_phrase(services: Any) -> None:
    """The stored title loses the old date phrase after the edit."""

    seed_candidate(services, "Submit the lab report due 28/12/2026 at 9am")
    assert "28/12/2026" in services.db.list_assignments(chat_id=CHAT_ID)[0]["title"]

    run_edit(services, "Submit the lab report due 30/12/2026 at 11am")

    row = services.db.list_assignments(chat_id=CHAT_ID)[0]
    assert row["title"] == "Submit the lab report"
    assert "30/12/2026" not in row["title"]
    assert "due" not in row["title"].lower()


def test_edit_that_keeps_the_due_date_updates_title_without_a_card(
    services: Any,
) -> None:
    """A title-only edit rewrites the title but does not re-prompt the group."""

    seed_candidate(services, "Submit the lab report due 28/12/2026 at 9am")

    context = run_edit(services, "Submit the final lab report due 28/12/2026 at 9am")

    row = services.db.list_assignments(chat_id=CHAT_ID)[0]
    assert row["title"] == "Submit the final lab report"
    assert local_stamp(row["due_date"]) == "2026-12-28 09:00"
    assert context.bot.send_message.await_args_list == []


def test_candidate_due_date_unchanged_in_edit_state(services: Any) -> None:
    """The re-synced row keeps pointing at the edited message (idempotent links)."""

    assignment_id = seed_candidate(services)
    run_edit(services, MOVED_TEXT)

    row = services.db.get_assignment(assignment_id)
    assert row is not None
    assert int(row["source_chat_id"]) == CHAT_ID
    assert int(row["source_message_id"]) == MESSAGE_ID
    assert row["status"] == "candidate"
    assert isinstance(datetime.fromisoformat(row["due_date"]).date(), date)
