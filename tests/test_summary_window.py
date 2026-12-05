"""Regression tests for the summary window (D-07) and AI-failure signal (D-11).

D-07: :meth:`AnnouncementSummarizer.summarize` used to prompt the hosted model
with the *oldest* ``MAX_SOURCES`` messages, so ``/today`` could summarize a
window that disagreed with its own visible stats. The prompt set is now the
first message plus the latest ``MAX_SOURCES - 1`` messages.

D-11: an unsuccessful AI call used to be reported as ``uncertain`` ("the
messages mention different dates"). It is now reported as ``ai_failed``, and
``uncertain`` only ever means conflicting dates.

Everything here is offline: fake clients record prompts, and the database is
in memory.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Update, User
from telegram import Message as TelegramMessage

from src import bot_handlers
from src.announcement_summary import MAX_SOURCES, AnnouncementSummarizer
from src.bot_services import build_services
from src.config import Database, Settings
from src.conversation_digest import ConversationDigest, parse_period
from src.models import Message

TZ = "Asia/Bangkok"
NOW = datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc)
FIXED_DATE = "2026-05-01T09:00:00+00:00"
CHAT_ID = -1001234567890
ADMIN_ID = 1


def make_settings(api_key: str = "") -> Settings:
    """Build deterministic settings with an optional Rayu API key."""

    return Settings(
        rayu_api_key=api_key,
        rayu_base_url="https://rayu.example.invalid/v1",
        rayu_model="test-model",
        default_timezone=TZ,
        database_path=":memory:",
    )


def make_message(
    message_id: int = 1,
    text: str = "Midterm exam is on 20 May.",
    date: str = FIXED_DATE,
    chat_id: int = 100,
) -> Message:
    """Build a message with sensible fixed defaults."""

    return Message(chat_id=chat_id, message_id=message_id, text=text, date=date)


def make_notices(count: int) -> list[Message]:
    """Build ``count`` numbered notices in ascending message order."""

    return [
        make_message(message_id=index, text=f"Notice {index} for the class.")
        for index in range(1, count + 1)
    ]


class RecordingClient:
    """Fake AI client recording every prompt and returning a canned answer."""

    def __init__(self, result: Any = "AI digest [1].") -> None:
        self.result = result
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


# ---------------------------------------------------------------------------
# D-07: the prompt window prefers the latest messages
# ---------------------------------------------------------------------------


def test_more_than_max_sources_prompts_first_and_latest_messages() -> None:
    messages = make_notices(15)
    client = RecordingClient()
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize(messages, period_label="today")

    assert len(messages) > MAX_SOURCES
    expected_ids = [1, 7, 8, 9, 10, 11, 12, 13, 14, 15]
    assert len(expected_ids) == MAX_SOURCES
    assert [source["message_id"] for source in result["sources"]] == expected_ids

    prompt = client.prompts[0]
    assert "Notice 1 for the class." in prompt
    for message_id in expected_ids[1:]:
        assert f"Notice {message_id} for the class." in prompt
    # The superseded middle notices are neither prompted nor cited.
    for message_id in range(2, 7):
        assert f"Notice {message_id} for the class." not in prompt
        assert message_id not in [source["message_id"] for source in result["sources"]]


def test_sources_are_exactly_what_the_model_was_shown() -> None:
    messages = make_notices(12)
    client = RecordingClient()
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize(messages)

    prompt = client.prompts[0]
    for source in result["sources"]:
        assert f"Notice {source['message_id']} for the class." in prompt
    prompt_lines = [line for line in prompt.splitlines() if line.startswith("[")]
    assert len(prompt_lines) == len(result["sources"]) == MAX_SOURCES


def test_latest_message_reaches_the_prompt_with_in_place_order() -> None:
    messages = make_notices(14)
    client = RecordingClient()
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    summarizer.summarize(messages)

    prompt = client.prompts[0]
    assert prompt.index("Notice 1 for the class.") < prompt.index(
        "Notice 14 for the class."
    )
    assert "Notice 14 for the class." in prompt


def test_exactly_max_sources_is_unchanged() -> None:
    messages = make_notices(MAX_SOURCES)
    client = RecordingClient()
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize(messages)

    assert [source["message_id"] for source in result["sources"]] == list(
        range(1, MAX_SOURCES + 1)
    )
    prompt = client.prompts[0]
    for message_id in range(1, MAX_SOURCES + 1):
        assert f"Notice {message_id} for the class." in prompt


def test_fewer_than_max_sources_is_unchanged() -> None:
    messages = make_notices(3)
    summarizer = AnnouncementSummarizer(make_settings(api_key=""))

    result = summarizer.summarize(messages)

    assert [source["message_id"] for source in result["sources"]] == [1, 2, 3]
    assert result["summary"].splitlines() == [
        "- Notice 1 for the class.",
        "- Notice 2 for the class.",
        "- Notice 3 for the class.",
    ]


def test_oversized_batch_keeps_the_extractive_fallback_and_bullet_cap() -> None:
    messages = make_notices(15)
    summarizer = AnnouncementSummarizer(make_settings(api_key=""))

    result = summarizer.summarize(messages)

    assert result["used_ai"] is False
    assert result["ai_failed"] is False
    lines = result["summary"].splitlines()
    assert len(lines) == 3
    assert lines == [
        "- Notice 1 for the class.",
        "- Notice 7 for the class.",
        "- Notice 8 for the class.",
    ]


def test_blank_messages_do_not_consume_the_window() -> None:
    messages = make_notices(12)
    messages.insert(5, make_message(message_id=99, text="   "))
    client = RecordingClient()
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize(messages)

    assert 99 not in [source["message_id"] for source in result["sources"]]
    assert [source["message_id"] for source in result["sources"]] == [
        1,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
    ]


# ---------------------------------------------------------------------------
# D-11: AI failure is ai_failed, not uncertainty
# ---------------------------------------------------------------------------


def test_ai_failure_sets_ai_failed_without_uncertainty() -> None:
    client = RecordingClient("")
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize([make_message(1, "Exam room changed to B201.")])

    assert result["used_ai"] is False
    assert result["ai_failed"] is True
    assert result["uncertain"] is False
    assert result["summary"] == "- Exam room changed to B201."


def test_ai_exception_sets_ai_failed_without_uncertainty() -> None:
    client = RecordingClient(RuntimeError("gateway exploded"))
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize([make_message(1, "Library closes at 18:00.")])

    assert result["used_ai"] is False
    assert result["ai_failed"] is True
    assert result["uncertain"] is False


def test_successful_ai_clears_ai_failed() -> None:
    client = RecordingClient("Exam on 20 May [1].")
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize([make_message(1, "Midterm exam is on 20 May.")])

    assert result["used_ai"] is True
    assert result["ai_failed"] is False
    assert result["uncertain"] is False


def test_no_client_never_reports_an_ai_failure() -> None:
    summarizer = AnnouncementSummarizer(make_settings(api_key=""))

    result = summarizer.summarize([make_message(1, "No class tomorrow.")])

    assert result["used_ai"] is False
    assert result["ai_failed"] is False
    assert result["uncertain"] is False


def test_conflicting_dates_stay_uncertain_even_when_the_ai_fails() -> None:
    messages = [
        make_message(1, "Homework 2 deadline is 2026-05-20."),
        make_message(2, "Homework 2 deadline is 2026-05-27."),
    ]
    client = RecordingClient("")
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize(messages)

    assert result["used_ai"] is False
    assert result["ai_failed"] is True
    assert result["uncertain"] is True


def test_conflicting_dates_stay_uncertain_when_the_ai_succeeds() -> None:
    messages = [
        make_message(1, "Homework 2 deadline is 2026-05-20."),
        make_message(2, "Homework 2 deadline is 2026-05-27."),
    ]
    client = RecordingClient("The deadline moved from 20 May to 27 May [1] [2].")
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize(messages)

    assert result["used_ai"] is True
    assert result["ai_failed"] is False
    assert result["uncertain"] is True


def test_empty_batch_keeps_the_original_result_shape() -> None:
    client = RecordingClient("should not be called")
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize([], period_label="today")

    assert result == {
        "summary": "No relevant announcements were found for today.",
        "sources": [],
        "uncertain": False,
        "used_ai": False,
    }
    assert client.prompts == []


# ---------------------------------------------------------------------------
# D-11: the digest trusts the summarizer's used_ai flag
# ---------------------------------------------------------------------------


def seed_day(db: Database) -> None:
    """Store three in-window messages for the digest to summarize."""

    for message_id, text in (
        (1, "The lab report is due on 2026-05-15."),
        (2, "The exam schedule is posted."),
        (3, "Library closes at 18:00."),
    ):
        db.add_message(
            Message(
                chat_id=100,
                message_id=message_id,
                text=text,
                date=datetime(2026, 5, 15, 8, message_id, tzinfo=timezone.utc).isoformat(),
                user_id=1,
                sender_name="Alice",
            )
        )


class StubSummarizer:
    """Summarizer returning a fixed mapping and recording calls."""

    def __init__(self, result: Any = None) -> None:
        self.result = result
        self.calls = 0

    def summarize(self, messages: Any, period_label: str = "") -> Any:
        self.calls += 1
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def build_digest(db: Database, summarizer: Any) -> dict[str, Any]:
    """Run the digest for today's window with the given summarizer."""

    digest = ConversationDigest(db, make_settings(), summarizer=summarizer)
    period = parse_period("today", now=NOW, tz_name=TZ)
    assert period is not None
    return digest.build([100], period)


def test_digest_reports_used_ai_false_when_the_summarizer_fell_back(
    db: Database,
) -> None:
    seed_day(db)
    summarizer = StubSummarizer(
        {
            "summary": "- The lab report is due on 2026-05-15.",
            "sources": [],
            "uncertain": False,
            "used_ai": False,
            "ai_failed": True,
        }
    )

    result = build_digest(db, summarizer)

    assert summarizer.calls == 1
    assert result["used_ai"] is False
    assert result["ai_failed"] is True
    assert result["uncertain"] is False


def test_digest_reports_used_ai_true_for_a_real_ai_summary(db: Database) -> None:
    seed_day(db)
    summarizer = StubSummarizer(
        {
            "summary": "AI digest of the day [1].",
            "sources": [],
            "uncertain": False,
            "used_ai": True,
            "ai_failed": False,
        }
    )

    result = build_digest(db, summarizer)

    assert result["used_ai"] is True
    assert result["ai_failed"] is False
    assert result["summary"] == "AI digest of the day [1]."


def test_digest_keeps_the_old_heuristic_for_summaries_without_used_ai(
    db: Database,
) -> None:
    seed_day(db)
    summarizer = StubSummarizer({"summary": "AI digest of the day [1]."})

    result = build_digest(db, summarizer)

    assert result["used_ai"] is True
    assert result["ai_failed"] is False


def test_digest_reports_no_ai_failure_for_empty_summarizer_output(
    db: Database,
) -> None:
    seed_day(db)
    summarizer = StubSummarizer({"summary": "   "})

    result = build_digest(db, summarizer)

    assert result["used_ai"] is False
    assert result["ai_failed"] is False
    assert "today" in result["summary"]


def test_digest_omits_ai_failed_without_a_summarizer(db: Database) -> None:
    seed_day(db)
    digest = ConversationDigest(db, make_settings())
    period = parse_period("today", now=NOW, tz_name=TZ)
    assert period is not None

    result = digest.build([100], period)

    assert result["used_ai"] is False
    assert result["uncertain"] is False
    assert "ai_failed" not in result


def test_digest_string_summarizer_results_still_mark_used_ai(db: Database) -> None:
    seed_day(db)
    summarizer = StubSummarizer("Plain string digest [1].")

    result = build_digest(db, summarizer)

    assert result["used_ai"] is True
    assert result["ai_failed"] is False


def test_digest_summarizer_exception_falls_back_without_ai_failure(
    db: Database,
) -> None:
    seed_day(db)
    summarizer = StubSummarizer(RuntimeError("gateway exploded"))

    result = build_digest(db, summarizer)

    assert result["used_ai"] is False
    assert result["ai_failed"] is False
    assert "today" in result["summary"]


def test_digest_uncertainty_still_comes_from_conflicting_dates(db: Database) -> None:
    db.add_message(
        Message(
            chat_id=100,
            message_id=1,
            text="Lab report submission deadline is 2026-12-01.",
            date=datetime(2026, 5, 15, 8, 0, tzinfo=timezone.utc).isoformat(),
            user_id=1,
            sender_name="Alice",
        )
    )
    db.add_message(
        Message(
            chat_id=100,
            message_id=2,
            text="Lab report submission deadline moved to 2026-12-08.",
            date=datetime(2026, 5, 15, 9, 0, tzinfo=timezone.utc).isoformat(),
            user_id=1,
            sender_name="Alice",
        )
    )
    summarizer = StubSummarizer(
        {
            "summary": "- The deadline moved to 2026-12-08.",
            "sources": [],
            "uncertain": False,
            "used_ai": False,
            "ai_failed": True,
        }
    )

    result = build_digest(db, summarizer)

    assert result["uncertain"] is True
    assert result["used_ai"] is False
    assert result["ai_failed"] is True


@pytest.mark.parametrize("count", [1, 2, MAX_SOURCES])
def test_small_batches_prompt_every_message(count: int) -> None:
    client = RecordingClient()
    summarizer = AnnouncementSummarizer(make_settings(), client=client)

    result = summarizer.summarize(make_notices(count))

    assert [source["message_id"] for source in result["sources"]] == list(
        range(1, count + 1)
    )
    prompt = client.prompts[0]
    for message_id in range(1, count + 1):
        assert f"Notice {message_id} for the class." in prompt


# ---------------------------------------------------------------------------
# /today end to end: AI failure must not read as conflicting dates
# ---------------------------------------------------------------------------


def today_reply(client_result: Any, texts: list[str]) -> str:
    """Drive ``/today`` end to end and return the reply the bot sent."""

    settings = Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(1,),
        bot_username="testbot",
        default_timezone="UTC",
        cache_ttl_seconds=60,
        database_path=":memory:",
    )
    database = Database(":memory:")
    try:
        services = build_services(
            settings, db=database, summarizer_client=RecordingClient(client_result)
        )
        services.groups.on_bot_added(CHAT_ID, "CS101", ADMIN_ID)
        services.groups.on_authorize(CHAT_ID, ADMIN_ID)
        stamp = datetime.now(timezone.utc).isoformat()
        for index, text in enumerate(texts, start=1):
            services.ingestor.ingest(CHAT_ID, index, text, stamp)

        bot = AsyncMock()
        bot.id = 999
        context = SimpleNamespace(
            bot=bot, bot_data={"services": services}, args=[], error=None
        )
        update = Update(
            update_id=1,
            message=TelegramMessage(
                message_id=len(texts) + 1,
                date=datetime.now(timezone.utc),
                chat=Chat(id=CHAT_ID, type="supergroup", title="CS101"),
                from_user=User(id=1, first_name="Admin", is_bot=False),
                text="/today",
            ),
        )
        asyncio.run(bot_handlers.cmd_today(update, context))
    finally:
        database.close()

    return "".join(
        str(call.kwargs.get("text", "")) for call in bot.send_message.await_args_list
    )


def test_today_reply_omits_the_uncertainty_note_when_only_the_ai_failed() -> None:
    reply = today_reply("", ["Library closes at 18:00."])

    assert "Library closes at 18:00." in reply
    assert "uncertain" not in reply.lower()


def test_today_reply_keeps_the_uncertainty_note_for_conflicting_dates() -> None:
    reply = today_reply(
        "",
        [
            "Lab report submission deadline is 2026-12-01.",
            "Lab report submission deadline moved to 2026-12-08.",
        ],
    )

    assert "uncertain" in reply.lower()
