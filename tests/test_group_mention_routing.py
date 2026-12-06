"""Offline tests for @mention shortcut routing in group text (SCRUM-47).

A typed ``@bot <keyword> ...`` mention must run the same engine as the
matching command instead of falling back to a plain group search. Every
scenario runs on an in-memory database with a mocked bot; no network access.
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
from src.bot_services import BotServices, build_services
from src.config import Database, Settings

BOT_ID = 999
BOT_USERNAME = "testbot"
ADMIN_ID = 1
STUDENT_ID = 500
CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009876543210

#: Every engine a mention shortcut may reach.
ENGINES = (
    "cmd_ask",
    "cmd_search",
    "cmd_today",
    "cmd_recap",
    "cmd_assignments",
    "cmd_mytasks",
)


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings() -> Settings:
    """Return deterministic settings with one admin and a bot username."""

    return Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(ADMIN_ID,),
        bot_username=BOT_USERNAME,
        cache_ttl_seconds=60,
    )


def make_bot() -> AsyncMock:
    """Return a mocked bot that knows its own id."""

    bot = AsyncMock()
    bot.id = BOT_ID
    return bot


def make_user(user_id: int = STUDENT_ID) -> User:
    """Return a Telegram user shaped like a group member."""

    return User(id=user_id, first_name="Student", is_bot=False, username="student")


def make_message(
    text: str, *, chat_id: int = CHAT_ID, message_id: int = 1
) -> Message:
    """Return a group message carrying ``text``."""

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="supergroup", title="CS101"),
        from_user=make_user(),
        text=text,
    )


def make_update(message: Message) -> Update:
    """Return an update carrying ``message``."""

    return Update(update_id=1, message=message)


def make_context(services: Any) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=make_bot(),
        bot_data={"services": services},
        args=[],
        error=None,
    )


def sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text sent through the mocked bot."""

    return "".join(
        str(call.kwargs.get("text", ""))
        for call in context.bot.send_message.await_args_list
    )


class Spy:
    """Record calls to a wrapped callable and forward them unchanged."""

    def __init__(self, fn: Any) -> None:
        self.fn = fn
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.fn(*args, **kwargs)


def patch_engines(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[AsyncMock, list]]:
    """Replace every routing engine and record the args each one received.

    ``context.args`` is restored after the engine runs, so the snapshot is
    taken inside the fake instead of after the handler returns.
    """

    patched: dict[str, tuple[AsyncMock, list]] = {}
    for name in ENGINES:
        seen: list[list[str]] = []
        mock = AsyncMock()

        async def fake(update: Any, context: Any, _seen: list = seen) -> None:
            _seen.append(list(getattr(context, "args", []) or []))

        mock.side_effect = fake
        monkeypatch.setattr(bot_handlers, name, mock)
        patched[name] = (mock, seen)
    return patched


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def services() -> Any:
    """Provide BotServices with one authorized group on an in-memory database."""

    database = Database(":memory:")
    built = build_services(make_settings(), db=database)
    added = built.groups.on_bot_added(CHAT_ID, "CS101", ADMIN_ID)
    assert added["status"] == "consent_required"
    assert built.groups.on_authorize(CHAT_ID, ADMIN_ID)["ok"] is True
    try:
        yield built
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Shortcut routing
# ---------------------------------------------------------------------------


def test_mention_ask_routes_to_the_ask_engine_not_search(
    services: BotServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``@bot ask ...`` reaches the ask engine and never the mention search."""

    patched = patch_engines(monkeypatch)
    spy = Spy(services.search.search)
    monkeypatch.setattr(services.search, "search", spy)
    context = make_context(services)
    update = make_update(make_message(f"@{BOT_USERNAME} ask why is the sky blue"))

    asyncio.run(bot_handlers.on_group_text(update, context))

    ask, seen = patched["cmd_ask"]
    ask.assert_awaited_once()
    assert seen == [["why", "is", "the", "sky", "blue"]]
    assert spy.calls == []
    for name, (mock, _seen) in patched.items():
        if name != "cmd_ask":
            mock.assert_not_awaited()


def test_mention_search_runs_the_search_engine(
    services: BotServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``@bot search exam`` searches stored messages and cites the hit."""

    services.ingestor.ingest(
        CHAT_ID,
        1,
        "The exam schedule moved to Room B201.",
        datetime.now(timezone.utc).isoformat(),
        user_id=STUDENT_ID,
    )
    spy = Spy(services.search.search)
    monkeypatch.setattr(services.search, "search", spy)
    context = make_context(services)
    update = make_update(
        make_message(f"@{BOT_USERNAME} search exam", message_id=2)
    )

    asyncio.run(bot_handlers.on_group_text(update, context))

    assert spy.calls
    assert spy.calls[0][0][0] == "exam"
    assert "exam" in sent_text(context)


def test_mention_today_answers_with_the_digest(
    services: BotServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``@bot today`` runs the today digest instead of a search."""

    now = datetime.now(timezone.utc).isoformat()
    services.ingestor.ingest(
        CHAT_ID, 1, "Lab report deadline is 2026-12-01.", now, user_id=STUDENT_ID
    )
    services.ingestor.ingest(
        CHAT_ID, 2, "Lecture moved to Room C104.", now, user_id=STUDENT_ID
    )
    spy = Spy(services.search.search)
    monkeypatch.setattr(services.search, "search", spy)
    context = make_context(services)
    update = make_update(make_message(f"@{BOT_USERNAME} today", message_id=3))

    asyncio.run(bot_handlers.on_group_text(update, context))

    text = sent_text(context).lower()
    assert "digest" in text
    assert "top matches" not in text
    assert spy.calls == []


def test_plain_mention_still_searches(
    services: BotServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An addressed message without a keyword keeps the search behaviour."""

    services.ingestor.ingest(
        CHAT_ID,
        1,
        "The exam schedule moved to Room B201.",
        datetime.now(timezone.utc).isoformat(),
        user_id=STUDENT_ID,
    )
    digest = Spy(services.digest.digest)
    monkeypatch.setattr(services.digest, "digest", digest)
    spy = Spy(services.search.search)
    monkeypatch.setattr(services.search, "search", spy)
    context = make_context(services)
    update = make_update(
        make_message(f"@{BOT_USERNAME} exam schedule", message_id=2)
    )

    asyncio.run(bot_handlers.on_group_text(update, context))

    assert spy.calls
    assert spy.calls[0][0][0] == "exam schedule"
    assert digest.calls == []
    assert "top matches" in sent_text(context).lower()


def test_mention_of_another_bot_is_ignored(services: BotServices) -> None:
    """A message addressed to a different bot produces no reply and no engine."""

    spy = Spy(services.search.search)
    services.search.search = spy  # type: ignore[method-assign]
    context = make_context(services)
    update = make_update(make_message("@otherbot hi", message_id=1))

    asyncio.run(bot_handlers.on_group_text(update, context))

    assert context.bot.send_message.await_args_list == []
    assert spy.calls == []


@pytest.mark.parametrize(
    ("mention", "engine", "expected_args"),
    [
        (f"@{BOT_USERNAME} search exam", "cmd_search", ["exam"]),
        (f"@{BOT_USERNAME} find exam", "cmd_search", ["exam"]),
        (f"@{BOT_USERNAME} ask why", "cmd_ask", ["why"]),
        (f"@{BOT_USERNAME} today", "cmd_today", []),
        (f"@{BOT_USERNAME} today this week", "cmd_today", ["this", "week"]),
        (f"@{BOT_USERNAME} deadlines", "cmd_assignments", []),
        (f"@{BOT_USERNAME} assignments", "cmd_assignments", []),
        (f"@{BOT_USERNAME} summary", "cmd_recap", []),
        (f"@{BOT_USERNAME} summary 24h", "cmd_recap", []),
        (f"@{BOT_USERNAME} mytasks", "cmd_mytasks", []),
        (f"@{BOT_USERNAME} ស្វែងរក exam", "cmd_search", ["exam"]),
        (f"@{BOT_USERNAME} សួរ ហេតុអ្វី", "cmd_ask", ["ហេតុអ្វី"]),
        (f"@{BOT_USERNAME} ថ្ងៃនេះ", "cmd_today", []),
        (f"@{BOT_USERNAME} ការងារ", "cmd_assignments", []),
        (f"@{BOT_USERNAME} សង្ខេប", "cmd_recap", []),
    ],
)
def test_mention_keyword_routes_to_exactly_one_engine(
    services: BotServices,
    monkeypatch: pytest.MonkeyPatch,
    mention: str,
    engine: str,
    expected_args: list[str],
) -> None:
    """Each keyword (English or Khmer) reaches exactly its command engine."""

    patched = patch_engines(monkeypatch)
    context = make_context(services)
    update = make_update(make_message(mention))

    asyncio.run(bot_handlers.on_group_text(update, context))

    mock, seen = patched[engine]
    mock.assert_awaited_once()
    assert seen == [expected_args]
    for name, (other, _seen) in patched.items():
        if name != engine:
            other.assert_not_awaited()


def test_keyword_prefix_of_a_longer_word_is_not_a_shortcut(
    services: BotServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``todayish`` is a search query, not the today shortcut."""

    patched = patch_engines(monkeypatch)
    context = make_context(services)
    update = make_update(make_message(f"@{BOT_USERNAME} todayish plan"))

    asyncio.run(bot_handlers.on_group_text(update, context))

    for mock, _seen in patched.values():
        mock.assert_not_awaited()


def test_unauthorized_group_shortcut_is_refused(
    services: BotServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shortcut mention in an unauthorized group gets the consent notice."""

    patched = patch_engines(monkeypatch)
    context = make_context(services)
    update = make_update(
        make_message(f"@{BOT_USERNAME} search exam", chat_id=OTHER_CHAT_ID)
    )

    asyncio.run(bot_handlers.on_group_text(update, context))

    for mock, _seen in patched.values():
        mock.assert_not_awaited()
    assert "not authorized" in sent_text(context).lower()
