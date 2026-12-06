"""Offline tests for :class:`~src.chat_assistant.ChatAssistant` (SCRUM-47).

A recording fake client stands in for the Rayu gateway, so every assertion is
about the conversation that *would* be sent. No test touches the network: a
missing key builds no client at all, and a failure path is exercised with a
client that raises.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import requests

from src.chat_assistant import (
    FALLBACK_HINT,
    SYSTEM_PROMPT,
    TIMEOUT_REPLY,
    ChatAssistant,
)
from src.config import Database, Settings
from src.models import Message

USER = 500
NOW = datetime.now(timezone.utc)


class FakeClient:
    """Recording chat client that answers or raises on demand."""

    def __init__(self, reply: str = "Answered.", error: BaseException | None = None) -> None:
        self.reply = reply
        self.error = error
        self.messages: list[list[dict[str, str]]] = []

    def chat(
        self, messages: list[dict[str, str]], *, max_tokens: int | None = None
    ) -> str:
        """Record the conversation and answer (or raise ``error``)."""

        self.messages.append(messages)
        if self.error is not None:
            raise self.error
        return self.reply


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings without a gateway key."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "default_timezone": "Asia/Phnom_Penh",
        "chat_context_messages": 12,
        "chat_doc_text_limit": 6000,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture()
def db() -> Any:
    """Provide an isolated in-memory database preloaded with user data."""

    database = Database(":memory:")
    database.upsert_user(USER, "student", timezone="Asia/Phnom_Penh")
    database.add_message(
        Message(
            chat_id=USER,
            message_id=1,
            text="Lab report is due Friday",
            date=(NOW - timedelta(days=1)).isoformat(timespec="seconds"),
            user_id=USER,
        )
    )
    database.add_message(
        Message(
            chat_id=USER,
            message_id=2,
            text="Meeting with Dara about the lab report",
            date=(NOW - timedelta(hours=3)).isoformat(timespec="seconds"),
            user_id=USER,
        )
    )
    database.add_assignment(
        "Submit lab report",
        (NOW + timedelta(days=2)).isoformat(timespec="seconds"),
        owner_user_id=USER,
        status="open",
    )
    try:
        yield database
    finally:
        database.close()


def user_text(messages: list[dict[str, str]]) -> str:
    """Return the user-role content of one conversation."""

    return next(item["content"] for item in messages if item["role"] == "user")


def test_context_includes_archive_tasks_and_search_hits(db: Any) -> None:
    """The prompt carries recent messages, open tasks and keyword hits."""

    client = FakeClient("Your lab report is due Friday.")
    assistant = ChatAssistant(db, make_settings(), client)

    result = assistant.answer(USER, "when is the lab report due")

    assert result == {
        "ok": True,
        "reply": "Your lab report is due Friday.",
        "used_ai": True,
        "sources": result["sources"],
    }
    conversation = client.messages[0]
    assert conversation[0] == {"role": "system", "content": SYSTEM_PROMPT}
    body = user_text(conversation)
    assert "### Recent messages" in body
    assert "Meeting with Dara" in body
    assert "### Open tasks" in body
    assert "Submit lab report" in body
    assert "### Search results" in body
    assert "Question: when is the lab report due" in body
    # Dates are rendered in the user's own zone, never as raw ISO-8601.
    assert "ICT" in body
    assert result["sources"][0]["message_id"] in {1, 2}


def test_missing_key_falls_back_without_network(db: Any) -> None:
    """No API key means no client and no model call: hits are quoted instead."""

    assistant = ChatAssistant(db, make_settings())
    assert assistant.client is None

    result = assistant.answer(USER, "lab report")

    assert result["used_ai"] is False
    assert result["ok"] is True  # a local hit answered the question
    assert "Lab report is due Friday" in result["reply"]


def test_empty_archive_returns_a_short_hint(db: Any) -> None:
    """With no hits at all the fallback is the /search hint."""

    assistant = ChatAssistant(db, make_settings())

    result = assistant.answer(USER, "zzzz unknown topic")

    assert result == {
        "ok": False,
        "reply": FALLBACK_HINT,
        "used_ai": False,
        "sources": [],
    }


def test_timeout_gets_a_retry_reply(db: Any) -> None:
    """A gateway timeout maps to the short retry sentence, never a traceback."""

    client = FakeClient(error=requests.exceptions.Timeout("slow"))
    assistant = ChatAssistant(db, make_settings(), client)

    result = assistant.answer(USER, "when is the lab report due")

    assert result["reply"] == TIMEOUT_REPLY
    assert result["used_ai"] is False
    assert result["ok"] is False


def test_other_errors_degrade_to_the_search_fallback(db: Any) -> None:
    """Any other exception logs and quotes the local hits instead."""

    client = FakeClient(error=RuntimeError("gateway exploded"))
    assistant = ChatAssistant(db, make_settings(), client)

    result = assistant.answer(USER, "lab report")

    assert result["used_ai"] is False
    assert "Lab report is due Friday" in result["reply"]


def test_attachment_text_is_clamped(db: Any) -> None:
    """Document text is cut to ``chat_doc_text_limit`` before the prompt."""

    client = FakeClient()
    assistant = ChatAssistant(db, make_settings(chat_doc_text_limit=40), client)

    assistant.answer(USER, "summarize this", attachment_text="x" * 500)

    body = user_text(client.messages[0])
    assert "### Attached document" in body
    assert "x" * 40 in body
    assert "x" * 41 not in body


def test_archive_is_capped_at_the_context_size(db: Any) -> None:
    """Only the most recent ``chat_context_messages`` messages are included."""

    for index in range(20):
        db.add_message(
            Message(
                chat_id=USER,
                message_id=100 + index,
                text=f"older message {index}",
                date=(NOW - timedelta(hours=10 + index)).isoformat(timespec="seconds"),
                user_id=USER,
            )
        )
    client = FakeClient()
    assistant = ChatAssistant(db, make_settings(chat_context_messages=3), client)

    assistant.answer(USER, "hello")

    body = user_text(client.messages[0])
    listed = [line for line in body.splitlines() if line.startswith("- [")]
    assert len(listed) == 3
    assert "Meeting with Dara" in body  # newest seeded message survives
    assert "older message 19" not in body  # oldest message is dropped
    assert "Lab report is due Friday" not in body


def test_success_records_usage(db: Any) -> None:
    """A successful answer is metered so the daily quota stays honest."""

    from src.ai_usage import UsageMeter

    client = FakeClient("Done.")
    meter = UsageMeter(db, make_settings())
    assistant = ChatAssistant(db, make_settings(), client, usage=meter)

    assistant.answer(USER, "hello")

    assert meter.daily_count(USER, NOW.date().isoformat()) == 1
