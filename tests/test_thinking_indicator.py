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
from telegram.error import BadRequest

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
    """Recorder standing in for ``context.bot``.

    ``edit_message_text`` and ``send_message`` can be made to fail via
    :attr:`edit_error` / :attr:`send_errors`, so delivery-failure paths are
    testable without reaching Telegram.
    """

    def __init__(self) -> None:
        self.id = BOT_ID
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.deleted: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.edit_error: BaseException | None = None
        self.send_errors: list[BaseException | None] = []
        self.delete_error: BaseException | None = None
        self._next_id = 100

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(kwargs)
        error = self.send_errors.pop(0) if self.send_errors else None
        if error is not None:
            raise error
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs: Any) -> SimpleNamespace:
        self.edits.append(kwargs)
        if self.edit_error is not None:
            raise self.edit_error
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def delete_message(self, **kwargs: Any) -> bool:
        self.deleted.append(kwargs)
        if self.delete_error is not None:
            raise self.delete_error
        return True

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


# ---------------------------------------------------------------------------
# Delivery failures (the editMessageText 400 seen in production)
# ---------------------------------------------------------------------------


def test_failed_edit_still_delivers_the_answer_and_clears_the_placeholder() -> None:
    """A 400 from ``editMessageText`` sends the answer instead of losing it.

    This reproduces the production sequence: the placeholder is visible, the
    edit is rejected, and before the fix the answer was replaced by the generic
    error notice. The answer must arrive as a new message and the spinner must
    be removed, with nothing raised.
    """

    bot = FakeBot()
    bot.edit_error = BadRequest("Message to edit not found")
    context = make_context(bot)
    answer = "The exam is in Room 204."

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set(answer)

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER, answer]
    assert bot.deleted == [{"chat_id": PRIVATE_CHAT_ID, "message_id": 101}]
    assert bot.sent[-1]["parse_mode"] is None


def test_not_modified_edit_is_success_and_sends_nothing_extra() -> None:
    """A ``Message is not modified`` 400 means the answer is already visible."""

    bot = FakeBot()
    bot.edit_error = BadRequest("Message is not modified: specified new message content")
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set("Already visible.")

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER]
    assert bot.edited_texts == ["Already visible."]
    assert bot.deleted == []


def test_malformed_html_is_retried_as_plain_text() -> None:
    """Rejected HTML on both the edit and the send still reaches the reader.

    A hard split can land inside a tag, so Telegram rejects the body. The plain
    fallback must keep the reply markup and drop the markup, never raise.
    """

    bot = FakeBot()
    bot.edit_error = BadRequest("Can't parse entities")
    # First send is the placeholder (must succeed); the HTML fallback is rejected.
    bot.send_errors = [None, BadRequest("Can't parse entities: unexpected end tag")]
    context = make_context(bot)
    markup = SimpleNamespace(keyboard=[])

    async def scenario() -> None:
        async with bot_handlers.thinking(
            context,
            PRIVATE_CHAT_ID,
            enabled=True,
            parse_mode="HTML",
            reply_markup=markup,
        ) as t:
            await asyncio.sleep(0.5)
            await t.set("<b>Answer &amp; more</b>")

    asyncio.run(scenario())

    # The placeholder, the rejected HTML attempt, then the plain-text retry.
    assert bot.texts == [PLACEHOLDER, "<b>Answer &amp; more</b>", "Answer & more"]
    assert [call["parse_mode"] for call in bot.sent] == ["HTML", "HTML", None]
    assert bot.sent[-1]["reply_markup"] is markup
    assert bot.deleted == [{"chat_id": PRIVATE_CHAT_ID, "message_id": 101}]


def test_failed_edit_delivers_every_chunk_of_a_long_answer() -> None:
    """A failed edit re-sends all chunks and deletes only the placeholder.

    Guards the bug where the delete ran from the shared send helper: on the
    success path it removed the edited placeholder, i.e. the first chunk of a
    multi-chunk answer.
    """

    bot = FakeBot()
    bot.edit_error = BadRequest("Message to edit not found")
    context = make_context(bot)
    limit = bot_handlers.CHAT_MESSAGE_LIMIT
    answer = ("A" * limit) + "\n\n" + ("B" * 100)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set(answer)

    asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER, "A" * limit, "B" * 100]
    assert bot.deleted == [{"chat_id": PRIVATE_CHAT_ID, "message_id": 101}]


def test_successful_edit_never_deletes_the_edited_message() -> None:
    """A successful multi-chunk edit keeps the placeholder's message alive."""

    bot = FakeBot()
    context = make_context(bot)
    limit = bot_handlers.CHAT_MESSAGE_LIMIT
    answer = ("A" * limit) + "\n\n" + ("B" * 100)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set(answer)

    asyncio.run(scenario())

    assert bot.edited_texts == ["A" * limit]
    assert bot.texts == [PLACEHOLDER, "B" * 100]
    assert bot.deleted == []


def test_chunk_text_measures_utf16_not_code_points() -> None:
    """Emoji-heavy text is split so each chunk fits Telegram's UTF-16 limit."""

    emoji = "🔗" * 3000
    chunks = bot_handlers.chunk_text(emoji)

    assert len(chunks) == 2, "3000 astral characters are 6000 UTF-16 units"
    assert all(len(c.encode("utf-16-le")) // 2 <= 4096 for c in chunks)
    assert "".join(chunks) == emoji
    for chunk in chunks:
        assert chunk == chunk.encode("utf-16-le").decode("utf-16-le")


def test_chunk_text_hard_split_never_cuts_a_character() -> None:
    """A mixed-width line splits between characters, never inside one."""

    text = "🔗x" * 2048
    chunks = bot_handlers.chunk_text(text)

    assert all(len(c.encode("utf-16-le")) // 2 <= bot_handlers.CHAT_MESSAGE_LIMIT for c in chunks)
    assert "".join(chunks) == text
    assert all(not any(0xD800 <= ord(ch) <= 0xDFFF for ch in c) for c in chunks)


def test_non_telegram_edit_failure_also_redelivers(caplog: pytest.LogCaptureFixture) -> None:
    """An unexpected exception on the edit is treated like a 400, never raised."""

    bot = FakeBot()
    bot.edit_error = RuntimeError("connection reset")
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set("The answer survives.")

    with caplog.at_level("WARNING", logger="src.bot_handlers"):
        asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER, "The answer survives."]
    assert "connection reset" in caplog.text


def test_plain_send_failure_is_logged_and_the_next_chunk_still_goes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A rejected plain-text chunk is logged and skipped, not raised.

    The failed edit forces a redelivery of every chunk with ``parse_mode``
    unset; the middle chunk is rejected and the final chunk must still go out.
    """

    bot = FakeBot()
    bot.edit_error = BadRequest("Message to edit not found")
    # The placeholder succeeds, the first redelivered chunk is rejected.
    bot.send_errors = [None, BadRequest("chat not found")]
    context = make_context(bot)
    limit = bot_handlers.CHAT_MESSAGE_LIMIT
    answer = ("A" * limit) + "\n\n" + ("B" * 100)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set(answer)

    with caplog.at_level("ERROR", logger="src.bot_handlers"):
        asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER, "A" * limit, "B" * 100]
    assert bot.sent[-1]["text"] == "B" * 100
    assert "Could not deliver a chunk" in caplog.text


def test_failed_plain_text_retry_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When HTML and its plain fallback both fail the error is only logged."""

    bot = FakeBot()
    bot.edit_error = BadRequest("Can't parse entities")
    bot.send_errors = [None, BadRequest("Can't parse entities"), BadRequest("still bad")]
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(
            context, PRIVATE_CHAT_ID, enabled=True, parse_mode="HTML"
        ) as t:
            await asyncio.sleep(0.5)
            await t.set("<b>Answer</b>")

    with caplog.at_level("ERROR", logger="src.bot_handlers"):
        asyncio.run(scenario())

    assert "still bad" in caplog.text
    assert bot.deleted, "the spinner is still cleared after the failed retry"


def test_failed_placeholder_delete_is_debug_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A delete failure leaves the spinner id set and never raises."""

    bot = FakeBot()
    bot.edit_error = BadRequest("Message to edit not found")
    bot.delete_error = BadRequest("message can't be deleted")
    context = make_context(bot)

    async def scenario() -> None:
        async with bot_handlers.thinking(context, PRIVATE_CHAT_ID, enabled=True) as t:
            await asyncio.sleep(0.5)
            await t.set("Delivered anyway.")

    with caplog.at_level("DEBUG", logger="src.bot_handlers"):
        asyncio.run(scenario())

    assert bot.texts == [PLACEHOLDER, "Delivered anyway."]
    assert "Could not delete the placeholder" in caplog.text
    assert "can't be deleted" in caplog.text


def test_error_reason_is_redacted_and_capped() -> None:
    """The logged reason hides the token and never exceeds the cap."""

    token = "123456:TEST-token"
    reason = bot_handlers._error_reason(RuntimeError(f"Invalid token: {token}"), secrets=(token,))
    long_reason = bot_handlers._error_reason(RuntimeError("x" * 500), limit=20)

    assert token not in reason
    assert bot_handlers._error_reason(None) == "none"
    assert len(long_reason) == 20
    assert long_reason.endswith("...")


def test_chunk_text_never_raises_on_a_lone_surrogate() -> None:
    """Text holding an unpaired surrogate is repaired, never an exception.

    ``chunk_text`` sits on the publish path, so raising here would lose the
    answer -- the very failure this change set removes. A lone surrogate can
    reach the archive from ``surrogateescape`` decoding, and it cannot be
    encoded as UTF-16, which is what Telegram requires.
    """

    chunks = bot_handlers.chunk_text("hello \ud800 world \udcff")

    assert chunks, "the answer must still be produced"
    assert all(chunk.encode("utf-16-le") for chunk in chunks)
    assert all("\ud800" not in chunk and "\udcff" not in chunk for chunk in chunks)
    assert "\ufffd" in "".join(chunks)


def test_chunk_text_folds_a_surrogate_pair_back_into_one_character() -> None:
    """A pair stored as two code points becomes the astral character it means."""

    assert bot_handlers._sanitize_text("pair \ud83d\udd17 done") == "pair 🔗 done"
    assert bot_handlers.chunk_text("pair \ud83d\udd17 done") == ["pair 🔗 done"]


def test_chunk_text_leaves_ordinary_text_untouched() -> None:
    """Valid text is returned verbatim, including real astral characters."""

    assert bot_handlers._sanitize_text("real 🔗 ok") == "real 🔗 ok"
    assert bot_handlers.chunk_text("real 🔗 ok") == ["real 🔗 ok"]
