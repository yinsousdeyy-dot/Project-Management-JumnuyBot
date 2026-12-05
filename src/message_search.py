"""Keyword and intent search with a TTL cache (SCRUM-33).

This module provides the student-facing search feature: :class:`MessageSearch`
ranks stored Telegram messages against a free-text query, expands common
intent synonyms (deadline/due, exam/quiz, ...), and caches results so repeated
queries do not re-score the whole corpus. :class:`TTLCache` is a tiny
monotonic-clock cache shared here and reused by the reliability module.

Tokenization is bilingual. ASCII (and other space-delimited scripts) keeps the
historical behaviour of lowercased alphanumeric runs, while Khmer — which is
written without word spaces — is split into syllable-ish chunks plus overlapping
two-chunk shingles, so one long run no longer becomes a single unusable blob.

:meth:`MessageSearch.enable_fts` optionally creates an FTS5 table used as a
candidate accelerator; a SQLite build without FTS5 silently keeps the Python
scorer. The implementation is fully offline and deterministic: scoring never
calls ``datetime.now()``; recency is derived only from the stored message dates.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from src.config import Database
from src.models import Message, SearchHit

# ---------------------------------------------------------------------------
# Intent synonyms
# ---------------------------------------------------------------------------

# Each group is a set of interchangeable intents. Tokens may appear in more
# than one group (e.g. "assignment" belongs to both the deadline and the task
# vocabulary); the maps below merge every group a token belongs to.
_INTENT_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"deadline", "due", "submit", "assignment"}),
    frozenset({"exam", "quiz", "test", "midterm", "final"}),
    frozenset({"announce", "announcement", "notice", "lecture"}),
    frozenset({"task", "homework", "assignment"}),
)

_TOKEN_SYNONYMS: dict[str, frozenset[str]] = {}
for _group in _INTENT_GROUPS:
    for _token in _group:
        _TOKEN_SYNONYMS[_token] = _TOKEN_SYNONYMS.get(_token, frozenset()) | _group

#: Khmer spellings of the intents above, grouped by their ASCII anchor. A Khmer
#: token expands to the anchor's ASCII group *and* to its Khmer peers, which
#: keeps queries cross-lingual. The ASCII tokens themselves are deliberately
#: left untouched so English scoring stays bit-for-bit identical.
_KH_INTENTS: dict[str, tuple[str, ...]] = {
    "deadline": ("កាលបរិច្ឆេទ", "ថ្ងៃបញ្ចប់"),
    "submit": ("ដាក់ស្នើ",),
    "exam": ("ប្រឡង",),
    "quiz": ("ប្រឡងខ្លី",),
    "homework": ("កិច្ចការផ្ទះ",),
    "announcement": ("សេចក្តីប្រកាស",),
}

for _anchor, _khmer_terms in _KH_INTENTS.items():
    _anchor_group = _TOKEN_SYNONYMS.get(_anchor, frozenset({_anchor}))
    _khmer_group = _anchor_group | frozenset(_khmer_terms)
    for _khmer_term in _khmer_terms:
        _TOKEN_SYNONYMS[_khmer_term] = (
            _TOKEN_SYNONYMS.get(_khmer_term, frozenset()) | _khmer_group
        )

#: Khmer function words that carry no topic signal. They are filtered from
#: digest *topics* only: phrase matching and scoring keep every token so a
#: search for "ក្នុង" still behaves like any other lookup.
_STOPWORDS_KH: frozenset[str] = frozenset(
    {
        "នៃ",
        "មួយ",
        "នេះ",
        "នោះ",
        "បាន",
        "គឺ",
        "និង",
        "ឬ",
        "លើ",
        "ក្នុង",
        "ក៏",
        "ដែល",
        "ហើយ",
        "ពី",
        "ទៅ",
    }
)

#: Legacy ASCII word pattern, kept because downstream callers import it.
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")

# Khmer code points that belong to a run: consonants and independent vowels
# (U+1780-U+17B3), dependent vowels and signs (U+17B4-U+17D3, including the
# coeng subscript marker), the avakra and atthacan signs, and Khmer digits.
# Sentence and section signs (U+17D4-U+17DB) and U+200B therefore split runs.
_KH_RANGE = "\u1780-\u17D3\u17DC-\u17DD\u17E0-\u17E9\u17F0-\u17F9"
_SCAN_RE = re.compile(
    rf"(?P<khmer>[{_KH_RANGE}]+)|(?P<word>[^\W_\u1780-\u17FF]+)", re.UNICODE
)

_KH_CONSONANT_START = 0x1780
_KH_CONSONANT_END = 0x17B3
_KH_COENG = 0x17D2
_KH_DIGIT_RANGES = ((0x17E0, 0x17E9), (0x17F0, 0x17F9))

#: Runs that must survive as whole tokens: synonym keys and stopwords are looked
#: up verbatim, and their syllable chunks alone would be too coarse to match.
_KH_VOCAB: frozenset[str] = _STOPWORDS_KH | frozenset(
    term for term in _TOKEN_SYNONYMS if any(_KH_CONSONANT_START <= ord(c) <= 0x17FF for c in term)
)


def _is_khmer_digit(code: int) -> bool:
    """Return whether ``code`` is a Khmer digit or numeral."""

    return any(low <= code <= high for low, high in _KH_DIGIT_RANGES)


def _split_khmer_run(run: str) -> list[str]:
    """Split one unspaced Khmer run into syllable-ish chunks.

    A chunk starts on a consonant and absorbs its subscripts (letters written
    after ``U+17D2``) and its vowel/diacritic marks. The next base consonant
    starts a new chunk once the current one carries a mark, which keeps typical
    one- and two-syllable words together. Khmer digits are emitted as their own
    tokens.

    Args:
        run: A maximal run of Khmer characters with no separator.

    Returns:
        One or more chunks whose concatenation is ``run``.
    """

    chunks: list[str] = []
    current: list[str] = []
    has_mark = False
    after_coeng = False

    def flush() -> None:
        nonlocal current, has_mark
        if current:
            chunks.append("".join(current))
        current, has_mark = [], False

    for char in run:
        code = ord(char)
        if _is_khmer_digit(code):
            flush()
            chunks.append(char)
            after_coeng = False
            continue
        if _KH_CONSONANT_START <= code <= _KH_CONSONANT_END:
            # The consonant a coeng is attached to belongs to the same cluster,
            # so it must never start a new chunk.
            if has_mark and not after_coeng:
                flush()
            current.append(char)
        else:
            current.append(char)
            # Any other character in a run is a dependent vowel, a diacritic or
            # the coeng itself, so the cluster now counts as marked.
            has_mark = True
        after_coeng = code == _KH_COENG
    flush()
    return chunks


#: Chunks produced by splitting a Khmer stopword. Real Khmer text has no word
#: spaces, so a stopword is usually embedded in a longer run and only its chunk
#: survives; dropping the fragments keeps digest topics clean without touching
#: search scoring.
_STOPWORD_FRAGMENTS_KH: frozenset[str] = (
    frozenset(
        chunk for word in _STOPWORDS_KH for chunk in _split_khmer_run(word)
    )
    - _STOPWORDS_KH
)


def is_khmer_stopword(token: str) -> bool:
    """Return whether ``token`` carries no Khmer topic signal.

    True for a stopword, for the syllable fragment a stopword leaves behind
    when it is embedded in a longer unspaced run, and for a shingle built only
    from those fragments. Search scoring never calls this: it exists so digest
    *topics* can drop function words without changing what a query matches.

    Args:
        token: One token produced by :func:`tokenize`.

    Returns:
        ``True`` when the token is (built only from) Khmer function words.
    """

    if not token:
        return False
    if token in _STOPWORDS_KH or token in _STOPWORD_FRAGMENTS_KH:
        return True
    if not any(_KH_CONSONANT_START <= ord(char) <= 0x17FF for char in token):
        return False
    chunks = _split_khmer_run(token)
    if len(chunks) < 2:
        return False
    noisy = _STOPWORDS_KH | _STOPWORD_FRAGMENTS_KH
    return all(chunk in noisy for chunk in chunks)


def _khmer_tokens(run: str) -> list[str]:
    """Return the tokens emitted for one Khmer run.

    Long runs additionally produce overlapping two-chunk shingles so a search
    for a two-syllable word still matches when the chunker splits it in an
    unexpected place. Known vocabulary (synonyms, stopwords) is also emitted
    whole so lookups and digest filtering can see the original spelling.
    """

    chunks = _split_khmer_run(run)
    tokens = list(chunks)
    if len(run) > 4 and len(chunks) > 1:
        tokens.extend(chunks[index] + chunks[index + 1] for index in range(len(chunks) - 1))
    if run in _KH_VOCAB and run not in tokens:
        tokens.append(run)
    return tokens


def tokenize(text: str) -> list[str]:
    """Return lowercase search tokens from ``text``.

    Space-delimited scripts keep the historical behaviour: lowercased runs of
    letters and digits with punctuation discarded. Khmer, which has no word
    spaces, is split into syllable-ish chunks plus overlapping shingles so a
    whole sentence never collapses into a single unmatchable token.

    Args:
        text: Arbitrary message or query text.

    Returns:
        A list of chunks in text order, each long run followed by its
        overlapping shingles; punctuation and separators are dropped.
    """

    if not text:
        return []
    tokens: list[str] = []
    for match in _SCAN_RE.finditer(text.lower()):
        khmer = match.group("khmer")
        if khmer is not None:
            tokens.extend(_khmer_tokens(khmer))
        else:
            tokens.append(match.group("word"))
    return tokens


def visible_chat_ids(db: Database, user_id: int) -> list[int]:
    """Return the chat ids whose stored content ``user_id`` may read.

    A user can always read their own private archive (``chat_id == user_id``)
    plus the groups in which they have themselves posted a stored message.
    There is no membership table yet, so one of their own messages is the only
    membership signal available. The returned list always contains ``user_id``
    and is never empty, which keeps tenant-scoped queries fail-safe.

    Args:
        db: Storage handle exposing ``query(sql, params)``.
        user_id: Telegram user identifier of the reader.

    Returns:
        A de-duplicated list of chat ids, private archive first.
    """

    uid = int(user_id)
    chats: list[int] = [uid]
    try:
        rows = db.query(
            "SELECT DISTINCT chat_id FROM messages WHERE user_id = ? AND chat_id < 0",
            (uid,),
        )
    except Exception:  # noqa: BLE001 - an unreadable archive grants no extra scope
        return chats
    for row in rows:
        try:
            chat_id = int(row["chat_id"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if chat_id < 0 and chat_id not in chats:
            chats.append(chat_id)
    return chats


# ---------------------------------------------------------------------------
# TTL cache
# ---------------------------------------------------------------------------


class TTLCache:
    """A minimal lazily-expiring in-memory cache keyed by string.

    Entries expire ``ttl_seconds`` after they were written. Expiry is checked
    lazily on access, so no background timer or thread is required. The clock
    is injectable to keep tests deterministic.

    Args:
        ttl_seconds: Lifetime of an entry in seconds. Non-positive values
            make entries expire immediately.
        clock: Monotonic time source returning seconds as a float. Defaults to
            :func:`time.monotonic`.
    """

    def __init__(
        self,
        ttl_seconds: int = 300,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> object | None:
        """Return the cached value for ``key`` or ``None`` when absent/expired."""

        item = self._store.get(key)
        if item is None:
            return None
        expires_at, value = item
        if self._clock() >= expires_at:
            del self._store[key]
            return None
        return value

    def set(self, key: str, value: object) -> None:
        """Store ``value`` under ``key`` with the configured TTL."""

        self._store[key] = (self._clock() + self.ttl_seconds, value)

    def invalidate(self, prefix: str = "") -> int:
        """Remove entries whose key starts with ``prefix``.

        Args:
            prefix: Key prefix to remove. An empty prefix removes every
                (non-expired) entry.

        Returns:
            The number of entries removed.
        """

        self._purge_expired()
        if not prefix:
            removed = len(self._store)
            self._store.clear()
            return removed
        keys = [key for key in self._store if key.startswith(prefix)]
        for key in keys:
            del self._store[key]
        return len(keys)

    def clear(self) -> None:
        """Remove every entry, expired or not."""

        self._store.clear()

    def __len__(self) -> int:
        """Return the number of live (non-expired) entries."""

        self._purge_expired()
        return len(self._store)

    def _purge_expired(self) -> None:
        """Drop entries whose TTL has elapsed."""

        now = self._clock()
        expired = [
            key for key, (expires_at, _) in self._store.items() if now >= expires_at
        ]
        for key in expired:
            del self._store[key]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def _parse_timestamp(value: str) -> float | None:
    """Parse an ISO-8601 timestamp into epoch seconds, or ``None`` if invalid.

    Naive timestamps are interpreted as UTC so ordering stays deterministic
    across machines.
    """

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _query_concepts(tokens: Iterable[str]) -> list[frozenset[str]]:
    """Map query tokens to their expanded intent-concept sets.

    Each distinct raw query token contributes exactly one concept (itself plus
    any known synonyms), preserving the "per query-token" scoring weight.
    """

    concepts: list[frozenset[str]] = []
    for token in dict.fromkeys(tokens):
        concepts.append(_TOKEN_SYNONYMS.get(token, frozenset({token})))
    return concepts


def _normalize_text(text: str) -> str:
    """Collapse whitespace and lowercase ``text`` for phrase matching."""

    return _WHITESPACE_RE.sub(" ", text.lower()).strip()


class MessageSearch:
    """Keyword + intent search over stored messages, backed by a TTL cache.

    Args:
        db: Storage handle exposing ``list_messages(chat_id)`` (a
            :class:`~src.config.Database` in production).
        cache: Optional shared cache. A new :class:`TTLCache` is created when
            omitted.
        ttl_seconds: TTL used for the internally created cache.
    """

    SCORE_PER_CONCEPT = 2.0
    SYNONYM_WEIGHT = 0.75
    MAX_PHRASE_BONUS = 2.0
    MAX_OVERLAP_BONUS = 0.5
    MAX_RECENCY_BONUS = 1.0

    #: Optional FTS5 index over the same tokens the Python scorer uses.
    FTS_TABLE = "messages_fts"

    def __init__(
        self,
        db: Database,
        cache: TTLCache | None = None,
        ttl_seconds: int = 300,
    ) -> None:
        self.db = db
        self.cache = cache if cache is not None else TTLCache(ttl_seconds)
        self.ttl_seconds = ttl_seconds
        self._fts_ready = False

    # -- public API --------------------------------------------------------

    def search(
        self,
        query: str,
        chat_id: int | None = None,
        limit: int = 10,
        chat_ids: Iterable[int] | None = None,
    ) -> list[SearchHit]:
        """Search stored messages and return the best matches first.

        The query is tokenized and expanded with intent synonyms; each message
        is scored by matched concepts, phrase containment, overlap ratio and a
        small recency bonus. Empty queries and limit values <= 0 return ``[]``
        without touching the cache.

        When :meth:`enable_fts` created an in-sync FTS5 table, the MATCH query
        is used to shortlist candidates; the ranking itself is always the
        Python scorer, so both paths return the same hits in the same order.

        Args:
            query: Free-text user query.
            chat_id: Optional chat filter; ``None`` searches every chat.
            limit: Maximum number of hits to return.
            chat_ids: Optional multi-chat filter. When given it wins over
                ``chat_id`` and only messages from those chats are ranked.
                ``None`` keeps the historical behaviour.

        Returns:
            Up to ``limit`` :class:`SearchHit` objects sorted by descending
            score, then descending message date.
        """

        tokens = tokenize(query or "")
        if not tokens or limit <= 0:
            return []

        normalized_query = " ".join(tokens)
        scope_chats = self._coerce_chat_ids(chat_ids) if chat_ids is not None else None
        key = self._cache_key(chat_id, normalized_query, limit, scope_chats)
        cached = self.cache.get(key)
        if cached is not None:
            return cached  # type: ignore[return-value]

        # The FTS5 shortlist and its scope-wide recency bounds must both be
        # available; otherwise fall back to a full scan, which is always right.
        candidates = self._fts_candidates(tokens, chat_id, scope_chats)
        bounds = self._recency_bounds(chat_id, scope_chats) if candidates else None
        if candidates and bounds is not None:
            hits = self._rank(candidates, tokens, normalized_query, limit, bounds)
        else:
            if scope_chats is None:
                messages: list[Message] = list(self.db.list_messages(chat_id))
            else:
                messages = list(self.db.list_messages_for_chats(scope_chats))
            hits = self._rank(messages, tokens, normalized_query, limit)
        self.cache.set(key, hits)
        return hits

    def enable_fts(self) -> bool:
        """Create the optional FTS5 index and index the stored messages.

        Returns:
            ``True`` when the index is usable. A SQLite build compiled without
            FTS5 (or any other failure) returns ``False`` and searches keep
            using the Python scorer, so this is always safe to call.
        """

        try:
            self.db.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {self.FTS_TABLE} USING fts5("
                "chat_id UNINDEXED, message_id UNINDEXED, body, "
                "tokenize='unicode61 remove_diacritics 0')"
            )
        except Exception:  # noqa: BLE001 - no FTS5 means no accelerator
            self._fts_ready = False
            return False
        self._fts_ready = True
        self.rebuild_fts()
        return self._fts_ready

    def rebuild_fts(self) -> int:
        """Re-index every stored message into the FTS5 table.

        The body is pre-tokenized with :func:`tokenize`, so Khmer matches the
        Python scorer exactly instead of relying on FTS5's word splitting.
        Invalidated search entries are dropped so the next query sees the new
        index.

        Returns:
            The number of indexed rows, or ``0`` when FTS5 is unavailable.
        """

        if not self._fts_table_exists():
            return 0
        try:
            rows = self.db.query(
                "SELECT rowid AS row_id, chat_id, message_id, text FROM messages"
            )
        except Exception:  # noqa: BLE001 - a duck-typed db has no SQL surface
            self._fts_ready = False
            return 0

        records: list[tuple[int, int, int, str]] = []
        for row in rows:
            try:
                records.append(
                    (
                        int(row["row_id"]),
                        int(row["chat_id"]),
                        int(row["message_id"]),
                        " ".join(tokenize(str(row.get("text") or ""))),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue

        insert_sql = (
            f"INSERT INTO {self.FTS_TABLE}(rowid, chat_id, message_id, body) "
            "VALUES (?, ?, ?, ?)"
        )
        connection = getattr(self.db, "connection", None)
        try:
            if connection is not None:
                connection.execute(f"DELETE FROM {self.FTS_TABLE}")
                connection.executemany(insert_sql, records)
                connection.commit()
            else:
                self.db.execute(f"DELETE FROM {self.FTS_TABLE}")
                for record in records:
                    self.db.execute(insert_sql, record)
        except Exception:  # noqa: BLE001 - keep the Python scorer working
            self._fts_ready = False
            return 0
        self.invalidate_cache()
        return len(records)

    def invalidate_cache(self, chat_id: int | None = None) -> int:
        """Invalidate cached search results.

        Args:
            chat_id: When given, only results for that chat are removed.
                When ``None`` every cached search entry is removed.

        Returns:
            The number of cache entries removed.
        """

        if chat_id is None:
            return self.cache.invalidate("search:") + self.cache.invalidate("chat:")
        # Multi-chat keys embed several ids, so a prefix cannot target one chat.
        # Dropping every multi entry is coarse but never leaves a stale scope.
        return (
            self.cache.invalidate(f"search:{chat_id}:")
            + self.cache.invalidate(f"chat:{chat_id}")
            + self.cache.invalidate("search:all:multi:")
        )

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _coerce_chat_ids(chat_ids: Iterable[int]) -> list[int]:
        """Normalize ``chat_ids`` to a sorted, de-duplicated ``list[int]``."""

        seen: list[int] = []
        for value in chat_ids:
            try:
                chat_id = int(value)
            except (TypeError, ValueError):
                continue
            if chat_id not in seen:
                seen.append(chat_id)
        seen.sort()
        return seen

    @staticmethod
    def _cache_key(
        chat_id: int | None,
        normalized_query: str,
        limit: int,
        chat_ids: list[int] | None = None,
    ) -> str:
        """Build the cache key for one logical query.

        Multi-chat scopes live under the ``search:all:`` prefix so the
        ingestion-side invalidation (which drops ``search:all:`` on every
        stored message) can never leave a stale, cross-chat result behind.
        """

        if chat_ids is not None:
            joined = ",".join(str(value) for value in chat_ids)
            return f"search:all:multi:{joined}:{normalized_query}:{limit}"
        scope = "all" if chat_id is None else str(chat_id)
        return f"search:{scope}:{normalized_query}:{limit}"

    # -- FTS5 accelerator --------------------------------------------------

    def _fts_table_exists(self) -> bool:
        """Return whether the optional FTS5 table is present in this database."""

        try:
            rows = self.db.query(
                "SELECT name FROM sqlite_master WHERE name = ? LIMIT 1",
                (self.FTS_TABLE,),
            )
        except Exception:  # noqa: BLE001 - a duck-typed db has no SQLite schema
            return False
        return bool(rows)

    def _fts_in_sync(self) -> bool:
        """Return whether the FTS5 table covers exactly the stored messages."""

        try:
            rows = self.db.query(
                "SELECT (SELECT COUNT(*) FROM messages) AS total, "
                f"(SELECT COUNT(*) FROM {self.FTS_TABLE}) AS indexed"
            )
        except Exception:  # noqa: BLE001 - treat any failure as out of sync
            return False
        if not rows:
            return False
        try:
            return int(rows[0]["total"]) == int(rows[0]["indexed"])
        except (KeyError, TypeError, ValueError):
            return False

    @staticmethod
    def _fts_match_query(tokens: list[str]) -> str:
        """Return an FTS5 MATCH expression covering every expanded query term.

        Synonyms are included so a message that only carries a synonym (for
        example ``due`` for a ``deadline`` query) is still shortlisted and the
        FTS path cannot miss a hit the Python scorer would find.
        """

        terms = sorted(frozenset().union(*_query_concepts(tokens)))
        return " OR ".join(f'"{term}"' for term in terms if term)

    def _fts_candidates(
        self,
        tokens: list[str],
        chat_id: int | None,
        chat_ids: list[int] | None,
    ) -> list[Message]:
        """Return messages containing at least one expanded query token.

        The FTS5 index is only a candidate shortlist: ranking still happens in
        Python, so the returned hits are identical to a full scan. Any problem
        (missing table, stale index, SQLite without FTS5) returns ``[]`` and
        the caller falls back to the Python scorer.
        """

        if not self._fts_table_exists() or not self._fts_in_sync():
            return []
        match_query = self._fts_match_query(tokens)
        if not match_query:
            return []

        scope = chat_ids if chat_ids is not None else (
            [chat_id] if chat_id is not None else []
        )
        clauses = [f"{self.FTS_TABLE} MATCH ?"]
        params: list[Any] = [match_query]
        if scope:
            placeholders = ", ".join("?" for _ in scope)
            clauses.append(f"chat_id IN ({placeholders})")
            params.extend(int(value) for value in scope)
        try:
            rows = self.db.query(
                f"SELECT rowid AS row_id FROM {self.FTS_TABLE} WHERE "
                + " AND ".join(clauses),
                tuple(params),
            )
            row_ids = [int(row["row_id"]) for row in rows]
        except Exception:  # noqa: BLE001 - the Python scorer is the fallback
            return []
        if not row_ids:
            return []

        placeholders = ", ".join("?" for _ in row_ids)
        try:
            message_rows = self.db.query(
                f"SELECT * FROM messages WHERE rowid IN ({placeholders})",
                tuple(row_ids),
            )
        except Exception:  # noqa: BLE001 - the Python scorer is the fallback
            return []
        messages: list[Message] = []
        for row in message_rows:
            try:
                messages.append(Message.from_row(row))
            except (KeyError, TypeError, ValueError):
                continue
        return messages

    def _recency_bounds(
        self, chat_id: int | None, chat_ids: list[int] | None
    ) -> tuple[float, float] | None:
        """Return ``(oldest, newest)`` epoch seconds for the queried scope.

        The Python scorer derives its recency bonus from every message it
        loads. Reading just the ``date`` column keeps an FTS-backed query
        bit-identical without loading or tokenizing the corpus.
        """

        scope = chat_ids if chat_ids is not None else (
            [chat_id] if chat_id is not None else []
        )
        sql = "SELECT date FROM messages"
        params: tuple[Any, ...] = ()
        if scope:
            placeholders = ", ".join("?" for _ in scope)
            sql += f" WHERE chat_id IN ({placeholders})"
            params = tuple(int(value) for value in scope)
        try:
            rows = self.db.query(sql, params)
        except Exception:  # noqa: BLE001 - caller falls back to a full scan
            return None
        timestamps = [
            parsed
            for parsed in (_parse_timestamp(str(row.get("date") or "")) for row in rows)
            if parsed is not None
        ]
        if not timestamps:
            return None
        return min(timestamps), max(timestamps)

    def _rank(
        self,
        messages: list[Message],
        tokens: list[str],
        normalized_query: str,
        limit: int,
        bounds: tuple[float, float] | None = None,
    ) -> list[SearchHit]:
        """Score ``messages`` against the tokenized query and return top hits.

        Args:
            messages: Candidate messages (the whole scope, or an FTS shortlist).
            tokens: Tokenized and synonym-expanded query.
            normalized_query: Space-joined query used for the phrase bonus.
            limit: Maximum number of hits to return.
            bounds: Pre-computed ``(oldest, newest)`` epoch seconds for the
                queried scope. When omitted they are derived from ``messages``,
                which is only equivalent for a full scan.
        """

        concepts = _query_concepts(tokens)
        expanded_terms: frozenset[str] = frozenset().union(*concepts)
        raw_tokens = frozenset(tokens)
        phrase_bonus_enabled = len(tokens) > 1

        timestamps: list[float] = []
        if bounds is None:
            for message in messages:
                parsed = _parse_timestamp(message.date)
                if parsed is not None:
                    timestamps.append(parsed)
        if bounds is not None:
            oldest, newest = bounds
        else:
            oldest = min(timestamps) if timestamps else 0.0
            newest = max(timestamps) if timestamps else 0.0
        span = newest - oldest

        scored: list[tuple[float, float, int, SearchHit]] = []
        for message in messages:
            message_tokens = set(tokenize(message.text))
            if not message_tokens:
                continue

            concept_score = 0.0
            for concept in concepts:
                if not (concept & message_tokens):
                    continue
                # A direct hit on the query word outranks a synonym-only hit.
                if concept & raw_tokens & message_tokens:
                    concept_score += self.SCORE_PER_CONCEPT
                else:
                    concept_score += self.SCORE_PER_CONCEPT * self.SYNONYM_WEIGHT
            phrase_score = (
                self.MAX_PHRASE_BONUS
                if phrase_bonus_enabled
                and normalized_query in _normalize_text(message.text)
                else 0.0
            )
            overlap = (
                len(expanded_terms & message_tokens) / len(expanded_terms)
                if expanded_terms
                else 0.0
            )
            base_score = concept_score + phrase_score + self.MAX_OVERLAP_BONUS * overlap
            if base_score <= 0.0:
                continue

            parsed = _parse_timestamp(message.date)
            recency = 0.0
            if parsed is not None and span > 0.0:
                recency = self.MAX_RECENCY_BONUS * (parsed - oldest) / span
            score = base_score + recency
            sort_date = parsed if parsed is not None else float("-inf")
            scored.append((score, sort_date, message.message_id, SearchHit(message, score)))

        scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
        return [hit for _, _, _, hit in scored[:limit]]
