"""Offline tests for the inline ``@mention`` shortcut menu (SCRUM-47).

Every scenario runs on an in-memory database with no network access. The
results table is asserted on plain mappings, and the handler registration is
checked against both a minimal recorder and a real ``Application``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Update, User
from telegram.ext import InlineQueryHandler

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings
from src.inline_mention import (
    MAX_RESULTS,
    SHORTCUTS,
    build_results,
    parse_shortcut,
)

BOT_ID = 999
BOT_USERNAME = "testbot"
ADMIN_ID = 1
READER_ID = 500
STRANGER_ID = 777
CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009876543210


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings with one admin and a bot username."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "admin_user_ids": (ADMIN_ID,),
        "bot_username": BOT_USERNAME,
        "cache_ttl_seconds": 60,
    }
    values.update(overrides)
    return Settings(**values)


def make_db() -> Database:
    """Return an initialized in-memory database."""

    database = Database(":memory:")
    database.initialize()
    return database


def seed_group(
    db: Database,
    *,
    chat_id: int = CHAT_ID,
    text: str = "The exam schedule moved to Room B201.",
    user_id: int = READER_ID,
) -> None:
    """Store one group message owned by ``user_id``."""

    db.execute(
        "INSERT INTO messages (chat_id, message_id, user_id, sender_name, text, date, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            chat_id,
            1,
            user_id,
            "Student",
            text,
            datetime.now(timezone.utc).isoformat(),
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def result_ids(results: list[dict[str, Any]]) -> list[str]:
    """Return the ids of ``results`` in order."""

    return [str(result["id"]) for result in results]


def make_context(services: Any) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=AsyncMock(),
        bot_data={"services": services},
        args=[],
        error=None,
    )


def make_inline_update(
    query: str, user_id: int = READER_ID, chat_type: str = "supergroup"
) -> tuple[SimpleNamespace, AsyncMock]:
    """Return an inline-query update plus the mocked ``answer`` coroutine.

    ``telegram.InlineQuery`` is immutable, so the stand-in mirrors its public
    fields (including a real ``from_user``) and keeps ``answer`` mockable.
    """

    answer = AsyncMock(return_value=True)
    inline_query = SimpleNamespace(
        id="inline-1",
        from_user=User(id=user_id, first_name="Reader", is_bot=False, username="reader"),
        query=query,
        offset="",
        chat_type=chat_type,
        answer=answer,
    )
    return SimpleNamespace(update_id=7, inline_query=inline_query), answer


@pytest.fixture()
def db() -> Any:
    """Provide an in-memory database, closed after the test."""

    database = make_db()
    try:
        yield database
    finally:
        database.close()


@pytest.fixture()
def settings() -> Settings:
    """Provide settings whose bot username is known."""

    return make_settings()


# ---------------------------------------------------------------------------
# Shortcut table
# ---------------------------------------------------------------------------


def test_shortcut_table_matches_the_designed_menu() -> None:
    """The table lists the six designed shortcuts with their commands."""

    assert result_ids(SHORTCUTS) == [
        "search",
        "ask",
        "today",
        "deadlines",
        "summary",
        "mytasks",
    ]
    commands = {entry["id"]: entry["command"] for entry in SHORTCUTS}
    assert commands == {
        "search": "/search {q}",
        "ask": "/ask {q}",
        "today": "/today",
        "deadlines": "/deadlines",
        "summary": "/recap",
        "mytasks": "/mytasks",
    }
    for entry in SHORTCUTS:
        assert entry["title"] and entry["title_km"]
        assert entry["description"] and entry["description_km"]


def test_shortcut_commands_post_commands_that_exist() -> None:
    """Every posted command is a registered handler (no dead shortcuts).

    ``/deadlines`` is deliberately absent from ``BOT_COMMANDS`` (Telegram's
    menu) while still being registered, so the handler table is the oracle.
    """

    from telegram.ext import CommandHandler

    from tests.test_bot_handlers import FakeApplication

    app = FakeApplication()
    bot_handlers.register_handlers(app)
    registered: set[str] = set()
    for handler in app.handlers:
        if isinstance(handler, CommandHandler):
            registered.update(handler.commands)

    for entry in SHORTCUTS:
        command = entry["command"].split()[0].lstrip("/")
        assert command in registered, entry["id"]


# ---------------------------------------------------------------------------
# parse_shortcut
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ask why", ("ask", ["why"])),
        ("Find exam notes", ("search", ["exam", "notes"])),
        ("today", ("today", [])),
        ("deadlines", ("deadlines", [])),
        ("assignments", ("deadlines", [])),
        ("summary 24h", ("summary", ["24h"])),
        ("mytasks", ("mytasks", [])),
        ("ស្វែងរក exam", ("search", ["exam"])),
        ("សួរ ហេតុអ្វី", ("ask", ["ហេតុអ្វី"])),
        ("ថ្ងៃនេះ", ("today", [])),
        ("ការងារ", ("deadlines", [])),
        ("សង្ខេប", ("summary", [])),
    ],
)
def test_parse_shortcut_accepts_english_and_khmer(
    text: str, expected: tuple[str, list[str]]
) -> None:
    """Known keywords parse; the remainder becomes the arguments."""

    assert parse_shortcut(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "exam schedule", "todayish plan", "asked"])
def test_parse_shortcut_ignores_non_keywords(text: str) -> None:
    """Plain queries and prefixes of a keyword are not shortcuts."""

    assert parse_shortcut(text) is None


# ---------------------------------------------------------------------------
# build_results
# ---------------------------------------------------------------------------


def test_empty_query_returns_the_shortcut_menu_only(
    db: Database, settings: Settings
) -> None:
    """An empty mention shows every shortcut and no search preview."""

    results = build_results(
        "   ", user_id=READER_ID, chat_type="supergroup", db=db, settings=settings, lang=""
    )

    assert result_ids(results) == result_ids(SHORTCUTS)
    assert len(results) <= MAX_RESULTS
    assert all(result["type"] == "article" for result in results)
    assert all(result["input_message_content"]["message_text"] for result in results)


def test_empty_query_ask_row_tells_the_user_to_keep_typing(
    db: Database, settings: Settings
) -> None:
    """The ask shortcut explains that typing after the mention searches."""

    results = build_results(
        "", user_id=READER_ID, chat_type="private", db=db, settings=settings, lang=""
    )

    ask = next(result for result in results if result["id"] == "ask")
    assert "keep typing" in ask["description"].lower()
    assert ask["input_message_content"]["message_text"] == "/ask"


def test_query_prepends_a_live_search_preview(
    db: Database, settings: Settings
) -> None:
    """A typed query puts the search preview first and keeps the menu after it."""

    seed_group(db)
    results = build_results(
        "exam schedule",
        user_id=READER_ID,
        chat_type="supergroup",
        db=db,
        settings=settings,
        lang="",
    )

    first = results[0]
    assert first["id"] == "preview"
    assert "exam schedule" in first["title"]
    assert first["input_message_content"]["message_text"] == "/search exam schedule"
    assert "Room B201" in first["description"]
    assert result_ids(results)[1:] == result_ids(SHORTCUTS)
    assert len(results) <= MAX_RESULTS


def test_query_fills_the_shortcut_templates(db: Database, settings: Settings) -> None:
    """Search and ask carry the query; fixed commands stay fixed."""

    results = build_results(
        "exam",
        user_id=READER_ID,
        chat_type="supergroup",
        db=db,
        settings=settings,
        lang="",
    )
    messages = {
        result["id"]: result["input_message_content"]["message_text"]
        for result in results
    }

    assert messages["search"] == "/search exam"
    assert messages["ask"] == "/ask exam"
    assert messages["today"] == "/today"
    assert messages["summary"] == "/recap"


def test_reader_without_visible_chats_sees_no_snippet_and_a_hint(
    db: Database, settings: Settings
) -> None:
    """A stranger gets the menu, an add-to-group link and no leaked text."""

    seed_group(db, user_id=READER_ID)

    results = build_results(
        "exam schedule",
        user_id=STRANGER_ID,
        chat_type="private",
        db=db,
        settings=settings,
        lang="",
    )

    preview = results[0]
    assert preview["input_message_content"]["message_text"] == "/search exam schedule"
    assert "Room B201" not in str(preview["description"])
    assert "exam schedule" not in str(preview["description"]).lower()
    assert f"https://t.me/{BOT_USERNAME}?startgroup=true" in preview["description"]
    assert result_ids(results)[1:] == result_ids(SHORTCUTS)


def test_reader_never_sees_messages_from_a_chat_they_cannot_see(
    db: Database, settings: Settings
) -> None:
    """A hit in someone else's group never becomes a description."""

    seed_group(db, chat_id=OTHER_CHAT_ID, text="Secret exam room is Z999.")
    seed_group(db, text="Public exam schedule is Room B201.", user_id=READER_ID)

    results = build_results(
        "exam",
        user_id=READER_ID,
        chat_type="supergroup",
        db=db,
        settings=settings,
        lang="",
    )

    description = str(results[0]["description"])
    assert "Z999" not in description
    assert "B201" in description


def test_failed_search_degrades_to_a_neutral_description(
    db: Database, settings: Settings
) -> None:
    """A broken search still yields the preview and the full menu."""

    class BrokenQuery:
        """Database proxy whose reads fail while writes keep working."""

        def __init__(self, inner: Database) -> None:
            self.inner = inner

        def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            raise RuntimeError("database is gone")

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    results = build_results(
        "exam",
        user_id=READER_ID,
        chat_type="private",
        db=BrokenQuery(db),
        settings=settings,
        lang="",
    )

    assert results[0]["id"] == "preview"
    assert f"https://t.me/{BOT_USERNAME}?startgroup=true" in results[0]["description"]
    assert len(results) == len(SHORTCUTS) + 1


def test_khmer_query_returns_khmer_titles(db: Database, settings: Settings) -> None:
    """Khmer script in the query selects the Khmer shortcut titles."""

    results = build_results(
        "ស្វែងរក exam",
        user_id=READER_ID,
        chat_type="supergroup",
        db=db,
        settings=settings,
        lang="",
    )

    titles = {result["id"]: result["title"] for result in results}
    khmer = {entry["id"]: entry["title_km"] for entry in SHORTCUTS}
    assert titles["search"] == khmer["search"]
    assert titles["ask"] == khmer["ask"]
    assert titles["today"] == khmer["today"]


def test_explicit_lang_overrides_the_query_script(db: Database, settings: Settings) -> None:
    """An explicit ``km`` hint wins even for an ASCII query."""

    results = build_results(
        "exam", user_id=READER_ID, chat_type="private", db=db, settings=settings, lang="km"
    )

    khmer = {entry["id"]: entry["title_km"] for entry in SHORTCUTS}
    titles = {result["id"]: result["title"] for result in results}
    assert titles["search"] == khmer["search"]
    assert results[0]["id"] == "preview"


def test_results_are_capped(db: Database, settings: Settings) -> None:
    """Even a long query keeps the answer small."""

    results = build_results(
        "x " * 200,
        user_id=READER_ID,
        chat_type="supergroup",
        db=db,
        settings=settings,
        lang="",
    )

    assert len(results) <= MAX_RESULTS


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def test_on_inline_query_answers_with_cache_time(db: Database, settings: Settings) -> None:
    """The handler answers the inline query within the cache window."""

    services = build_services(settings, db=db)
    context = make_context(services)
    update, answer = make_inline_update("exam")

    asyncio.run(bot_handlers.on_inline_query(update, context))

    answer.assert_awaited_once()
    results = answer.await_args.args[0]
    assert results[0]["id"] == "preview"
    assert answer.await_args.kwargs["cache_time"] == 10


def test_on_inline_query_survives_a_telegram_error(
    db: Database, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing answer is logged by type and never raised."""

    services = build_services(settings, db=db)
    context = make_context(services)
    update, answer = make_inline_update("")
    answer.side_effect = RuntimeError("Telegram said 'Bad Request: 123456:TEST-token'")

    asyncio.run(bot_handlers.on_inline_query(update, context))

    assert "RuntimeError" in caplog.text
    assert "TEST-token" not in caplog.text


def test_on_chosen_inline_result_logs_only_the_id(
    db: Database, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """The chosen shortcut id is logged, with no user data."""

    services = build_services(settings, db=db)
    context = make_context(services)
    chosen = SimpleNamespace(result_id="search")
    update = Update(update_id=8, chosen_inline_result=chosen)

    with caplog.at_level("INFO"):
        asyncio.run(bot_handlers.on_chosen_inline_result(update, context))

    assert "search" in caplog.text
    assert "reader" not in caplog.text
    assert str(READER_ID) not in caplog.text


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class Recorder:
    """Minimal recorder implementing the ``Application`` handler API."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.handlers: list[Any] = []
        self.error_handlers: list[Any] = []
        self.bot_data: dict[str, Any] = {}
        if settings is not None:
            self.bot_data["services"] = SimpleNamespace(settings=settings)

    def add_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def add_error_handler(self, handler: Any) -> None:
        self.error_handlers.append(handler)


def test_inline_handler_is_registered_when_enabled() -> None:
    """With shortcuts on, one InlineQueryHandler and one chosen-result handler exist."""

    app = Recorder(make_settings(inline_shortcuts=True))

    bot_handlers.register_handlers(app)

    inline = [h for h in app.handlers if isinstance(h, InlineQueryHandler)]
    assert len(inline) == 1
    assert inline[0].callback is bot_handlers.on_inline_query


def test_inline_handler_is_absent_when_disabled() -> None:
    """With shortcuts off, nothing is registered for inline queries."""

    app = Recorder(make_settings(inline_shortcuts=False))

    bot_handlers.register_handlers(app)

    assert not any(isinstance(h, InlineQueryHandler) for h in app.handlers)


def test_disabled_shortcuts_still_build_results(db: Database) -> None:
    """Disabling the picker never breaks the builder itself."""

    results = build_results(
        "exam",
        user_id=READER_ID,
        chat_type="private",
        db=db,
        settings=make_settings(inline_shortcuts=False),
        lang="",
    )

    assert results[0]["id"] == "preview"
    assert len(results) == len(SHORTCUTS) + 1


def test_disabled_shortcuts_leave_a_real_application_without_the_handler() -> None:
    """A real ``Application`` exposes no InlineQueryHandler when disabled.

    ``Application.handlers`` maps group numbers to handler lists; the check
    walks every group so a differently grouped registration is still caught.
    """

    from telegram.ext import Application

    from src.telegram_bot import build_application

    settings = make_settings(
        inline_shortcuts=False, telegram_bot_token="123456:TEST-token"
    )
    app = build_application(settings)
    registered = [
        handler for group in app.handlers.values() for handler in group
    ]

    assert not any(isinstance(h, InlineQueryHandler) for h in registered)

    enabled = build_application(
        make_settings(inline_shortcuts=True, telegram_bot_token="123456:TEST-token")
    )
    enabled_registered = [h for group in enabled.handlers.values() for h in group]
    assert any(isinstance(h, InlineQueryHandler) for h in enabled_registered)
    assert isinstance(app, Application)


def test_environment_flag_parses_inline_shortcuts() -> None:
    """``INLINE_SHORTCUTS`` follows the shared boolean conventions."""

    from src.config import load_settings

    assert load_settings({"INLINE_SHORTCUTS": "0"}).inline_shortcuts is False
    assert load_settings({"INLINE_SHORTCUTS": "off"}).inline_shortcuts is False
    assert load_settings({"INLINE_SHORTCUTS": "1"}).inline_shortcuts is True
    assert load_settings({}).inline_shortcuts is True
