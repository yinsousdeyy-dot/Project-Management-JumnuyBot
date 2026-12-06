"""Offline tests for the digest wiring in the Telegram handler layer.

Covers the behaviour added on top of ``src/conversation_digest.py``: the
``/today``, ``/week`` and ``/month`` commands, the optional period argument,
the shared uncertainty note and natural-language digest phrases in groups and
private chats. Every scenario is offline: the database is in memory and the
bot is an :class:`unittest.mock.AsyncMock`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Message, Update, User

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings

BOT_ID = 999
BOT_USERNAME = "testbot"
ADMIN_ID = 1
STUDENT_ID = 500
CHAT_ID = -1001234567890
PRIVATE_CHAT_ID = STUDENT_ID


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings() -> Settings:
    """Return deterministic settings with one admin and no Rayu key."""

    return Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(ADMIN_ID,),
        bot_username=BOT_USERNAME,
        default_timezone="UTC",
        cache_ttl_seconds=60,
    )


def make_bot() -> AsyncMock:
    """Return an AsyncMock bot that knows its own id."""

    bot = AsyncMock()
    bot.id = BOT_ID
    return bot


def make_message(
    text: str,
    *,
    chat_id: int = CHAT_ID,
    message_id: int = 1,
    chat_type: str = "supergroup",
) -> Message:
    """Return a Telegram message shaped like a real update."""

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type, title="CS101" if chat_type != "private" else None),
        from_user=User(
            id=STUDENT_ID,
            first_name="Student",
            is_bot=False,
            username="student",
        ),
        text=text,
    )


def make_update(message: Message) -> Update:
    """Return an update carrying ``message``."""

    return Update(update_id=1, message=message)


def make_context(services: Any, *, args: list[str] | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=make_bot(),
        bot_data={"services": services},
        args=list(args or []),
        error=None,
    )


def sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text sent through the mocked bot."""

    return "".join(
        str(call.kwargs.get("text", ""))
        for call in context.bot.send_message.await_args_list
    )


def authorize(services: Any, chat_id: int = CHAT_ID) -> None:
    """Register and authorize a group through the real GroupConnector."""

    added = services.groups.on_bot_added(chat_id, "CS101", ADMIN_ID)
    assert added["status"] == "consent_required"
    granted = services.groups.on_authorize(chat_id, ADMIN_ID)
    assert granted["ok"] is True


def ingest_conflict(services: Any, chat_id: int = CHAT_ID) -> None:
    """Store two messages whose dates conflict, so the digest is uncertain."""

    now = datetime.now(timezone.utc).isoformat()
    services.ingestor.ingest(
        chat_id, 1, "Lab report submission deadline is 2026-12-01.", now
    )
    services.ingestor.ingest(
        chat_id, 2, "Lab report submission deadline moved to 2026-12-08.", now
    )


@pytest.fixture()
def services() -> Any:
    """Provide BotServices with a wired digest on an in-memory database."""

    database = Database(":memory:")
    built = build_services(make_settings(), db=database)
    try:
        yield built
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Composition root
# ---------------------------------------------------------------------------


def test_build_services_wires_a_conversation_digest(services: Any) -> None:
    """The digest is constructed with the shared database and summarizer."""

    assert services.digest is not None
    assert services.digest.db is services.db
    assert services.digest.summarizer is services.summarizer


# ---------------------------------------------------------------------------
# /today
# ---------------------------------------------------------------------------


def test_today_uses_the_digest_reply_with_stats_and_sources(services: Any) -> None:
    """``/today`` renders the digest body, its stats and cited sources."""

    authorize(services)
    ingest_conflict(services)
    context = make_context(services)
    update = make_update(make_message("/today", message_id=3))

    asyncio.run(bot_handlers.cmd_today(update, context))

    text = sent_text(context)
    assert "Conversation digest - today" in text
    assert "Messages: 2" in text
    assert "Sources:" in text
    assert "https://t.me/c/1234567890/1" in text


def test_today_appends_the_uncertainty_note_when_dates_conflict(services: Any) -> None:
    """The shared ``UNCERTAINTY_NOTE`` is appended once when ``uncertain``."""

    authorize(services)
    ingest_conflict(services)
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_today(make_update(make_message("/today", message_id=3)), context)
    )

    text = sent_text(context)
    assert "uncertain" in text.lower()
    assert text.count(bot_handlers.UNCERTAINTY_NOTE) == 1


def test_today_omits_the_note_when_dates_agree(services: Any) -> None:
    """A digest without conflicting dates carries no uncertainty note."""

    authorize(services)
    services.ingestor.ingest(
        CHAT_ID, 1, "The lab report is due on 2026-12-01.", datetime.now(timezone.utc).isoformat()
    )
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_today(make_update(make_message("/today", message_id=2)), context)
    )

    assert bot_handlers.UNCERTAINTY_NOTE not in sent_text(context)


def test_today_accepts_a_period_argument(services: Any) -> None:
    """``/today 3 days`` widens the window to a custom period."""

    authorize(services)
    context = make_context(services, args=["3", "days"])

    asyncio.run(
        bot_handlers.cmd_today(make_update(make_message("/today 3 days", message_id=3)), context)
    )

    assert "Conversation digest - the last 3 days" in sent_text(context)


def test_digest_command_ignores_arguments_that_name_no_period(services: Any) -> None:
    """``/week gibberish`` falls back to the command's own period."""

    authorize(services)
    context = make_context(services, args=["gibberish"])

    asyncio.run(
        bot_handlers.cmd_week(make_update(make_message("/week gibberish", message_id=3)), context)
    )

    assert "Conversation digest - this week" in sent_text(context)


# ---------------------------------------------------------------------------
# /week and /month
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("handler", "command", "period_label"),
    [
        (bot_handlers.cmd_week, "/week", "this week"),
        (bot_handlers.cmd_month, "/month", "this month"),
    ],
)
def test_week_and_month_render_their_own_period(
    services: Any, handler: Any, command: str, period_label: str
) -> None:
    """Each command answers the window it is named after, with sources."""

    authorize(services)
    ingest_conflict(services)
    context = make_context(services)

    asyncio.run(handler(make_update(make_message(command, message_id=3)), context))

    text = sent_text(context)
    assert f"Conversation digest - {period_label}" in text
    assert "Sources:" in text


def test_week_accepts_a_period_argument(services: Any) -> None:
    """``/week 2 weeks`` produces a custom 14-day window."""

    authorize(services)
    context = make_context(services, args=["2", "weeks"])

    asyncio.run(
        bot_handlers.cmd_week(make_update(make_message("/week 2 weeks", message_id=3)), context)
    )

    assert "Conversation digest - the last 14 days" in sent_text(context)


def test_week_refuses_an_unauthorized_group(services: Any) -> None:
    """``/week`` respects the same consent gate as ``/today``."""

    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_week(make_update(make_message("/week", message_id=3)), context)
    )

    assert "not authorized" in sent_text(context).lower()


def test_month_falls_back_to_the_summarizer_without_a_digest(services: Any) -> None:
    """A ``BotServices`` without a digest still answers ``/today`` safely.

    Week and month are digest-only features, so they say so instead of
    silently summarizing the wrong window.
    """

    services.digest = None
    authorize(services)
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_month(make_update(make_message("/month", message_id=3)), context)
    )

    assert "month digest is unavailable" in sent_text(context).lower()


# ---------------------------------------------------------------------------
# Natural-language routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase",
    [
        "conversation of today",
        "today's conversation",
        "summary of today",
        "conversation of this week",
        "conversation of the month",
    ],
)
def test_digest_phrase_detection(phrase: str) -> None:
    """Every supported phrase yields a period instead of a search query."""

    assert bot_handlers._digest_period(phrase) is not None


@pytest.mark.parametrize(
    "phrase",
    [
        "hello there",
        "what is the deadline?",
        "find the lab report",
        "conversation",
        "today",
        "this week",
    ],
)
def test_non_digest_text_is_not_a_period(phrase: str) -> None:
    """Ordinary questions, searches and bare words keep normal routing."""

    assert bot_handlers._digest_period(phrase) is None


def test_group_mention_with_digest_phrase_answers_with_the_digest(services: Any) -> None:
    """An addressed group message naming a period gets the digest, not search."""

    authorize(services)
    ingest_conflict(services)
    context = make_context(services)
    message = make_message(f"@{BOT_USERNAME} conversation of today", message_id=4)

    asyncio.run(bot_handlers.on_group_text(make_update(message), context))

    text = sent_text(context)
    assert "Conversation digest - today" in text
    assert "Top matches for" not in text


def test_private_digest_phrase_answers_with_the_digest(services: Any) -> None:
    """A private message naming a period gets the digest before search routing."""

    context = make_context(services)
    message = make_message(
        "summary of this week", chat_id=PRIVATE_CHAT_ID, chat_type="private", message_id=4
    )

    asyncio.run(bot_handlers.on_private_message(make_update(message), context))

    text = sent_text(context)
    assert "Conversation digest - this week" in text
    assert "Matches for" not in text
