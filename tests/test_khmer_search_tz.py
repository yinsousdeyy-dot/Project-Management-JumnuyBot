"""Tests for SCRUM-47 / D-15: Khmer tokenization, FTS5 acceleration, TZ-safe deadlines.

Everything is offline and deterministic: the database is in-memory, reference
instants are injected, and the FTS5 tests skip cleanly when the SQLite build
lacks the extension.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src.config import Database, Settings
from src.conversation_digest import ConversationDigest, parse_period
from src.deadline_parser import parse_deadline, strip_deadline_phrase
from src.message_search import (
    _STOPWORDS_KH,
    _TOKEN_SYNONYMS,
    _WORD_RE,
    MessageSearch,
    is_khmer_stopword,
    tokenize,
)
from src.models import Message

TZ = "Asia/Phnom_Penh"
KHMER_SENTENCE = "កិច្ចការផ្ទះនៃថ្ងៃនេះ សូមដាក់ស្នើមុនថ្ងៃប្រឡង"


def _fts5_available() -> bool:
    """Return whether this SQLite build ships the FTS5 extension."""

    try:
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return True


FTS5_AVAILABLE = _fts5_available()

requires_fts5 = pytest.mark.skipif(
    not FTS5_AVAILABLE, reason="SQLite build has no FTS5 extension"
)


def _seed(db: Database) -> None:
    """Insert a small mixed-language corpus used by the search tests."""

    rows = [
        (1, "Midterm exam for CS101 is next Friday", "2026-11-01T09:00:00+00:00"),
        (2, "The assignment due date is moved to Monday", "2026-11-02T09:00:00+00:00"),
        (3, "Lunch plans at the canteen", "2026-11-03T09:00:00+00:00"),
        (4, "Quiz reminder: bring your student card", "2026-11-04T09:00:00+00:00"),
        (5, "ប្រឡងខ្លី និង កិច្ចការផ្ទះ ថ្ងៃស្អែក", "2026-11-05T09:00:00+00:00"),
    ]
    for message_id, text, date in rows:
        db.add_message(
            Message(chat_id=1, message_id=message_id, text=text, date=date)
        )


def _hits(search: MessageSearch, query: str, **kwargs: object) -> list[tuple[int, float]]:
    """Return ``(message_id, score)`` pairs so two engines compare exactly."""

    return [
        (hit.message.message_id, round(hit.score, 9))
        for hit in search.search(query, **kwargs)
    ]


# ---------------------------------------------------------------------------
# Tokenization
# ---------------------------------------------------------------------------


def test_khmer_sentence_becomes_many_tokens() -> None:
    tokens = tokenize(KHMER_SENTENCE)

    assert len(tokens) > 5
    assert KHMER_SENTENCE not in tokens
    # No single token may swallow the whole unspaced sentence.
    assert max(len(token) for token in tokens) < len(KHMER_SENTENCE)
    # The meaningful words keep a discoverable token.
    assert any("កិច្ច" in token for token in tokens)
    assert any("ប្រឡង" in token for token in tokens)


def test_khmer_chunks_reassemble_the_original_run() -> None:
    text = "ប្រឡងខ្លី"
    tokens = tokenize(text)

    assert tokens
    assert "".join(tokens[:2]) == text


def test_khmer_boundaries_split_runs() -> None:
    # U+17D4 (khan), U+17D6 (camnuc pii kuuh) and U+200B must all break runs.
    for separator in ("\u17d4", "\u17d6", "\u200b", " "):
        left, right = KHMER_SENTENCE.split(" ")[0], "ប្រឡង"
        tokens = tokenize(f"{left}{separator}{right}")
        assert left not in tokens
        assert any(token.startswith("ប្រ") for token in tokens)


def test_ascii_tokenization_is_unchanged() -> None:
    samples = [
        "Homework due Friday 5pm",
        "CS101: Midterm EXAM 2026-12-04 17:00!",
        "  mixed   CASE_with_underscore  ",
        "សួស្តី Assignment 2!",
        "snake_case-dashes.txt",
        "",
    ]

    for sample in samples:
        expected = [
            token
            for token in _WORD_RE.findall(sample.lower())
            if not any("\u1780" <= char <= "\u17ff" for char in token)
        ]
        assert [token for token in tokenize(sample) if token.isascii()] == expected


def test_legacy_word_pattern_name_is_still_exported() -> None:
    assert _WORD_RE.findall("Homework 5pm".lower()) == ["homework", "5pm"]


def test_khmer_stopword_helper_flags_function_words_only() -> None:
    assert {"នៃ", "មួយ", "នេះ", "ក្នុង", "ហើយ"} <= _STOPWORDS_KH
    assert len(_STOPWORDS_KH) >= 15

    for stopword in _STOPWORDS_KH:
        assert is_khmer_stopword(stopword)
    assert not is_khmer_stopword("ថ្ងៃ")
    assert not is_khmer_stopword("ប្រឡង")
    assert not is_khmer_stopword("exam")


# ---------------------------------------------------------------------------
# Bilingual synonyms
# ---------------------------------------------------------------------------


def test_khmer_exam_synonym_expands_to_the_exam_group() -> None:
    group = _TOKEN_SYNONYMS["ប្រឡង"]

    assert {"exam", "quiz", "test", "midterm", "final"} <= group
    assert {"កាលបរិច្ឆេទ"}.isdisjoint(group)


@pytest.mark.parametrize(
    ("khmer", "anchor"),
    [
        ("កាលបរិច្ឆេទ", "deadline"),
        ("ថ្ងៃបញ្ចប់", "deadline"),
        ("ដាក់ស្នើ", "Submit"),
        ("ប្រឡង", "exam"),
        ("ប្រឡងខ្លី", "quiz"),
        ("កិច្ចការផ្ទះ", "homework"),
        ("សេចក្តីប្រកាស", "announcement"),
    ],
)
def test_khmer_synonyms_share_the_ascii_intent_group(
    khmer: str, anchor: str
) -> None:
    assert anchor.lower() in _TOKEN_SYNONYMS[khmer]


def test_khmer_query_matches_english_message_through_synonyms(db: Database) -> None:
    _seed(db)
    search = MessageSearch(db)

    hits = _hits(search, "ប្រឡង")
    message_ids = [message_id for message_id, _ in hits]

    # Message 5 is Khmer-only and must rank first; message 4 carries only the
    # English "quiz", which the synonym group brings in.
    assert message_ids[0] == 5
    assert 4 in message_ids


# ---------------------------------------------------------------------------
# FTS5 accelerator
# ---------------------------------------------------------------------------


@requires_fts5
def test_fts_path_returns_the_same_top_hit_as_the_python_scorer(
    db: Database,
) -> None:
    _seed(db)
    baseline = MessageSearch(db)
    accelerated = MessageSearch(db)

    assert accelerated.enable_fts() is True

    for query in ("exam midterm", "deadline", "student", "quiz", "volleyball"):
        assert _hits(accelerated, query) == _hits(baseline, query), query
    assert _hits(accelerated, "quiz")[0][0] == 4


@requires_fts5
def test_fts_path_honours_chat_ids_scope(db: Database) -> None:
    _seed(db)
    db.add_message(
        Message(
            chat_id=2,
            message_id=10,
            text="Student card pickup at the office",
            date="2026-11-06T09:00:00+00:00",
        )
    )
    baseline = MessageSearch(db)
    accelerated = MessageSearch(db)
    assert accelerated.enable_fts() is True

    for scope in ([1], [2], [1, 2], [999]):
        expected = _hits(baseline, "student", chat_ids=scope)
        assert _hits(accelerated, "student", chat_ids=scope) == expected
    assert [
        message_id
        for message_id, _ in _hits(accelerated, "student", chat_ids=[2])
    ] == [10]


@requires_fts5
def test_fts_path_still_serves_the_ttl_cache(db: Database) -> None:
    _seed(db)
    search = MessageSearch(db)
    assert search.enable_fts() is True

    first = search.search("exam")
    assert len(search.cache) >= 1
    # A second call is served from the cache, so it returns equal objects.
    second = search.search("exam")
    assert [(hit.message.message_id, hit.score) for hit in first] == [
        (hit.message.message_id, hit.score) for hit in second
    ]

    search.rebuild_fts()  # invalidates cached entries
    assert len(search.cache) == 0


@requires_fts5
def test_fts_rebuild_indexes_every_message(db: Database) -> None:
    _seed(db)
    search = MessageSearch(db)

    assert search.enable_fts() is True
    assert search.rebuild_fts() == 5
    stored = db.query("SELECT COUNT(*) AS total FROM messages")[0]["total"]
    indexed = db.query("SELECT COUNT(*) AS total FROM messages_fts")[0]["total"]
    assert indexed == stored == 5


def test_search_without_fts_degrades_silently(db: Database) -> None:
    _seed(db)
    search = MessageSearch(db)

    assert search.rebuild_fts() == 0
    assert search.enable_fts() in (True, False)  # never raises either way
    assert [message_id for message_id, _ in _hits(search, "quiz")]


# ---------------------------------------------------------------------------
# Deadline parsing: local "today" and DD/MM precedence
# ---------------------------------------------------------------------------


def _local_phnom_penh(month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=ZoneInfo(TZ))


def test_strip_and_roll_forward_agree_at_2330_local() -> None:
    reference = _local_phnom_penh(4, 11, 23, 30)
    text = "Homework due 12/04"

    parsed = parse_deadline(text, now=reference, tz=TZ)
    title = strip_deadline_phrase(text, reference, TZ)

    assert parsed is not None
    assert parsed.due_at == datetime(2026, 4, 12, 16, 59, tzinfo=timezone.utc)
    assert parsed.source_text in text
    assert "12/04" not in title
    assert title == "Homework"


def test_strip_uses_the_callers_zone_not_utc_today() -> None:
    # 00:30 on 5 December in Phnom Penh is still 4 December in UTC, so a UTC
    # "today" would keep 4 December in the current year instead of rolling it.
    reference = _local_phnom_penh(12, 5, 0, 30)
    text = "submit 4 December"

    local_parse = parse_deadline(text, now=reference, tz=TZ)
    utc_parse = parse_deadline(text, now=reference.astimezone(timezone.utc), tz="UTC")

    assert local_parse is not None and utc_parse is not None
    assert local_parse.label == "2027-12-04"
    assert utc_parse.label == "2026-12-04"
    # The stripped title removes exactly the phrase the local parse matched.
    title = strip_deadline_phrase(text, reference, TZ)
    assert title == "submit"
    assert local_parse.source_text in text
    assert local_parse.label.split(" ")[0] not in title


def test_strip_defaults_to_utc_for_backwards_compatibility() -> None:
    assert strip_deadline_phrase("Homework due Friday 5pm") == "Homework"
    assert strip_deadline_phrase("  no   date  here ") == "no date here"


def test_numeric_day_month_is_april() -> None:
    reference = datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)

    parsed = parse_deadline("12/04", now=reference, tz=TZ)

    assert parsed is not None
    assert parsed.due_at == datetime(2026, 4, 12, 16, 59, tzinfo=timezone.utc)
    assert parsed.label == "2026-04-12"


def test_iso_date_is_april_twelfth() -> None:
    reference = datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)

    parsed = parse_deadline("2026-04-12", now=reference, tz=TZ)

    assert parsed is not None
    assert parsed.due_at == datetime(2026, 4, 12, 16, 59, tzinfo=timezone.utc)
    assert parsed.label == "2026-04-12"


def test_month_name_wins_over_ambiguous_numeric_digits() -> None:
    reference = datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)

    # The numeric form alone would be read day-first (December 4); the month
    # name is unambiguous and must win.
    parsed = parse_deadline("12/04 December", now=reference, tz=TZ)

    assert parsed is not None
    assert parsed.label == "2026-12-04"
    named = parse_deadline("December 4", now=reference, tz=TZ)
    assert named is not None
    assert named.label == parsed.label


def test_iso_date_wins_over_ambiguous_numeric_digits() -> None:
    reference = datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)

    parsed = parse_deadline("04/12 (2026-12-04)", now=reference, tz=TZ)

    assert parsed is not None
    assert parsed.label == "2026-12-04"
    assert parsed.due_at == datetime(2026, 12, 4, 16, 59, tzinfo=timezone.utc)


def test_numeric_with_year_still_prefers_day_month() -> None:
    reference = datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)

    parsed = parse_deadline("04/12/2027", now=reference, tz=TZ)

    assert parsed is not None
    assert parsed.label == "2027-12-04"
    assert parsed.confidence == "high"


# ---------------------------------------------------------------------------
# Digest topics
# ---------------------------------------------------------------------------


def _digest_settings() -> Settings:
    return Settings(default_timezone=TZ, database_path=":memory:")


def test_digest_topics_exclude_khmer_stopwords(db: Database) -> None:
    for message_id, text in enumerate(
        [
            "កិច្ចការផ្ទះនៃថ្ងៃនេះ សូមដាក់ស្នើក្នុងថ្ងៃនេះ",
            "សូមអានសេចក្តីប្រកាសនេះ ហើយប្រឡងនៅថ្ងៃស្អែក",
            "ប្រឡងខ្លី និង កិច្ចការផ្ទះ មួយ",
        ],
        start=1,
    ):
        db.add_message(
            Message(
                chat_id=100,
                message_id=message_id,
                text=text,
                date=f"2026-05-15T0{message_id}:00:00+00:00",
            )
        )

    digest = ConversationDigest(db, _digest_settings())
    period = parse_period(
        "today", now=datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc), tz_name=TZ
    )
    assert period is not None

    topics = digest.build([100], period)["topics"]

    assert topics
    assert not (set(topics) & _STOPWORDS_KH)
    assert not {"ក្នុ", "មួ", "ហើ", "ដែ", "បា", "និ"} & set(topics)
    assert any("កិច្ច" in topic for topic in topics)


def test_digest_topics_keep_english_behaviour(db: Database) -> None:
    db.add_message(
        Message(
            chat_id=100,
            message_id=1,
            text="exam exam exam review review 2026 please the",
            date="2026-05-15T09:00:00+00:00",
        )
    )
    digest = ConversationDigest(db, _digest_settings())
    period = parse_period(
        "today", now=datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc), tz_name=TZ
    )
    assert period is not None

    assert digest.build([100], period)["topics"] == ["exam", "review"]
