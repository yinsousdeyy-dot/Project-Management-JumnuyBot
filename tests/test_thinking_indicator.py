"""Offline tests for the in-place "thinking" placeholder (slow-reply UX).

A slow answer must show one placeholder message and edit it into the real
answer, while a fast answer must not flash anything. Every scenario uses a
recording bot double and an in-memory database, so nothing reaches Telegram.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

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
PLACEHOLDER = "⏳ Thinking…"


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeBot:
    """Recorder standing in for ``context.bot``."""

    def __init__(self) -> None:
        self.id = BOT_ID
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self._next_id = 100

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(kwargs)
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs: Any) -> SimpleNamespace:
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def send_chat_action(self, **kwargs: Any) -> bool:
        self.actions.append(kwargs)
        return True

    @property
    def texts(self) -> list[str]:
        return [str(call.get("text", "")) for call in self.sent]

    @property
    def edited_texts(self) -> list[str]:
        return [str(call.get("text", "")) for call in self.edits]


def make_context(
    bot: FakeBot, services: Any = None, args: list[str] | None = None
) -> SimpleNamespace:
    """Return a handler context backed by ``bot`` and optional ``services``."""

    return SimpleNamespace(
        bot=bot,
        bot_data={"services": services} if services is not None else {},
        args=list(args or []),
        error=None,
    )


def make_settings() -> Settings:
    """Return deterministic settings with one admin and no Rayu key."""

    return Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(ADMIN_ID,),
        bot_username=BOT_USERNAME,
        database_path=":memory:",
        cache_ttl_seconds=60,
    )


def make_message(
    text: str,
    *,
    chat_id: int = CHAT_ID,
    chat_type: str = "supergroup",
    message_id: int = 1,
) -> Message:
    """Return a Telegram message shaped like a real update."""

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type, title=None if chat_type == "private" else "CS101"),
        from_user=User(id=STUDENT_ID, first_name="Student", is_bot=False, username="student"),
        text=text,
    )


def make_update(message: Message) -> Update:
    """Return an update carrying ``message``."""

    return Update(update_id=1, message=message)


class SlowServices:
    """Delegate to real services, delaying every ``call`` by ``delay`` seconds."""

    def __init__(self, real: Any, delay: float = 0.5) -> None:
        self._real = real
        self.delay = delay
        self.settings = real.settings
        self.db = real.db
        self.search = real.search
        self.access = real.access

    async def call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(self.delay)
        return await asyncio.to_thread(fn, *args, **kwargs)


# ---------------------------------------------------------------------------
# The context manager itself
# ---------------------------------------------------------------------------


def test_slow_body_shows_one_placeholder_then_edits_it() -> None:
    """A body slower than 400 ms sends one placeholder and edits it once."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.6)
            await t.set("The exam is in Room 204.")

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER]
    assert bot.edited_texts == ["The exam is in Room 204."]
    assert bot.edits[0]["message_id"] == 101
    assert bot.actions, "a typing action must be sent on entry"
    assert str(bot.actions[0]["action"]) == "typing"


def test_fast_body_sends_only_the_final_text() -> None:
    """A body faster than 400 ms never sends or edits a placeholder."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.05)
            await t.set("Quick answer.")

    asyncio.run(scenario())

    assert bot.texts == ["Quick answer."]
    assert len(bot.sent) == 1
    assert bot.edits == []


def test_fail_edits_the_placeholder_to_the_error_text() -> None:
    """``fail`` replaces a visible placeholder with the supplied error."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.fail("Search is unavailable right now.")

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER]
    assert bot.edited_texts == ["Search is unavailable right now."]


def test_disabled_indicator_degrades_to_a_plain_send() -> None:
    """With the indicator off there is no action, no placeholder and no edit."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=False) as t:
            await asyncio.sleep(0.5)
            await t.set("Plain answer.")

    asyncio.run(scenario())

    assert bot.texts == ["Plain answer."]
    assert bot.edits == []
    assert bot.actions == []


def test_unresolvable_chat_sends_nothing_instead_of_targeting_chat_zero() -> None:
    """A chat-less target never falls back to chat id ``0``."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, None, enabled=True) as t:
            await t.set("Should go nowhere.")

    asyncio.run(scenario())

    assert bot.sent == []
    assert bot.edits == []
    assert bot.actions == []


def test_body_exception_edits_the_placeholder_and_propagates() -> None:
    """A failing body turns the placeholder into the generic error and re-raises."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True):
            await asyncio.sleep(0.6)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER]
    assert bot.edited_texts == [bot_handlers.ERROR_TEXT]


def test_fast_failure_leaves_the_single_error_notice_to_on_error() -> None:
    """A body that fails before the placeholder sends nothing at all."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        asyncio.run(scenario())

    assert bot.texts == []
    assert bot.edits == []


def test_empty_result_replaces_the_placeholder() -> None:
    """An empty answer never leaves the placeholder as the visible reply."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set("")

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER]
    assert bot.edited_texts == ["I couldn't find an answer."]


def test_khmer_label_is_used_for_khmer_users() -> None:
    """A Khmer reply language shows the Khmer placeholder."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True, lang="km") as t:
            await asyncio.sleep(0.5)
            await t.set("ចម្លើយ។")

    asyncio.run(scenario())

    assert bot.texts == ["⏳ កំពុងគិត…"]


def test_long_answer_is_edited_then_chunked_like_a_plain_reply() -> None:
    """The first chunk edits the placeholder and the rest are sent as messages."""

    bot = FakeBot()
    context = make_context(bot)
    answer = ("A" * (bot_handlers.CHAT_MESSAGE_LIMIT)) + "\n\n" + ("B" * 100)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set(answer)

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER, answer[bot_handlers.CHAT_MESSAGE_LIMIT + 2 :]]
    assert bot.edited_texts == [answer[: bot_handlers.CHAT_MESSAGE_LIMIT]]


def test_answer_equal_to_the_placeholder_is_replaced_not_left_spinning() -> None:
    """A reply that looks like the spinner is swapped for the empty text."""

    bot = FakeBot()
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set(PLACEHOLDER)

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER]
    assert bot.edited_texts == ["I couldn't find an answer."]


def test_html_answers_keep_their_parse_mode_on_every_message() -> None:
    """Chunked HTML replies pass ``parse_mode`` to the edit and the sends."""

    bot = FakeBot()
    context = make_context(bot)
    answer = ("A" * bot_handlers.CHAT_MESSAGE_LIMIT) + "\n\n<b>tail</b>"

    async def scenario() -> None:
        async with bot_handlers.thinking(
            context, PRIVATE_CHAT_ID, enabled=True, parse_mode="HTML"
        ) as t:
            await asyncio.sleep(0.5)
            await t.set(answer)

    asyncio.run(scenario())

    assert [call["parse_mode"] for call in bot.sent] == ["HTML", "HTML"]
    assert [call["parse_mode"] for call in bot.edits] == ["HTML"]


# ---------------------------------------------------------------------------
# Handler wiring
# ---------------------------------------------------------------------------


def test_cmd_ask_shows_the_placeholder_while_the_answer_loads() -> None:
    """A slow ``/ask`` shows the placeholder and edits in the ranked hits."""

    database = Database(":memory:")
    database.initialize()
    real = build_services(make_settings(), db=database)
    try:
        real.groups.on_bot_added(CHAT_ID, "CS101", ADMIN_ID)
        assert real.groups.on_authorize(CHAT_ID, ADMIN_ID)["ok"] is True
        real.ingestor.ingest(
            CHAT_ID,
            1,
            "The submission deadline for the lab report is 2026-12-01.",
            datetime.now(timezone.utc).isoformat(),
        )
        services = SlowServices(real)
        bot = FakeBot()
        context = make_context(bot, services, args=["deadline"])

        asyncio.run(
            bot_handlers.cmd_ask(make_update(make_message("/ask deadline", message_id=2)), context)
        )
    finally:
        database.close()

    assert bot.texts == [PLACEHOLDER]
    assert len(bot.edits) == 1
    assert bot.edited_texts[0].startswith("Top matches for")
    assert "deadline" in bot.edited_texts[0]


def test_group_ingestion_never_triggers_a_typing_action() -> None:
    """Plain group chatter is ingested silently, with no chat action at all."""

    database = Database(":memory:")
    database.initialize()
    services = build_services(make_settings(), db=database)
    try:
        services.groups.on_bot_added(CHAT_ID, "CS101", ADMIN_ID)
        assert services.groups.on_authorize(CHAT_ID, ADMIN_ID)["ok"] is True
        bot = FakeBot()
        context = make_context(bot, services)

        asyncio.run(
            bot_handlers.on_group_text(
                make_update(make_message("The exam is in Room 204.", message_id=3)),
                context,
            )
        )
        stored = services.db.list_messages(CHAT_ID)
    finally:
        database.close()

    assert bot.actions == []
    assert stored
