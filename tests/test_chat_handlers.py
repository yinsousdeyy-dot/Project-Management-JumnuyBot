"""Offline tests for free-form private chat routing (SCRUM-47).

A fake ``services.chat`` records every call, so the assertions can tell a real
answer apart from the old menu hint without any AI client or network access.
Every scenario is driven with :func:`asyncio.run`, matching the rest of the
handler suite.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from telegram import Chat, Document, Message, PhotoSize, Update, User

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings

USER = 500
BOT_ID = 999
NOW = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)


class FakeChat:
    """Stand-in for :class:`~src.chat_assistant.ChatAssistant`."""

    def __init__(self, reply: str = "Here is your schedule.") -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def answer(
        self, user_id: int, question: str, *, attachment_text: str = ""
    ) -> dict[str, Any]:
        """Record the question and answer as if the model were configured."""

        self.calls.append(
            {
                "user_id": user_id,
                "question": question,
                "attachment_text": attachment_text,
            }
        )
        return {
            "ok": True,
            "reply": self.reply,
            "used_ai": True,
            "sources": [],
        }


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic private-chat settings with no Rayu key."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "bot_username": "testbot",
        "default_timezone": "UTC",
        "secretary_mode": True,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_services(
    settings: Settings | None = None, chat: FakeChat | None = None
) -> Any:
    """Build BotServices on an isolated database with a fake chat assistant."""

    services = build_services(settings or make_settings(), db=Database(":memory:"))
    services.chat = chat if chat is not None else FakeChat()
    return services


def make_message(
    text: str | None = None,
    *,
    caption: str | None = None,
    photo: list[PhotoSize] | None = None,
    document: Document | None = None,
    message_id: int = 1,
) -> Message:
    """Return a private-chat message shaped like a real update."""

    return Message(
        message_id=message_id,
        date=NOW,
        chat=Chat(id=USER, type="private"),
        from_user=User(id=USER, first_name="Student", is_bot=False),
        text=text,
        caption=caption,
        photo=photo,
        document=document,
    )


def make_bot() -> AsyncMock:
    """Return an AsyncMock bot that serves ``get_file`` without network."""

    bot = AsyncMock()
    bot.id = BOT_ID
    return bot


def make_context(services: Any, bot: AsyncMock | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=bot or make_bot(),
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


def drive(update: Update, context: SimpleNamespace) -> None:
    """Run the private-chat handler to completion."""

    asyncio.run(bot_handlers.on_private_message(update, context))


def test_greeting_reaches_the_chat_assistant() -> None:
    """``Hi`` is answered from context, not with the button hint."""

    chat = FakeChat("Hello! You have 2 tasks due today.")
    services = make_services(chat=chat)
    context = make_context(services)

    drive(Update(update_id=1, message=make_message("Hi")), context)

    assert [call["question"] for call in chat.calls] == ["Hi"]
    assert chat.calls[0]["user_id"] == USER
    # The first private message opens Task1, so the reply carries its prefix.
    assert sent_text(context) == "[Task1] Hello! You have 2 tasks due today."
    assert bot_handlers._menu_hint() not in sent_text(context)


def test_plain_request_is_answered_from_the_archive() -> None:
    """``show me my schedule`` reaches the assistant instead of dead-ending."""

    chat = FakeChat("Your next deadline is the lab report on Friday.")
    services = make_services(chat=chat)
    context = make_context(services)

    drive(Update(update_id=2, message=make_message("show me my schedule")), context)

    assert [call["question"] for call in chat.calls] == ["show me my schedule"]
    assert "lab report" in sent_text(context)


def test_free_text_can_be_disabled() -> None:
    """``CHAT_FREE_TEXT=0`` restores the exact old menu hint."""

    chat = FakeChat()
    services = make_services(make_settings(chat_free_text=False), chat=chat)
    context = make_context(services)

    drive(Update(update_id=3, message=make_message("Hi")), context)

    assert chat.calls == []
    for label in bot_handlers.MENU_BUTTONS:
        assert label in sent_text(context)


def test_secretary_chat_kind_is_answered() -> None:
    """A secretary ``chat`` intent now answers before delegating."""

    chat = FakeChat("Photosynthesis turns light into sugar.")
    services = make_services(chat=chat)
    context = make_context(services)
    update = Update(update_id=4, message=make_message("tell me about photosynthesis"))

    asyncio.run(bot_handlers.on_secretary_text(update, context))

    assert [call["question"] for call in chat.calls] == ["tell me about photosynthesis"]
    assert "Photosynthesis" in sent_text(context)


def test_question_mark_still_goes_to_search(monkeypatch: Any) -> None:
    """A ``?`` question keeps the existing search route untouched."""

    chat = FakeChat()
    services = make_services(chat=chat)
    context = make_context(services)
    routed: list[str] = []

    async def spy(
        _context: Any, _user_id: int, _chat_id: int, action: str, _text: str
    ) -> None:
        routed.append(action)

    monkeypatch.setattr(bot_handlers, "_run_assistant", spy)

    drive(Update(update_id=5, message=make_message("where is the lab report?")), context)

    assert routed == [bot_handlers.PENDING_SEARCH]
    assert chat.calls == []


def test_photo_gets_a_plain_refusal_without_an_ai_call() -> None:
    """A photo (with a caption) is refused in words; no model is consulted."""

    chat = FakeChat()
    services = make_services(chat=chat)
    context = make_context(services)
    photo = [PhotoSize(file_id="photo-1", file_unique_id="u1", width=90, height=90)]
    message = make_message(caption="Hi", photo=photo)

    drive(Update(update_id=6, message=message), context)

    assert chat.calls == []
    assert "can't read images" in sent_text(context)


def test_photo_refusal_is_bilingual_for_khmer() -> None:
    """A Khmer caption gets the Khmer refusal."""

    chat = FakeChat()
    services = make_services(chat=chat)
    context = make_context(services)
    photo = [PhotoSize(file_id="photo-2", file_unique_id="u2", width=90, height=90)]

    drive(Update(update_id=7, message=make_message(caption="សួស្តី", photo=photo)), context)

    assert "រូបភាព" in sent_text(context)


def test_document_text_is_passed_to_the_assistant() -> None:
    """A document is downloaded and its extracted text forwarded as context."""

    chat = FakeChat("The document covers cell division.")
    services = make_services(chat=chat)
    context = make_context(services)
    file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(b"Lecture: mitosis"))
    )
    context.bot.get_file = AsyncMock(return_value=file)
    document = Document(
        file_id="doc-1",
        file_unique_id="du1",
        file_name="notes.txt",
        mime_type="text/plain",
    )

    drive(
        Update(update_id=8, message=make_message("Hi", document=document)), context
    )

    assert context.bot.get_file.await_args.args == ("doc-1",)
    assert len(chat.calls) == 1
    assert "mitosis" in chat.calls[0]["attachment_text"]
    assert "cell division" in sent_text(context)


def test_quota_refusal_text_is_surfaced() -> None:
    """A quota refusal (a dict with ``ai_failed``) is delivered verbatim."""

    services = build_services(
        make_settings(rayu_api_key="test-key", ai_daily_quota_per_user=1),
        db=Database(":memory:"),
    )
    # Exhaust the single allowed call so ``services.call`` refuses before the
    # model is ever contacted (no network is reachable in this suite).
    services.usage.record(USER, USER, "test")
    context = make_context(services)

    drive(Update(update_id=9, message=make_message("Hi")), context)

    assert "AI limit" in sent_text(context)


def _spy_routed(monkeypatch: Any) -> list[str]:
    """Record every assistant action routed by ``_run_assistant``."""

    routed: list[str] = []

    async def spy(
        _context: Any, _user_id: int, _chat_id: int, action: str, _text: str
    ) -> None:
        routed.append(action)

    monkeypatch.setattr(bot_handlers, "_run_assistant", spy)
    return routed


def test_capability_question_is_answered_without_search_or_ai(
    monkeypatch: Any,
) -> None:
    """"can you read file and img?" is about the bot, so no search or model."""

    chat = FakeChat()
    services = make_services(chat=chat)
    context = make_context(services)
    routed = _spy_routed(monkeypatch)

    drive(
        Update(update_id=31, message=make_message("can you read file and img?")),
        context,
    )

    assert routed == []
    assert chat.calls == []
    assert "document" in sent_text(context)
    assert "image" in sent_text(context)


def test_capability_question_in_khmer_gets_khmer_reply(monkeypatch: Any) -> None:
    """A Khmer capability question gets the Khmer reply, not the English one."""

    chat = FakeChat()
    services = make_services(chat=chat)
    context = make_context(services)
    routed = _spy_routed(monkeypatch)

    drive(
        Update(update_id=32, message=make_message("តើអ្នកអាចអានឯកសារបានទេ?")),
        context,
    )

    assert routed == []
    assert chat.calls == []
    assert "ឯកសារ" in sent_text(context)
    assert "រូបភាព" in sent_text(context)
    assert "documents" not in sent_text(context)


def test_capability_regex_matches_only_bot_ability_questions() -> None:
    """Positive and negative cases for the capability matcher."""

    match = bot_handlers._CAPABILITY_QUESTION_RE.fullmatch
    key = bot_handlers._capability_key
    for text in (
        "can you read file and img",
        "Can you read files?",
        "can u read photos",
        "could you please open a pdf",
        "do you read documents",
        "what can you do",
        "what can you read",
        "are you able to see pictures",
        "can you read a PDF?",
        "តើអ្នកអាចអានឯកសារបានទេ?",
    ):
        assert match(key(text)), text
    for text in (
        "where is the lab report?",
        "tell me about photosynthesis",
        "show me my schedule",
        "what is the deadline for the lab report",
        "can you remind me to submit the report tomorrow 5pm",
        "when is the exam",
        "hi",
    ):
        assert not match(key(text)), text


def test_task_request_with_can_you_is_not_a_capability_question(
    monkeypatch: Any,
) -> None:
    """A "can you remind me …" task request is not answered by the capability text."""

    chat = FakeChat()
    services = make_services(chat=chat)
    context = make_context(services)
    _spy_routed(monkeypatch)

    drive(
        Update(
            update_id=33,
            message=make_message("can you remind me to submit the report tomorrow 5pm"),
        ),
        context,
    )

    assert bot_handlers.CAPABILITY_REPLY_EN not in sent_text(context)
    assert bot_handlers.CAPABILITY_REPLY_KM not in sent_text(context)
