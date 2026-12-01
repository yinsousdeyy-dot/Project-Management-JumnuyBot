"""Tests for the deterministic deadline parser (personal assistant).

All tests are offline and every reference instant is fixed so results never
depend on the wall clock.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from src.deadline_parser import ParsedDeadline, parse_deadline, strip_deadline_phrase

# Monday 30 November 2026, 10:00 UTC.
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)


def _utc(*args: int) -> datetime:
    """Build an aware UTC datetime from positional components."""

    return datetime(*args, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Explicit dates
# ---------------------------------------------------------------------------


def test_iso_date_without_time_is_end_of_day() -> None:
    parsed = parse_deadline("submit by 2026-12-04", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 23, 59)
    assert parsed.label == "2026-12-04"
    assert parsed.has_time is False
    assert parsed.confidence == "high"
    assert parsed.source_text == "2026-12-04"


def test_iso_datetime_with_time() -> None:
    parsed = parse_deadline("2026-12-04 17:00 exam", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 17, 0)
    assert parsed.has_time is True
    assert parsed.label == "2026-12-04 17:00"
    assert parsed.source_text == "2026-12-04 17:00"


def test_day_slash_month_slash_year() -> None:
    parsed = parse_deadline("due 04/12/2026", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 23, 59)
    assert parsed.confidence == "high"


def test_day_slash_month_without_year_rolls_forward() -> None:
    parsed = parse_deadline("due 04/12", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 23, 59)
    assert parsed.confidence == "low"


def test_impossible_calendar_date_returns_none() -> None:
    assert parse_deadline("2026-02-30", now=NOW) is None
    assert parse_deadline("31/02/2026", now=NOW) is None


@pytest.mark.parametrize(
    "text",
    [
        "4 Dec 2026",
        "4 December 2026",
        "Dec 4 2026",
        "December 4, 2026",
    ],
)
def test_month_name_dates(text: str) -> None:
    parsed = parse_deadline(text, now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 23, 59)
    assert parsed.confidence == "high"


def test_month_name_without_year_rolls_to_next_occurrence() -> None:
    parsed = parse_deadline("4 December", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 23, 59)
    assert parsed.confidence == "low"


def test_past_month_name_rolls_into_next_year() -> None:
    parsed = parse_deadline("4 March", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2027, 3, 4, 23, 59)


# ---------------------------------------------------------------------------
# Relative days
# ---------------------------------------------------------------------------


def test_today_defaults_to_end_of_day() -> None:
    parsed = parse_deadline("finish today", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 11, 30, 23, 59)
    assert parsed.has_time is False


def test_tonight_defaults_to_eight_pm() -> None:
    parsed = parse_deadline("call tonight", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 11, 30, 20, 0)
    assert parsed.has_time is True


def test_tonight_with_explicit_time_wins() -> None:
    parsed = parse_deadline("tonight 21:30", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 11, 30, 21, 30)


def test_tomorrow_with_time() -> None:
    parsed = parse_deadline("tomorrow 9am", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 1, 9, 0)
    assert parsed.has_time is True


# ---------------------------------------------------------------------------
# Relative offsets and weekdays
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("in 3 hours", NOW + timedelta(hours=3)),
        ("in 45 minutes", NOW + timedelta(minutes=45)),
        ("in 2 days", NOW + timedelta(days=2)),
        ("in 1 hour", NOW + timedelta(hours=1)),
    ],
)
def test_relative_offsets(text: str, expected: datetime) -> None:
    parsed = parse_deadline(text, now=NOW)

    assert parsed is not None
    assert parsed.due_at == expected
    assert parsed.has_time is True
    assert parsed.confidence == "high"


def test_weekday_picks_next_occurrence() -> None:
    # NOW is a Monday, so Friday is four days out.
    parsed = parse_deadline("Friday", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 23, 59)
    assert parsed.confidence == "low"


def test_same_weekday_moves_to_next_week() -> None:
    parsed = parse_deadline("Monday", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 7, 23, 59)


def test_this_weekday_keeps_today() -> None:
    parsed = parse_deadline("this Monday 15:00", now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 11, 30, 15, 0)


def test_next_weekday_is_high_confidence() -> None:
    parsed = parse_deadline("next Friday", now=NOW)

    assert parsed is not None
    assert parsed.confidence == "high"
    assert parsed.source_text == "next Friday"


# ---------------------------------------------------------------------------
# Clock times
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_hour", "expected_minute"),
    [
        ("17:00", 17, 0),
        ("09:30", 9, 30),
        ("5pm", 17, 0),
        ("5 pm", 17, 0),
        ("5:30 pm", 17, 30),
        ("12am", 0, 0),
        ("12pm", 12, 0),
    ],
)
def test_time_only_means_today(
    text: str, expected_hour: int, expected_minute: int
) -> None:
    parsed = parse_deadline(text, now=NOW)

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 11, 30, expected_hour, expected_minute)
    assert parsed.has_time is True
    assert parsed.confidence == "low"


# ---------------------------------------------------------------------------
# Timezones and robustness
# ---------------------------------------------------------------------------


def test_zoned_parsing_converts_to_utc() -> None:
    bangkok = ZoneInfo("Asia/Bangkok")
    local_now = datetime(2026, 11, 30, 17, 0, tzinfo=bangkok)

    parsed = parse_deadline("tomorrow 09:00", now=local_now, tz="Asia/Bangkok")

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 1, 2, 0)
    assert parsed.due_at.tzinfo == timezone.utc


def test_unknown_timezone_falls_back_to_utc() -> None:
    parsed = parse_deadline("2026-12-04 17:00", now=NOW, tz="Not/AZone")

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 4, 17, 0)


def test_naive_reference_time_is_interpreted_in_zone() -> None:
    parsed = parse_deadline(
        "tomorrow", now=datetime(2026, 11, 30, 23, 0), tz="UTC"
    )

    assert parsed is not None
    assert parsed.due_at == _utc(2026, 12, 1, 23, 59)


@pytest.mark.parametrize(
    "text",
    ["", "   ", "no deadline here", "asap", "!!!", "12345"],
)
def test_non_deadline_text_returns_none(text: str) -> None:
    assert parse_deadline(text, now=NOW) is None


@pytest.mark.parametrize("text", [None, 5, object(), []])
def test_unhashable_or_non_text_input_returns_none(text: object) -> None:
    assert parse_deadline(text, now=NOW) is None  # type: ignore[arg-type]


def test_parsed_deadline_is_frozen() -> None:
    parsed = parse_deadline("2026-12-04", now=NOW)

    assert isinstance(parsed, ParsedDeadline)
    with pytest.raises(Exception):
        parsed.label = "changed"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# strip_deadline_phrase
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Homework due Friday 5pm", "Homework"),
        ("Exam on 2026-12-04 17:00", "Exam"),
        ("payments in 3 hours", "payments"),
        ("Submit the lab report tomorrow at 9am", "Submit the lab report"),
        ("Finish chapter 4 by 4 December", "Finish chapter 4"),
    ],
)
def test_strip_deadline_phrase(text: str, expected: str) -> None:
    assert strip_deadline_phrase(text) == expected


def test_strip_keeps_text_without_deadline() -> None:
    assert strip_deadline_phrase("  no   date  here ") == "no date here"


def test_strip_handles_non_text() -> None:
    assert strip_deadline_phrase(None) == ""  # type: ignore[arg-type]
