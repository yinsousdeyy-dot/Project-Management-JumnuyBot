"""Deterministic conversation digests over a period of stored messages.

The digest engine answers questions such as "the conversation of today" or
"the last 7 days" for one or more chats. It is fully deterministic and
offline: counts, per-day activity, top speakers and topics are computed from
the stored messages alone. An optional summarizer may replace the textual
summary, but the numbers never depend on it.

Windows are calendar based in a configured timezone. :func:`parse_period` maps
free text onto one of the :data:`DIGEST_PERIODS` presets or a custom "N days" /
"N weeks" window, and returns ``None`` when the text names no period at all.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.config import Database, Settings
from src.message_search import is_khmer_stopword, tokenize
from src.models import Message
from src.source_references import render_sources

try:  # Reuse the existing conflict heuristic; a rename must not break digests.
    from src.announcement_summary import _has_conflicting_dates
except ImportError:  # pragma: no cover - only when the summarizer is absent
    def _has_conflicting_dates(messages: Iterable[Message]) -> bool:
        """Fallback conflict check: never claims the digest is uncertain."""

        return False

__all__ = [
    "DIGEST_PERIODS",
    "PERIOD_PRESETS",
    "ConversationDigest",
    "DigestPeriod",
    "parse_period",
    "resolve_period",
]

#: Preset window lengths in days. ``all`` is open-ended and uses ``0``.
PERIOD_PRESETS: dict[str, int] = {
    "today": 1,
    "yesterday": 1,
    "week": 7,
    "month": 30,
    "all": 0,
}

#: Preset names accepted by :func:`resolve_period`, in display order.
DIGEST_PERIODS: tuple[str, ...] = ("today", "yesterday", "week", "month", "all")

#: Maximum number of rendered citations and recent-message lines.
MAX_SOURCES = 8

#: Maximum length of a source or recent-message excerpt, in characters.
EXCERPT_LIMIT = 160

#: Maximum number of keywords reported in ``topics``.
MAX_TOPICS = 8

#: Maximum number of speakers reported in ``top_speakers``.
MAX_SPEAKERS = 5

#: Hard ceiling for a Telegram reply, kept below the 4096 character limit.
MAX_REPLY_CHARS = 3500

#: Shown when the window contains messages that mention conflicting dates.
UNCERTAIN_NOTE = (
    "Uncertain: these messages mention different dates, "
    "so check the deadlines yourself."
)

_PERIOD_LABELS: dict[str, str] = {
    "today": "today",
    "yesterday": "yesterday",
    "week": "this week",
    "month": "this month",
    "all": "all time",
}

# "3 days", "last 5 days", "past 2 weeks", "in 2 weeks". The preset spellings
# "7 days" and "30 days" are mapped onto the week and month presets below.
_CUSTOM_RE = re.compile(r"\b(\d{1,3})\s*(day|days|week|weeks)\b")
_TO_DAY_RE = re.compile(r"\bto day\b")
_APOSTROPHES = "'\u2019"
_WORD_RE = re.compile(r"[a-z0-9]+")

# Tokens too common to describe what a conversation is about. Tokens shorter
# than three characters and pure numbers are dropped before this set applies.
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "this",
        "that",
        "these",
        "those",
        "from",
        "have",
        "has",
        "had",
        "will",
        "would",
        "should",
        "could",
        "your",
        "you",
        "our",
        "they",
        "them",
        "their",
        "there",
        "here",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "how",
        "are",
        "was",
        "were",
        "not",
        "but",
        "all",
        "any",
        "can",
        "may",
        "just",
        "now",
        "new",
        "out",
        "its",
        "about",
        "into",
        "than",
        "then",
        "also",
        "more",
        "most",
        "some",
        "such",
        "only",
        "very",
        "been",
        "being",
        "does",
        "did",
        "done",
        "please",
        "message",
        "messages",
        "http",
        "https",
        "www",
        "com",
        "org",
        "net",
    }
)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _resolve_tz(tz_name: str | None) -> tzinfo:
    """Return a ``ZoneInfo`` for ``tz_name``, falling back to UTC.

    Args:
        tz_name: IANA timezone name such as ``"Asia/Bangkok"``.

    Returns:
        A ``tzinfo`` usable for window and day-boundary arithmetic.
    """

    name = (tz_name or "").strip()
    if not name or name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _utc_now(moment: datetime | None) -> datetime:
    """Return ``moment`` as an aware UTC datetime, defaulting to now."""

    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None or moment.utcoffset() is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _local_midnight(day: date, tz: tzinfo) -> datetime:
    """Return local midnight at the start of ``day`` in ``tz``."""

    return datetime(day.year, day.month, day.day, tzinfo=tz)


def _parse_moment(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware datetime, else ``None``.

    Naive timestamps are rejected so the digest never guesses a timezone.
    """

    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _normalise_text(text: Any) -> str:
    """Lowercase ``text``, drop apostrophes and collapse whitespace."""

    if not isinstance(text, str):
        return ""
    cleaned = text.strip().lower()
    for mark in _APOSTROPHES:
        cleaned = cleaned.replace(mark, "")
    return " ".join(cleaned.split())


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DigestPeriod:
    """A closed-open time window ``[start, end)`` with a display label.

    Attributes:
        key: Preset key (``"today"``, ``"week"``, ...) or ``"custom"``.
        label: Human-readable window name used in summaries and replies.
        days: Window length in days, ``0`` for an open-ended window.
        start: Inclusive aware start instant.
        end: Exclusive aware end instant.
    """

    key: str
    label: str
    days: int
    start: datetime
    end: datetime

    def contains(self, moment: datetime) -> bool:
        """Return whether ``moment`` falls inside the window.

        Naive datetimes, non-datetime values and broken comparisons return
        ``False`` instead of raising.
        """

        if not isinstance(moment, datetime):
            return False
        try:
            if moment.tzinfo is None or moment.utcoffset() is None:
                return False
            return self.start <= moment < self.end
        except (TypeError, ValueError):
            return False


def _preset_period(key: str, reference: datetime, tz: tzinfo) -> DigestPeriod:
    """Build the window for a preset ``key`` around ``reference``."""

    today = reference.astimezone(tz).date()
    tomorrow = _local_midnight(today + timedelta(days=1), tz)

    if key == "today":
        start = _local_midnight(today, tz)
        return DigestPeriod(key, _PERIOD_LABELS[key], 1, start, tomorrow)

    if key == "yesterday":
        start = _local_midnight(today - timedelta(days=1), tz)
        end = _local_midnight(today, tz)
        return DigestPeriod(key, _PERIOD_LABELS[key], 1, start, end)

    if key == "week":
        start = _local_midnight(today - timedelta(days=6), tz)
        return DigestPeriod(key, _PERIOD_LABELS[key], 7, start, tomorrow)

    if key == "month":
        start = _local_midnight(today - timedelta(days=29), tz)
        return DigestPeriod(key, _PERIOD_LABELS[key], 30, start, tomorrow)

    # ``all`` covers every stored message; ``end`` is a little past now so a
    # message written this second is still included.
    start = datetime(1970, 1, 1, tzinfo=timezone.utc)
    end = reference + timedelta(seconds=1)
    return DigestPeriod("all", _PERIOD_LABELS["all"], 0, start, end)


def _custom_period(days: int, reference: datetime, tz: tzinfo) -> DigestPeriod:
    """Build a ``days``-long window ending at tomorrow's local midnight."""

    today = reference.astimezone(tz).date()
    start = _local_midnight(today - timedelta(days=max(days - 1, 0)), tz)
    end = _local_midnight(today + timedelta(days=1), tz)
    return DigestPeriod("custom", f"the last {_plural(days, 'day')}", days, start, end)


def parse_period(
    text: str,
    *,
    now: datetime | None = None,
    tz_name: str = "UTC",
) -> DigestPeriod | None:
    """Parse a free-text period description into a :class:`DigestPeriod`.

    Accepted spellings (ASCII, case-insensitive) include ``today``,
    ``yesterday``, ``week``/``this week``/``last week``, ``month``,
    ``30 days``, ``all``/``everything`` and custom windows such as
    ``"last 5 days"`` or ``"in 2 weeks"``.

    Args:
        text: User text that may name a period.
        now: Reference instant, injectable for deterministic windows.
        tz_name: Timezone used to resolve local day boundaries.

    Returns:
        The matching window, or ``None`` when the text names no period. A bare
        ``"day"`` is deliberately not a period.
    """

    cleaned = _normalise_text(text)
    if not cleaned:
        return None
    reference = _utc_now(now)
    tz = _resolve_tz(tz_name)
    tokens = set(_WORD_RE.findall(cleaned))

    match = _CUSTOM_RE.search(cleaned)
    if match is not None:
        amount = int(match.group(1))
        unit = match.group(2)
        days = amount * 7 if unit.startswith("week") else amount
        if days <= 0:
            return None
        if unit.startswith("day"):
            if days == PERIOD_PRESETS["week"]:
                return _preset_period("week", reference, tz)
            if days == PERIOD_PRESETS["month"]:
                return _preset_period("month", reference, tz)
        return _custom_period(days, reference, tz)

    if "yesterday" in tokens or "yesterdays" in tokens:
        return _preset_period("yesterday", reference, tz)
    if (
        "today" in tokens
        or "todays" in tokens
        or "todaysummary" in tokens
        or _TO_DAY_RE.search(cleaned)
    ):
        return _preset_period("today", reference, tz)
    if tokens & {"week", "weeks"}:
        return _preset_period("week", reference, tz)
    if tokens & {"month", "months"}:
        return _preset_period("month", reference, tz)
    if tokens & {"all", "everything", "alltime"}:
        return _preset_period("all", reference, tz)
    return None


def resolve_period(
    name: str,
    *,
    now: datetime | None = None,
    tz_name: str = "UTC",
) -> DigestPeriod:
    """Resolve a preset name or free-text period, defaulting to today.

    Args:
        name: Preset key (one of :data:`DIGEST_PERIODS`) or free text.
        now: Reference instant, injectable for deterministic windows.
        tz_name: Timezone used to resolve local day boundaries.

    Returns:
        A :class:`DigestPeriod`; unknown input yields the ``today`` window.
    """

    key = _normalise_text(name)
    reference = _utc_now(now)
    tz = _resolve_tz(tz_name)
    if key in PERIOD_PRESETS:
        return _preset_period(key, reference, tz)
    parsed = parse_period(name, now=reference, tz_name=tz_name)
    if parsed is not None:
        return parsed
    return _preset_period("today", reference, tz)


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _excerpt(text: str, limit: int = EXCERPT_LIMIT) -> str:
    """Collapse whitespace in ``text`` and cap it at ``limit`` characters."""

    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(limit - 3, 0)].rstrip() + "..."


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce ``value`` to ``int``, returning ``default`` when impossible."""

    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _speaker(message: Message) -> str:
    """Return the display name for ``message``, never empty."""

    name = (message.sender_name or "").strip()
    if name:
        return name
    user_id = _as_int(message.user_id)
    if user_id:
        return f"user #{user_id}"
    return "unknown"


def _plural(count: int, word: str) -> str:
    """Return ``"1 word"`` or ``"2 words"``."""

    return f"{count} {word}" + ("" if count == 1 else "s")


def _deterministic_summary(
    label: str,
    stats: dict[str, int],
    by_day: list[dict[str, Any]],
    topics: list[str],
    chat_count: int,
) -> str:
    """Compose a 2-4 sentence summary from the computed statistics."""

    if stats["messages"] == 0:
        return f"No messages were stored for {label}."

    sentences = [
        f"Conversation digest for {label}: {_plural(stats['messages'], 'message')} "
        f"from {_plural(stats['participants'], 'participant')} in "
        f"{_plural(chat_count, 'chat')}."
    ]
    sentences.append(
        f"Shared content: {_plural(stats['files'], 'file')}, "
        f"{_plural(stats['photos'], 'photo')} and "
        f"{_plural(stats['media'], 'media item')} in total."
    )
    if by_day:
        busiest = max(by_day, key=lambda row: (row["count"], row["date"]))
        sentences.append(
            f"The busiest day was {busiest['date']} with "
            f"{_plural(busiest['count'], 'message')}."
        )
    if topics:
        sentences.append("Top topics: " + ", ".join(topics[:5]) + ".")
    return " ".join(sentences)


# ---------------------------------------------------------------------------
# Digest engine
# ---------------------------------------------------------------------------


class ConversationDigest:
    """Build deterministic conversation digests for one or more chats.

    Args:
        db: Shared SQLite storage.
        settings: Runtime configuration; ``default_timezone`` sets local days.
        summarizer: Optional object exposing
            ``summarize(messages, period_label=...) -> dict``. Its textual
            summary is used when non-empty; failures fall back silently.
    """

    def __init__(
        self,
        db: Database,
        settings: Settings,
        summarizer: Any | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.summarizer = summarizer

    # -- public API --------------------------------------------------------

    def build(
        self, chat_ids: Iterable[int], period: DigestPeriod
    ) -> dict[str, Any]:
        """Collect the messages of ``period`` and compute digest statistics.

        Args:
            chat_ids: Chats to include. Unparseable identifiers are skipped.
            period: Window produced by :func:`parse_period` or
                :func:`resolve_period`.

        Returns:
            A mapping with counts, per-day activity, speakers, topics, a
            deterministic summary and up to :data:`MAX_SOURCES` citations.
            Unexpected failures return ``{"ok": False, "reply": ...}``.
        """

        try:
            return self._build(chat_ids, period)
        except Exception:  # noqa: BLE001 - a digest must never crash the bot
            return {
                "ok": False,
                "reply": "Could not build the conversation digest. Please try again.",
            }

    def digest(
        self,
        chat_ids: Iterable[int],
        query: str = "today",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resolve ``query`` to a period and return the digest plus a reply.

        Args:
            chat_ids: Chats to include.
            query: Period text such as ``"today"`` or ``"last 7 days"``.
            now: Reference instant, injectable for deterministic windows.

        Returns:
            The :meth:`build` mapping with a ready-to-send ``reply`` string
            (under :data:`MAX_REPLY_CHARS`), or the failure mapping unchanged.
        """

        tz_name = getattr(self.settings, "default_timezone", "UTC") or "UTC"
        period = parse_period(query, now=now, tz_name=tz_name)
        if period is None:
            period = resolve_period("today", now=now, tz_name=tz_name)

        result = self.build(chat_ids, period)
        if not result.get("ok", False):
            return result
        result["reply"] = self._render_reply(result)
        return result

    # -- computation -------------------------------------------------------

    def _build(
        self, chat_ids: Iterable[int], period: DigestPeriod
    ) -> dict[str, Any]:
        """Implementation of :meth:`build`; may raise and be wrapped."""

        ids: list[int] = []
        for chat_id in chat_ids or []:
            try:
                ids.append(int(chat_id))
            except (TypeError, ValueError):
                continue

        # A one-day slack absorbs timezone-offset differences between the
        # stored strings and the window edges; ``period.contains`` then does
        # the exact filtering.
        since = (period.start - timedelta(days=1)).isoformat(timespec="seconds")
        messages = self.db.list_messages_for_chats(ids, since=since) if ids else []

        tz = _resolve_tz(getattr(self.settings, "default_timezone", "UTC"))
        windowed: list[tuple[datetime, Message]] = []
        for message in messages:
            moment = _parse_moment(message.date)
            if moment is None or not period.contains(moment):
                continue
            windowed.append((moment, message))
        windowed.sort(key=lambda item: item[0])

        window_messages = [message for _, message in windowed]

        stats = {
            "messages": len(window_messages),
            "participants": len(
                {
                    _as_int(message.user_id)
                    for message in window_messages
                    if _as_int(message.user_id)
                }
            ),
            "files": sum(
                1 for message in window_messages if message.media_type == "document"
            ),
            "photos": sum(
                1 for message in window_messages if message.media_type == "photo"
            ),
            "media": sum(1 for message in window_messages if message.has_media),
            "links": sum(
                1
                for message in window_messages
                if "http://" in (message.text or "").lower()
                or "https://" in (message.text or "").lower()
            ),
        }

        day_counts: Counter[str] = Counter()
        for moment, _ in windowed:
            day_counts[moment.astimezone(tz).date().isoformat()] += 1
        by_day = [
            {"date": day, "count": count}
            for day, count in sorted(day_counts.items())
        ]

        speaker_counts: Counter[str] = Counter(
            _speaker(message) for message in window_messages
        )
        top_speakers = [
            {"name": name, "count": count}
            for name, count in sorted(
                speaker_counts.items(), key=lambda item: (-item[1], item[0])
            )[:MAX_SPEAKERS]
        ]

        topics = self._topics(window_messages)

        sources = [
            {
                "chat_id": message.chat_id,
                "message_id": message.message_id,
                "date": message.date,
                "text": _excerpt(message.text),
            }
            for message in reversed([m for _, m in windowed][-MAX_SOURCES:])
        ]

        chat_count = len({_as_int(message.chat_id) for message in window_messages})
        uncertain = False
        if window_messages:
            try:
                uncertain = bool(_has_conflicting_dates(window_messages))
            except Exception:  # noqa: BLE001 - uncertainty is advisory only
                uncertain = False

        summary = _deterministic_summary(period.label, stats, by_day, topics, chat_count)
        used_ai = False
        ai_failed = False
        if self.summarizer is not None and window_messages:
            summary, used_ai, ai_failed = self._summarizer_text(
                window_messages, period, summary
            )

        return {
            "ok": True,
            "period": period.key,
            "label": period.label,
            "start": period.start.isoformat(timespec="seconds"),
            "end": period.end.isoformat(timespec="seconds"),
            "messages": stats["messages"],
            "participants": stats["participants"],
            "files": stats["files"],
            "photos": stats["photos"],
            "media": stats["media"],
            "links": stats["links"],
            "by_day": by_day,
            "top_speakers": top_speakers,
            "topics": topics,
            "summary": summary,
            "sources": sources,
            "used_ai": used_ai,
            "chat_count": chat_count,
            "uncertain": uncertain,
            # Only summarizer-backed builds can report an AI failure, so the
            # key is absent (not merely False) when no summarizer ran.
            **(
                {"ai_failed": ai_failed}
                if self.summarizer is not None and window_messages
                else {}
            ),
        }

    def _topics(self, messages: Iterable[Message]) -> list[str]:
        """Return the most frequent meaningful keywords, most common first.

        Khmer function words are dropped the same way English stopwords are:
        they are frequent by construction and would otherwise fill the topic
        list. The filter is applied here only, never in the search scorer, so
        queries still match everything they matched before.
        """

        counts: Counter[str] = Counter()
        for message in messages:
            for token in tokenize(message.text or ""):
                if len(token) < 3 or token.isdigit() or token in _STOPWORDS:
                    continue
                if is_khmer_stopword(token):
                    continue
                counts[token] += 1
        return [
            token
            for token, _ in sorted(
                counts.items(), key=lambda item: (-item[1], item[0])
            )[:MAX_TOPICS]
        ]

    def _summarizer_text(
        self,
        messages: list[Message],
        period: DigestPeriod,
        fallback: str,
    ) -> tuple[str, bool, bool]:
        """Return ``(summary, used_ai, ai_failed)`` using the summarizer."""

        try:
            result = self.summarizer.summarize(messages, period_label=period.label)
        except Exception:  # noqa: BLE001 - summarizer failures are non-fatal
            return fallback, False, False

        if isinstance(result, dict):
            text = str(result.get("summary") or "").strip()
            ai_failed = bool(result.get("ai_failed", False))
            # A non-empty text alone does not prove the AI answered: the
            # summarizer's extractive fallback is text too, so trust its
            # ``used_ai`` flag and keep the old heuristic only when the
            # summarizer result does not carry one.
            used_ai = bool(result.get("used_ai", True)) if text else False
        elif isinstance(result, str):
            text = result.strip()
            ai_failed = False
            used_ai = bool(text)
        else:
            text = ""
            ai_failed = False
            used_ai = False
        return (text, used_ai, ai_failed) if text else (fallback, False, ai_failed)

    # -- reply rendering ---------------------------------------------------

    def _render_reply(self, result: dict[str, Any]) -> str:
        """Render the digest as one Telegram-ready plain-text message."""

        lines: list[str] = [
            f"Conversation digest - {result.get('label') or 'today'}",
            "",
            str(result.get("summary") or ""),
            "",
            "Stats",
            f"- Messages: {result.get('messages', 0)}",
            f"- People: {result.get('participants', 0)}",
            f"- Files: {result.get('files', 0)}",
            f"- Photos: {result.get('photos', 0)}",
            f"- Media: {result.get('media', 0)}",
            f"- Links: {result.get('links', 0)}",
        ]

        by_day = list(result.get("by_day") or [])
        if by_day:
            busiest = max(by_day, key=lambda row: (row["count"], row["date"]))
            lines += [
                "",
                f"Busiest day: {busiest['date']} ({_plural(busiest['count'], 'message')})",
            ]

        topics = list(result.get("topics") or [])
        if topics:
            lines += ["", "Top topics: " + ", ".join(topics)]

        speakers = list(result.get("top_speakers") or [])
        if speakers:
            lines += ["", "Top speakers:"]
            for speaker in speakers:
                lines.append(f"- {speaker['name']} ({speaker['count']})")

        recent = [self._recent_line(source) for source in result.get("sources") or []]

        sources_text = render_sources(result.get("sources") or [])
        source_lines = (
            ["", "Sources:", *sources_text.splitlines()] if sources_text else []
        )

        tail = f"\n{UNCERTAIN_NOTE}" if result.get("uncertain") else ""

        def compose(recent_lines: list[str]) -> str:
            sections_lines = list(lines)
            if recent_lines:
                sections_lines += ["", "Recent messages", *recent_lines]
            sections_lines += source_lines
            return "\n".join(sections_lines)

        body = compose(recent)
        while recent and len(body) + len(tail) > MAX_REPLY_CHARS:
            recent.pop()
            body = compose(recent)
        if len(body) + len(tail) > MAX_REPLY_CHARS:
            room = max(MAX_REPLY_CHARS - len(tail) - 3, 0)
            body = body[:room].rstrip() + "..."
        return body + tail

    def _recent_line(self, source: dict[str, Any]) -> str:
        """Render one citation as ``- [YYYY-MM-DD] Name: excerpt``."""

        raw_date = str(source.get("date") or "")
        moment = _parse_moment(raw_date)
        tz = _resolve_tz(getattr(self.settings, "default_timezone", "UTC"))
        day = moment.astimezone(tz).date().isoformat() if moment else raw_date[:10]
        name = self._source_speaker(source)
        text = _excerpt(str(source.get("text") or "")) or "(no text)"
        return f"- [{day}] {name}: {text}"

    def _source_speaker(self, source: dict[str, Any]) -> str:
        """Look up the sender of a cited message, falling back to ``unknown``."""

        try:
            message = self.db.get_message(
                _as_int(source.get("chat_id")), _as_int(source.get("message_id"))
            )
        except Exception:  # noqa: BLE001 - the citation is still useful
            message = None
        return _speaker(message) if message is not None else "unknown"
