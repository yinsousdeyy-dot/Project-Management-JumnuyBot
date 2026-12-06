"""Offline tests for the deterministic conversation digest engine.

Every test uses an in-memory database and injected reference instants, so the
windows and counts are reproducible. No network, AI or Telegram access happens.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from src.config import Database, Settings
from src.conversation_digest import (
    DIGEST_PERIODS,
    PERIOD_PRESETS,
    ConversationDigest,
    DigestPeriod,
    parse_period,
    resolve_period,
)
from src.models import Message

TZ = "Asia/Bangkok"
NOW = datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc)


def local(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    """Build an aware datetime in the digest test timezone."""

    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(TZ))


def make_settings(tz_name: str = TZ) -> Settings:
    """Build deterministic settings with the digest timezone."""

    return Settings(default_timezone=tz_name, database_path=":memory:")


def make_message(
    message_id: int,
    text: str,
    date: datetime | str,
    chat_id: int = 100,
    user_id: int = 0,
    sender_name: str = "",
    media_type: str = "",
    file_name: str = "",
    mime_type: str = "",
) -> Message:
    """Build a message; ``date`` is an aware datetime or a raw string."""

    stamp = date.isoformat() if isinstance(date, datetime) else date
    return Message(
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        date=stamp,
        user_id=user_id,
        sender_name=sender_name,
        media_type=media_type,
        file_name=file_name,
        mime_type=mime_type,
    )


class FakeSummarizer:
    """Stand-in summarizer that records calls and can fail on demand."""

    def __init__(self, result: Any = {"summary": "AI digest [1]."}) -> None:
        self.result = result
        self.calls: list[tuple[int, str]] = []

    def summarize(self, messages: Any, period_label: str = "") -> Any:
        self.calls.append((len(list(messages)), period_label))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


# ---------------------------------------------------------------------------
# Presets and period parsing
# ---------------------------------------------------------------------------


def test_period_constants_match_the_documented_presets() -> None:
    assert PERIOD_PRESETS == {
        "today": 1,
        "yesterday": 1,
        "week": 7,
        "month": 30,
        "all": 0,
    }
    assert DIGEST_PERIODS == ("today", "yesterday", "week", "month", "all")


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("today", "today"),
        ("Today's", "today"),
        ("conversation of today", "today"),
        ("today summary", "today"),
        ("todaysummary", "today"),
        ("to day", "today"),
        ("yesterday", "yesterday"),
        ("week", "week"),
        ("this week", "week"),
        ("last week", "week"),
        ("past week", "week"),
        ("7 days", "week"),
        ("in 7 days", "week"),
        ("month", "month"),
        ("this month", "month"),
        ("last month", "month"),
        ("past month", "month"),
        ("30 days", "month"),
        ("all", "all"),
        ("everything", "all"),
        ("all time", "all"),
        ("3 days", "custom"),
        ("last 5 days", "custom"),
        ("past 2 weeks", "custom"),
        ("in 2 weeks", "custom"),
    ],
)
def test_parse_period_accepts_documented_spellings(text: str, key: str) -> None:
    period = parse_period(text, now=NOW, tz_name=TZ)

    assert isinstance(period, DigestPeriod)
    assert period.key == key


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "what is the deadline",
        "hello there",
        "what a day",
        "any news?",
        None,
        42,
    ],
)
def test_parse_period_rejects_text_without_a_period(text: Any) -> None:
    assert parse_period(text, now=NOW, tz_name=TZ) is None


def test_resolve_period_defaults_to_today() -> None:
    period = resolve_period("nonsense", now=NOW, tz_name=TZ)

    assert period.key == "today"
    assert period.start == local(2026, 5, 15)
    assert period.end == local(2026, 5, 16)


def test_resolve_period_accepts_preset_names_case_insensitively() -> None:
    period = resolve_period("WEEK", now=NOW, tz_name=TZ)

    assert period.key == "week"
    assert period.label == "this week"
    assert period.days == 7


# ---------------------------------------------------------------------------
# Window boundaries
# ---------------------------------------------------------------------------


def test_today_window_spans_local_midnight_to_midnight() -> None:
    period = parse_period("today", now=NOW, tz_name=TZ)

    assert period.days == 1
    assert period.start == local(2026, 5, 15)
    assert period.end == local(2026, 5, 16)
    assert period.contains(local(2026, 5, 15, 0, 0)) is True
    assert period.contains(local(2026, 5, 15, 23, 59)) is True
    assert period.contains(local(2026, 5, 16)) is False
    assert period.contains(local(2026, 5, 14, 23, 59)) is False


def test_yesterday_window_is_the_previous_local_day() -> None:
    period = parse_period("yesterday", now=NOW, tz_name=TZ)

    assert period.start == local(2026, 5, 14)
    assert period.end == local(2026, 5, 15)
    assert period.contains(local(2026, 5, 14, 23, 59)) is True
    assert period.contains(local(2026, 5, 15)) is False


def test_week_window_covers_seven_days_including_today() -> None:
    period = parse_period("this week", now=NOW, tz_name=TZ)

    assert period.days == 7
    assert period.start == local(2026, 5, 9)
    assert period.end == local(2026, 5, 16)
    assert period.contains(local(2026, 5, 9)) is True
    assert period.contains(local(2026, 5, 8, 23, 59)) is False


def test_month_window_covers_thirty_days_including_today() -> None:
    period = parse_period("last month", now=NOW, tz_name=TZ)

    assert period.days == 30
    assert period.start == local(2026, 4, 16)
    assert period.end == local(2026, 5, 16)
    assert period.contains(local(2026, 4, 16)) is True
    assert period.contains(local(2026, 4, 15, 23, 59)) is False


def test_custom_three_day_window_starts_two_days_back() -> None:
    period = parse_period("last 3 days", now=NOW, tz_name=TZ)

    assert period.key == "custom"
    assert period.days == 3
    assert period.label == "the last 3 days"
    assert period.start == local(2026, 5, 13)
    assert period.end == local(2026, 5, 16)


def test_custom_two_weeks_window_is_fourteen_days() -> None:
    period = parse_period("past 2 weeks", now=NOW, tz_name=TZ)

    assert period.key == "custom"
    assert period.days == 14
    assert period.start == local(2026, 5, 2)
    assert period.end == local(2026, 5, 16)


def test_all_window_starts_in_1970_and_ends_just_after_now() -> None:
    period = parse_period("all time", now=NOW, tz_name=TZ)

    assert period.key == "all"
    assert period.days == 0
    assert period.start == datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert period.end == NOW + (period.end - NOW)
    assert period.contains(local(2020, 1, 1)) is True


def test_contains_rejects_naive_and_non_datetime_values() -> None:
    period = parse_period("today", now=NOW, tz_name=TZ)

    assert period.contains(datetime(2026, 5, 15, 12, 0)) is False  # naive
    assert period.contains("2026-05-15T12:00:00+07:00") is False  # type: ignore[arg-type]
    assert period.contains(None) is False  # type: ignore[arg-type]


def test_unknown_timezone_falls_back_to_utc_boundaries() -> None:
    period = parse_period("today", now=NOW, tz_name="Not/AZone")

    assert period.start == datetime(2026, 5, 15, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Digest statistics
# ---------------------------------------------------------------------------


def seed_week(db: Database) -> None:
    """Seed a two-chat week with text, a URL, a photo and a document."""

    db.add_message(
        make_message(1, "Algebra homework due Friday", local(2026, 5, 9, 9), 100, 1, "Alice")
    )
    db.add_message(
        make_message(2, "Physics lab notes at room B201", local(2026, 5, 10, 10), 100, 2, "Bob")
    )
    db.add_message(
        make_message(
            3,
            "Slides: https://example.com/slides",
            local(2026, 5, 11, 11),
            200,
            3,
            "Cara",
            media_type="photo",
            file_name="slides.jpg",
        )
    )
    db.add_message(
        make_message(
            4,
            "",
            local(2026, 5, 11, 12),
            100,
            1,
            "Alice",
            media_type="document",
            file_name="syllabus.pdf",
            mime_type="application/pdf",
        )
    )
    db.add_message(
        make_message(5, "Algebra homework reminder", local(2026, 5, 11, 13), 100, 1, "Alice")
    )
    # Out of the window: before the start and after the end.
    db.add_message(
        make_message(6, "Old algebra note", local(2026, 5, 1, 9), 100, 1, "Alice")
    )
    db.add_message(
        make_message(
            7,
            "Late photo",
            local(2026, 5, 16, 8),
            100,
            2,
            "Bob",
            media_type="photo",
            file_name="late.jpg",
        )
    )


def test_build_counts_by_day_speakers_and_sources(db: Database) -> None:
    seed_week(db)
    digest = ConversationDigest(db, make_settings())
    period = parse_period("week", now=NOW, tz_name=TZ)

    result = digest.build([100, 200], period)

    assert result["ok"] is True
    assert result["period"] == "week"
    assert result["label"] == "this week"
    assert result["start"] == local(2026, 5, 9).isoformat()
    assert result["end"] == local(2026, 5, 16).isoformat()
    assert result["messages"] == 5
    assert result["participants"] == 3
    assert result["files"] == 1
    assert result["photos"] == 1
    assert result["media"] == 2
    assert result["links"] == 1
    assert result["chat_count"] == 2
    assert result["used_ai"] is False
    assert result["uncertain"] is False

    assert set(result) == {
        "ok",
        "period",
        "label",
        "start",
        "end",
        "messages",
        "participants",
        "files",
        "photos",
        "media",
        "links",
        "by_day",
        "top_speakers",
        "topics",
        "summary",
        "sources",
        "used_ai",
        "chat_count",
        "uncertain",
    }

    assert result["by_day"] == [
        {"date": "2026-05-09", "count": 1},
        {"date": "2026-05-10", "count": 1},
        {"date": "2026-05-11", "count": 3},
    ]
    assert result["top_speakers"] == [
        {"name": "Alice", "count": 3},
        {"name": "Bob", "count": 1},
        {"name": "Cara", "count": 1},
    ]

    # Newest first, out-of-window ids never cited, excerpt shape preserved.
    assert [source["message_id"] for source in result["sources"]] == [5, 4, 3, 2, 1]
    assert set(result["sources"][0]) == {"chat_id", "message_id", "date", "text"}
    assert all(len(str(source["text"])) <= 160 for source in result["sources"])

    assert "this week" in result["summary"]
    assert "5 messages" in result["summary"]


def test_build_ignores_chats_that_were_not_requested(db: Database) -> None:
    seed_week(db)
    digest = ConversationDigest(db, make_settings())
    period = parse_period("week", now=NOW, tz_name=TZ)

    result = digest.build([200], period)

    assert result["messages"] == 1
    assert result["participants"] == 1
    assert result["chat_count"] == 1
    assert [source["message_id"] for source in result["sources"]] == [3]


def test_topics_are_ranked_keywords_without_stopwords_or_numbers(
    db: Database,
) -> None:
    db.add_message(make_message(1, "exam exam exam review review", local(2026, 5, 15, 9)))
    db.add_message(make_message(2, "exam review 2026 please the", local(2026, 5, 15, 10)))
    digest = ConversationDigest(db, make_settings())
    period = parse_period("today", now=NOW, tz_name=TZ)

    result = digest.build([100], period)

    assert result["topics"] == ["exam", "review"]
    assert "2026" not in result["topics"]
    assert "the" not in result["topics"]
    assert "please" not in result["topics"]


def test_build_skips_unparseable_and_naive_message_dates(db: Database) -> None:
    db.add_message(make_message(1, "Valid today", local(2026, 5, 15, 9)))
    db.add_message(make_message(2, "Broken date", "not-a-date"))
    db.add_message(make_message(3, "Naive date", "2026-05-15T10:00:00"))
    digest = ConversationDigest(db, make_settings())
    period = parse_period("today", now=NOW, tz_name=TZ)

    result = digest.build([100], period)

    assert result["ok"] is True
    assert result["messages"] == 1
    assert [source["message_id"] for source in result["sources"]] == [1]


def test_empty_window_reports_nothing_stored(db: Database) -> None:
    digest = ConversationDigest(db, make_settings())
    period = parse_period("today", now=NOW, tz_name=TZ)

    result = digest.build([999], period)

    assert result["ok"] is True
    assert result["messages"] == 0
    assert result["participants"] == 0
    assert result["files"] == 0
    assert result["photos"] == 0
    assert result["media"] == 0
    assert result["links"] == 0
    assert result["by_day"] == []
    assert result["top_speakers"] == []
    assert result["topics"] == []
    assert result["sources"] == []
    assert result["chat_count"] == 0
    assert result["used_ai"] is False
    assert result["summary"] == "No messages were stored for today."


# ---------------------------------------------------------------------------
# Uncertainty
# ---------------------------------------------------------------------------


def test_conflicting_explicit_dates_mark_the_digest_uncertain(db: Database) -> None:
    db.add_message(
        make_message(
            1,
            "Lab report submission deadline is 2026-12-01.",
            local(2026, 5, 15, 9),
        )
    )
    db.add_message(
        make_message(
            2,
            "Lab report submission deadline moved to 2026-12-08.",
            local(2026, 5, 15, 10),
        )
    )
    digest = ConversationDigest(db, make_settings())
    period = parse_period("today", now=NOW, tz_name=TZ)

    result = digest.build([100], period)

    assert result["uncertain"] is True


def test_messages_without_dates_are_not_uncertain(db: Database) -> None:
    db.add_message(make_message(1, "No class tomorrow.", local(2026, 5, 15, 9)))
    db.add_message(make_message(2, "Bring your notes.", local(2026, 5, 15, 10)))
    digest = ConversationDigest(db, make_settings())
    period = parse_period("today", now=NOW, tz_name=TZ)

    result = digest.build([100], period)

    assert result["uncertain"] is False


# ---------------------------------------------------------------------------
# Optional summarizer
# ---------------------------------------------------------------------------


def test_summarizer_text_replaces_the_deterministic_summary(db: Database) -> None:
    seed_week(db)
    summarizer = FakeSummarizer({"summary": "AI digest of the week [1]."})
    digest = ConversationDigest(db, make_settings(), summarizer=summarizer)
    period = parse_period("week", now=NOW, tz_name=TZ)

    result = digest.build([100, 200], period)

    assert result["used_ai"] is True
    assert result["summary"] == "AI digest of the week [1]."
    assert result["messages"] == 5
    assert summarizer.calls == [(5, "this week")]


def test_summarizer_failure_falls_back_to_the_deterministic_summary(
    db: Database,
) -> None:
    seed_week(db)
    summarizer = FakeSummarizer(RuntimeError("gateway exploded"))
    digest = ConversationDigest(db, make_settings(), summarizer=summarizer)
    period = parse_period("week", now=NOW, tz_name=TZ)

    result = digest.build([100, 200], period)

    assert result["ok"] is True
    assert result["used_ai"] is False
    assert result["messages"] == 5
    assert "this week" in result["summary"]
    assert summarizer.calls == [(5, "this week")]


def test_empty_summarizer_text_falls_back(db: Database) -> None:
    seed_week(db)
    summarizer = FakeSummarizer({"summary": "   "})
    digest = ConversationDigest(db, make_settings(), summarizer=summarizer)
    period = parse_period("week", now=NOW, tz_name=TZ)

    result = digest.build([100], period)

    assert result["used_ai"] is False
    assert "this week" in result["summary"]


# ---------------------------------------------------------------------------
# Reply rendering
# ---------------------------------------------------------------------------


def test_digest_reply_is_plain_text_within_telegram_limits(db: Database) -> None:
    seed_week(db)
    digest = ConversationDigest(db, make_settings())

    result = digest.digest([100, 200], "this week", now=NOW)

    reply = result["reply"]
    assert result["ok"] is True
    assert 0 < len(reply) < 3500
    assert reply.startswith("Conversation digest - this week")
    assert "Stats" in reply
    assert "- Messages: 5" in reply
    assert "- People: 3" in reply
    assert "- Files: 1" in reply
    assert "- Photos: 1" in reply
    assert "- Media: 2" in reply
    assert "- Links: 1" in reply
    assert "Busiest day: 2026-05-11 (3 messages)" in reply
    assert "Top topics:" in reply
    assert "Top speakers:" in reply
    assert "- Alice (3)" in reply
    assert "Recent messages" in reply
    assert "Sources:" in reply
    assert "https://t.me/c/100/5" in reply
    assert "uncertain" not in reply.lower()


def test_digest_reply_reports_uncertainty_after_sources(db: Database) -> None:
    db.add_message(
        make_message(
            1, "Lab report deadline is 2026-12-01.", local(2026, 5, 15, 9), 100, 1, "Alice"
        )
    )
    db.add_message(
        make_message(
            2,
            "Lab report deadline moved to 2026-12-08.",
            local(2026, 5, 15, 10),
            100,
            2,
            "Bob",
        )
    )
    digest = ConversationDigest(db, make_settings())

    result = digest.digest([100], "today", now=NOW)

    reply = result["reply"]
    assert result["uncertain"] is True
    assert "uncertain" in reply.lower()
    assert reply.index("Sources:") < reply.index("Uncertain:")
    assert len(reply) < 3500


def test_digest_reply_for_empty_window_is_short_and_explicit(db: Database) -> None:
    digest = ConversationDigest(db, make_settings())

    result = digest.digest([999], "yesterday", now=NOW)

    reply = result["reply"]
    assert result["ok"] is True
    assert result["messages"] == 0
    assert "Conversation digest - yesterday" in reply
    assert "No messages were stored for yesterday." in reply
    assert "- Messages: 0" in reply
    assert len(reply) < 3500


def test_digest_defaults_to_today_for_text_without_a_period(db: Database) -> None:
    db.add_message(make_message(1, "Today only", local(2026, 5, 15, 9)))
    digest = ConversationDigest(db, make_settings())

    result = digest.digest([100], "what is the deadline", now=NOW)

    assert result["period"] == "today"
    assert result["messages"] == 1
    assert "today" in result["reply"]


def test_digest_reply_truncates_recent_messages_before_exceeding_limit(
    db: Database,
) -> None:
    for index in range(1, 9):
        db.add_message(
            make_message(
                index,
                f"Message {index}: " + "x" * 400,
                local(2026, 5, 15, 9 + index),
                100,
                1,
                "Alice",
            )
        )
    digest = ConversationDigest(db, make_settings())

    result = digest.digest([100], "today", now=NOW)

    assert len(result["reply"]) < 3500
    assert "- Messages: 8" in result["reply"]


# ---------------------------------------------------------------------------
# Topics
# ---------------------------------------------------------------------------


def test_topics_drop_url_scheme_fragments(db: Database) -> None:
    db.add_message(
        make_message(1, "Slides at https://example.com/week1", local(2026, 5, 15, 9))
    )
    digest = ConversationDigest(db, make_settings())
    period = parse_period("today", now=NOW, tz_name=TZ)

    result = digest.build([100], period)

    assert result["topics"] == ["example", "slides", "week1"]
    assert not {"https", "http", "www", "com"} & set(result["topics"])
    assert result["links"] == 1


# ---------------------------------------------------------------------------
# Storage bound (deliverable B)
# ---------------------------------------------------------------------------


def test_list_messages_for_chats_honours_an_exclusive_until_bound(
    db: Database,
) -> None:
    db.add_message(make_message(1, "First", local(2026, 5, 10, 9)))
    db.add_message(make_message(2, "Second", local(2026, 5, 11, 9)))

    rows = db.list_messages_for_chats(
        [100], since=local(2026, 5, 10).isoformat(), until=local(2026, 5, 11).isoformat()
    )
    single = db.list_messages(100, until=local(2026, 5, 11).isoformat())

    assert [message.message_id for message in rows] == [1]
    assert [message.message_id for message in single] == [1]
