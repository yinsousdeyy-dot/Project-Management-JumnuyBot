"""Deterministic natural-language deadline parsing (personal assistant).

The assistant needs to turn phrases such as ``"due Friday 5pm"``,
``"2026-12-04 17:00"`` or ``"in 3 hours"`` into a concrete UTC instant. This
module does that with regular expressions only: there is no network access, no
``datetime.now()`` call outside the documented default, and no dependency on a
third-party date parser. Every public entry point is total, so malformed input
yields ``None`` (or the original text) instead of raising.

Times are resolved in the caller's zone, defaulting to UTC. A bare date means
the end of that day (``23:59``), while ``tonight`` means ``20:00``. Dates
without a year roll forward to the next occurrence, which matches how people
talk about "4 December" in January.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

__all__ = ["ParsedDeadline", "parse_deadline", "strip_deadline_phrase"]

#: Default end-of-day time used when a phrase carries no clock time.
_DEFAULT_HOUR = 23
_DEFAULT_MINUTE = 59

#: ``tonight`` resolves to this hour when no explicit clock time is given.
_TONIGHT_HOUR = 20

_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tues": 1,
    "tue": 1,
    "wednesday": 2,
    "weds": 2,
    "wed": 2,
    "thursday": 3,
    "thurs": 3,
    "thur": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
_WEEKDAY_ALT = "|".join(sorted(_WEEKDAYS, key=len, reverse=True))

_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_NUMERIC_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_DAY_MONTH_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?[\s-]+(" + _MONTH_ALT + r")(?:[\s,]+(\d{4}))?\b",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    r"\b(" + _MONTH_ALT + r")[\s]+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_IN_RE = re.compile(
    r"\bin\s+(\d{1,3})\s+"
    r"(minutes?|mins?|hours?|hrs?|days?)\b",
    re.IGNORECASE,
)
_DAY_WORD_RE = re.compile(r"\b(today|tonight|tomorrow)\b", re.IGNORECASE)
_WEEKDAY_RE = re.compile(
    r"\b(?:(next|this)\s+)?(" + _WEEKDAY_ALT + r")\b", re.IGNORECASE
)
_TIME_COLON_RE = re.compile(
    r"\b([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?\s*([ap]\.?m\.?)?", re.IGNORECASE
)
_TIME_MERIDIEM_RE = re.compile(
    r"\b(1[0-2]|0?[1-9])\s*([ap]\.?m\.?)\b", re.IGNORECASE
)
_TRAILING_CONNECTIVE_RE = re.compile(
    r"(?:[\s,]+(?:due|by|on|before|until|at|for|this|next|the))+$", re.IGNORECASE
)
_LEADING_CONNECTIVE_RE = re.compile(
    r"^(?:due|by|on|before|until|at|for)\s+", re.IGNORECASE
)
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ParsedDeadline:
    """A deadline extracted from free text.

    Attributes:
        due_at: Timezone-aware instant in UTC.
        label: Short human-readable rendering such as ``"2026-12-04 17:00"``.
        has_time: Whether the phrase named a clock time (or an implicit one).
        confidence: ``"high"`` for explicit dates and offsets, ``"low"`` when
            the phrase relies on an ambiguous weekday.
        source_text: The slice of the input that produced this deadline.
    """

    due_at: datetime
    label: str
    has_time: bool
    confidence: str
    source_text: str


@dataclass
class _Match:
    """Internal parse result carrying the spans needed for stripping."""

    due_local: datetime
    has_time: bool
    confidence: str
    spans: list[tuple[int, int]]
    source_text: str


def _resolve_zone(tz: str | tzinfo | None) -> tzinfo:
    """Return a usable ``tzinfo``, falling back to UTC for unknown names."""

    if isinstance(tz, tzinfo):
        return tz
    if isinstance(tz, str) and tz.strip():
        try:
            return ZoneInfo(tz.strip())
        except Exception:
            return timezone.utc
    return timezone.utc


def _local_now(now: datetime | None, zone: tzinfo) -> datetime:
    """Return ``now`` in ``zone``, defaulting to the current UTC instant."""

    if now is None:
        return datetime.now(timezone.utc).astimezone(zone)
    if now.tzinfo is None:
        return now.replace(tzinfo=zone)
    return now.astimezone(zone)


def _apply_meridiem(hour: int, marker: str | None) -> int:
    """Convert a 12-hour clock hour into 24-hour form using am/pm."""

    if not marker:
        return hour
    text = marker.lower().replace(".", "")
    if text == "pm" and hour < 12:
        return hour + 12
    if text == "am" and hour == 12:
        return 0
    return hour


def _find_time(text: str) -> tuple[int, int, tuple[int, int]] | None:
    """Return ``(hour, minute, span)`` for the first clock time in ``text``."""

    match = _TIME_COLON_RE.search(text)
    if match:
        hour = _apply_meridiem(int(match.group(1)), match.group(3))
        minute = int(match.group(2))
        if 0 <= hour <= 23:
            return hour, minute, match.span()

    match = _TIME_MERIDIEM_RE.search(text)
    if match:
        hour = _apply_meridiem(int(match.group(1)), match.group(2))
        return hour, 0, match.span()
    return None


def _normalize_year(value: str | None, fallback: int) -> int:
    """Return a four-digit year from a captured group of 2 or 4 digits."""

    if not value:
        return fallback
    year = int(value)
    if year < 100:
        return 2000 + year
    return year


def _combine(day: date, hour: int, minute: int, zone: tzinfo) -> datetime:
    """Build a timezone-aware datetime for ``day`` at ``hour:minute``."""

    return datetime.combine(day, time(hour, minute), tzinfo=zone)


def _format_label(moment: datetime, has_time: bool) -> str:
    """Render a short, locale-independent label for ``moment``."""

    if has_time:
        return f"{moment:%Y-%m-%d %H:%M}"
    return f"{moment:%Y-%m-%d}"


def _span_text(text: str, spans: list[tuple[int, int]]) -> str:
    """Return the concatenated matched slices in their original order."""

    ordered = sorted(spans)
    return " ".join(text[start:end].strip() for start, end in ordered).strip()


def _roll_forward(day: date, today: date) -> date:
    """Move a year-less date to the next occurrence on or after ``today``."""

    if day >= today:
        return day
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        # 29 February in a non-leap target year: fall back to 28 February.
        return day.replace(year=day.year + 1, day=28)


def _match_deadline(text: str, now_local: datetime) -> _Match | None:
    """Find the first deadline expression in ``text``.

    Args:
        text: Free text that may contain a date, a relative phrase or a clock
            time.
        now_local: Reference instant already expressed in the caller's zone.

    Returns:
        A populated :class:`_Match`, or ``None`` when nothing parseable is
        present or the calendar date does not exist.
    """

    zone = now_local.tzinfo or timezone.utc
    today = now_local.date()
    time_info = _find_time(text)
    explicit_time = time_info is not None
    hour, minute = (
        (time_info[0], time_info[1]) if time_info else (_DEFAULT_HOUR, _DEFAULT_MINUTE)
    )
    time_span = time_info[2] if time_info else None

    def package(
        day: date,
        has_time: bool,
        confidence: str,
        anchor: tuple[int, int],
    ) -> _Match:
        spans = [anchor]
        if explicit_time and time_span is not None:
            if time_span not in spans:
                spans.append(time_span)
        return _Match(
            due_local=_combine(day, hour, minute, zone),
            has_time=has_time,
            confidence=confidence,
            spans=spans,
            source_text=_span_text(text, spans),
        )

    match = _ISO_RE.search(text)
    if match:
        try:
            day = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
        return package(day, explicit_time, "high", match.span())

    # Month names and ISO dates win over the ambiguous ``DD/MM`` form, so
    # "12/04 April" or "12/04/2026 (2026-04-12)" is read as April, not December.
    match = _DAY_MONTH_RE.search(text)
    if match:
        day_number = int(match.group(1))
        month_number = _MONTHS.get(match.group(2).lower())
        if month_number is None:
            return None
        year_given = match.group(3)
        year = _normalize_year(year_given, today.year)
        try:
            day = date(year, month_number, day_number)
        except ValueError:
            return None
        if not year_given:
            day = _roll_forward(day, today)
        confidence = "high" if year_given else "low"
        return package(day, explicit_time, confidence, match.span())

    match = _MONTH_DAY_RE.search(text)
    if match:
        month_number = _MONTHS.get(match.group(1).lower())
        day_number = int(match.group(2))
        if month_number is None:
            return None
        year_given = match.group(3)
        year = _normalize_year(year_given, today.year)
        try:
            day = date(year, month_number, day_number)
        except ValueError:
            return None
        if not year_given:
            day = _roll_forward(day, today)
        confidence = "high" if year_given else "low"
        return package(day, explicit_time, confidence, match.span())

    # Cambodia writes dates day-first, so ``12/04`` is 12 April. A year makes
    # the intent explicit and raises confidence; without one the date rolls
    # forward to its next occurrence.
    match = _NUMERIC_RE.search(text)
    if match:
        day_number = int(match.group(1))
        month_number = int(match.group(2))
        if not (1 <= month_number <= 12 and 1 <= day_number <= 31):
            return None
        year_given = match.group(3)
        year = _normalize_year(year_given, today.year)
        try:
            day = date(year, month_number, day_number)
        except ValueError:
            return None
        if not year_given:
            day = _roll_forward(day, today)
        confidence = "high" if year_given else "low"
        return package(day, explicit_time, confidence, match.span())

    match = _IN_RE.search(text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        if unit.startswith("min"):
            delta = timedelta(minutes=amount)
        elif unit.startswith("h"):
            delta = timedelta(hours=amount)
        else:
            delta = timedelta(days=amount)
        due = (now_local + delta).replace(microsecond=0)
        return _Match(
            due_local=due,
            has_time=True,
            confidence="high",
            spans=[match.span()],
            source_text=match.group(0).strip(),
        )

    match = _DAY_WORD_RE.search(text)
    if match:
        word = match.group(1).lower()
        if word == "today":
            day = today
            has_time = explicit_time
        elif word == "tonight":
            day = today
            has_time = True
            if not explicit_time:
                hour, minute = _TONIGHT_HOUR, 0
        else:
            day = today + timedelta(days=1)
            has_time = explicit_time
        spans = [match.span()]
        if explicit_time and time_span is not None:
            spans.append(time_span)
        return _Match(
            due_local=_combine(day, hour, minute, zone),
            has_time=has_time,
            confidence="high",
            spans=spans,
            source_text=_span_text(text, spans),
        )

    match = _WEEKDAY_RE.search(text)
    if match:
        modifier = (match.group(1) or "").lower()
        target = _WEEKDAYS.get(match.group(2).lower())
        if target is None:
            return None
        ahead = (target - today.weekday()) % 7
        if ahead == 0 and modifier != "this":
            ahead = 7
        day = today + timedelta(days=ahead)
        confidence = "high" if modifier else "low"
        return package(day, explicit_time, confidence, match.span())

    if explicit_time and time_span is not None:
        # A bare clock time means "today at that time". The confidence is low
        # because the day had to be inferred.
        return package(today, True, "low", time_span)

    return None


def parse_deadline(
    text: str,
    now: datetime | None = None,
    tz: str = "UTC",
) -> ParsedDeadline | None:
    """Extract the first deadline from ``text``.

    Supported shapes include ISO dates (``2026-12-04`` and
    ``2026-12-04 17:00``), ``DD/MM/YYYY``, ``4 Dec 2026``, ``Dec 4 2026``,
    ``4 December``, ``today`` / ``tonight`` / ``tomorrow``, ``in 3 hours``,
    weekday names with an optional ``next`` / ``this`` prefix, and clock times
    written as ``17:00``, ``5pm`` or ``5:30 pm``.

    Args:
        text: Free text to scan.
        now: Reference instant. Naive values are interpreted in ``tz``.
        tz: IANA zone name used to resolve wall-clock times. Unknown names fall
            back to UTC.

    Returns:
        A :class:`ParsedDeadline` with a UTC ``due_at``, or ``None`` when no
        deadline is present. This function never raises.
    """

    if not isinstance(text, str) or not text.strip():
        return None
    try:
        zone = _resolve_zone(tz)
        now_local = _local_now(now, zone)
        match = _match_deadline(text, now_local)
        if match is None:
            return None
        due_at = match.due_local.astimezone(timezone.utc)
        return ParsedDeadline(
            due_at=due_at,
            label=_format_label(match.due_local, match.has_time),
            has_time=match.has_time,
            confidence=match.confidence,
            source_text=match.source_text,
        )
    except Exception:
        # Parsing is best effort: a weird string must never break the handler.
        return None


def strip_deadline_phrase(
    text: str,
    now: datetime | None = None,
    tz: str = "UTC",
) -> str:
    """Return ``text`` with its deadline expression and connectives removed.

    ``"Homework due Friday 5pm"`` becomes ``"Homework"``. When no deadline is
    recognized the input is returned with whitespace collapsed.

    The reference instant and zone must match the caller's
    :func:`parse_deadline` call: the roll-forward of a year-less date happens in
    the caller's local ``today``, so stripping in a different zone would remove
    a phrase for a different day around local midnight.

    Args:
        text: Free text that may contain a deadline phrase.
        now: Reference instant. Naive values are interpreted in ``tz``.
        tz: IANA zone name used to resolve wall-clock phrases. Unknown names
            fall back to UTC.

    Returns:
        The remaining text, never ``None``.
    """

    if not isinstance(text, str):
        return ""
    cleaned = text
    try:
        zone = _resolve_zone(tz)
        match = _match_deadline(text, _local_now(now, zone))
    except Exception:
        match = None
    if match is not None:
        for start, end in sorted(match.spans, reverse=True):
            cleaned = cleaned[:start] + " " + cleaned[end:]
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    cleaned = _TRAILING_CONNECTIVE_RE.sub("", cleaned).strip()
    cleaned = _LEADING_CONNECTIVE_RE.sub("", cleaned).strip()
    return cleaned.strip(" ,.;:-")
