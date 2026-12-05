"""Bare weekdays (no ``next`` prefix) must resolve in ``parse_due_date``.

Reference instant: Sunday 6 December 2026, 10:00 UTC, so the coming Friday is
11 December 2026.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.assignment_manager import parse_due_date
from src.deadline_parser import strip_deadline_phrase

# Sunday 6 December 2026, 10:00 UTC.
SUNDAY = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
# Friday 11 December 2026, 10:00 UTC.
FRIDAY = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)


def test_bare_weekday_without_time_resolves_to_coming_friday() -> None:
    assert parse_due_date("quiz due friday", reference=SUNDAY) == "2026-12-11T23:59:00+00:00"


def test_bare_weekday_with_time_resolves_to_coming_friday_5pm() -> None:
    assert (
        parse_due_date("quiz due friday 5pm", reference=SUNDAY)
        == "2026-12-11T17:00:00+00:00"
    )


def test_bare_weekday_today_means_next_week_not_today() -> None:
    """When today IS Friday, a bare "friday" is the following Friday.

    Chosen deliberately: "strictly after now" avoids scheduling a deadline
    that has already passed (or is about to) today.
    """

    assert (
        parse_due_date("quiz due friday", reference=FRIDAY)
        == "2026-12-18T23:59:00+00:00"
    )


def test_next_weekday_unchanged() -> None:
    assert (
        parse_due_date("quiz due next friday", reference=SUNDAY)
        == "2026-12-11T23:59:00+00:00"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("quiz due today", "2026-12-06T23:59:00+00:00"),
        ("quiz due tomorrow", "2026-12-07T23:59:00+00:00"),
    ],
)
def test_today_and_tomorrow_unchanged(text: str, expected: str) -> None:
    assert parse_due_date(text, reference=SUNDAY) == expected


def test_weekday_inside_longer_word_does_not_match() -> None:
    assert parse_due_date("fridayish", reference=SUNDAY) is None
    assert parse_due_date("notfriday", reference=SUNDAY) is None


def test_strip_deadline_phrase_removes_bare_weekday() -> None:
    assert strip_deadline_phrase("Homework due Friday 5pm") == "Homework"
    assert strip_deadline_phrase("quiz friday") == "quiz"
