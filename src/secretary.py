"""Secretary mode: a deterministic private-chat router.

One private sentence can mean several things. ``meeting with Dara tomorrow
3pm`` is a task, ``remind me to reply to @dara about the lab report`` is a
follow-up, ``every monday 8am send me this week's deadlines`` is an
automation, and ``what is photosynthesis`` is ordinary assistant chat.
:func:`detect_intent` classifies the sentence without any model call, so the
route is the same on every run and every test.

Classification order is fixed and documented in :func:`detect_intent`: bare
actions, list requests, follow-up triggers, automations, dated tasks, chat.
Everything is injected -- ``now``, the timezone and the database -- so the
module is offline-testable, and no function here raises.

Per-user preferences live in ``secretary_prefs``, created lazily like the
other module-owned tables (``follow_ups``, ``study_documents``), so an
existing database keeps working without a migration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from src.automations import parse_rule
from src.deadline_parser import parse_deadline, strip_deadline_phrase
from src.follow_ups import TRIGGER_RE, FollowUpManager

try:  # The Khmer ranges live with the search tokenizer.
    from src.message_search import _KH_RANGE
except Exception:  # pragma: no cover - keeps the module importable alone
    _KH_RANGE = "\u1780-\u17d3\u17dc-\u17dd\u17e0-\u17e9\u17f0-\u17f9"

__all__ = [
    "Intent",
    "LANGUAGES",
    "detect_intent",
    "effective_language",
    "is_enabled",
    "language_for",
    "set_enabled",
    "set_language",
]

LANGUAGES = ("auto", "en", "km")

_KH_RE = re.compile(f"[{_KH_RANGE}]")

#: ``remind me to`` (and its Khmer form) never belongs to a task title.
_REMIND_PREFIX_RE = re.compile(r"^(?:remind\s+me\s+to|រំលឹកខ្ញុំ)\s+", re.IGNORECASE)

#: A bare verb with nothing else is a command, not a task.
_BARE_ACTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "reply",
        re.compile(r"^(?:already\s+)?(?:replied|reply|បានឆ្លើយ)$", re.IGNORECASE),
    ),
    (
        "done",
        re.compile(r"^(?:already\s+)?(?:done|finished|រួចរាល់)$", re.IGNORECASE),
    ),
    (
        "dismiss",
        re.compile(r"^(?:dismiss|ignore|បោះបង់)$", re.IGNORECASE),
    ),
)

#: Optional politeness in front of a bare verb (``mark as done``).
_BARE_PREFIX_RE = re.compile(
    r"^(?:please\s+|kindly\s+)?(?:mark\s+(?:it\s+|this\s+)?as\s+)?"
    r"(?:i\s+am\s+|i'm\s+|it's\s+|it\s+is\s+|i\s+have\s+)?",
    re.IGNORECASE,
)

#: Anchored so ``every monday ... this week's deadlines`` is not a list.
_LIST_RE = re.compile(
    r"^(?:what'?s\s+on|what\s+is\s+on|my\s+tasks|today'?s\s+tasks|"
    r"this\s+week|upcoming|តើខ្ញុំមានអ្វី)",
    re.IGNORECASE,
)

_SNOOZE_RE = re.compile(
    r"^snooze(?![\w-])(?:\s+(?:it|this|that))?(?:\s+for)?\s*(.*)$", re.IGNORECASE
)

_KH_SNOOZE_RE = re.compile(r"^ពន្យារ\s*(.*)$")

_DURATION_RE = re.compile(
    r"^(\d+)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|d|day|days)$",
    re.IGNORECASE,
)

_FOLLOW_UP_KH_RE = re.compile(r"រំលឹក.*ឆ្លើយ|ឆ្លើយតប")

_AUTOMATION_RE = re.compile(
    r"\b(?:every|each|daily|weekly)\b|រៀងរាល់", re.IGNORECASE
)

_USERNAME_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{2,31})")

_NAMED_CONTACT_RE = re.compile(
    r"\b(?:with|to|call|meet)\s+([A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)?)"
)

#: Khmer date words, longest first so ``ថ្ងៃសុក្រ`` wins over bare ``សុក្រ``.
_KH_DATES: tuple[tuple[str, str], ...] = (
    ("ថ្ងៃព្រហស្បតិ៍", "thursday"),
    ("ថ្ងៃអាទិត្យ", "sunday"),
    ("ថ្ងៃអង្គារ", "tuesday"),
    ("ថ្ងៃសៅរ៍", "saturday"),
    ("ថ្ងៃសុក្រ", "friday"),
    ("ថ្ងៃចន្ទ", "monday"),
    ("ថ្ងៃពុធ", "wednesday"),
    ("ថ្ងៃស្អែក", "tomorrow"),
    ("ថ្ងៃនេះ", "today"),
    ("ស្អែក", "tomorrow"),
    ("ព្រហស្បតិ៍", "thursday"),
    ("អាទិត្យ", "sunday"),
    ("អង្គារ", "tuesday"),
    ("សៅរ៍", "saturday"),
    ("សុក្រ", "friday"),
    ("ចន្ទ", "monday"),
    ("ពុធ", "wednesday"),
)

_PREFS_SQL = """
    CREATE TABLE IF NOT EXISTS secretary_prefs (
        user_id INTEGER PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 1,
        language TEXT NOT NULL DEFAULT 'auto',
        updated_at TEXT NOT NULL
    )
"""


@dataclass
class Intent:
    """One classified private message.

    Attributes:
        kind: ``task``, ``reminder``, ``follow_up``, ``automation``, ``list``,
            ``reply``, ``done``, ``dismiss``, ``snooze`` or ``chat``.
        title: Cleaned task title for ``task``/``reminder``.
        due_at: Parsed deadline (or, for ``snooze``, the new deadline).
        due_label: Human-readable deadline used by the follow-up parser.
        contact: ``{"tg_username": ...}`` or ``{"display_name": ...}``.
        rule: Parsed automation rule for ``automation``.
        target_id: Follow-up or task id for ``snooze``.
        raw: The original text.
        lang: ``en`` or ``km``, detected from the text.
    """

    kind: str
    title: str = ""
    due_at: datetime | None = None
    due_label: str = ""
    contact: dict[str, Any] | None = None
    rule: dict[str, Any] | None = None
    target_id: int | None = None
    raw: str = ""
    lang: str = "en"


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------


def _ensure_table(db: Any) -> bool:
    """Create ``secretary_prefs`` when ``db`` can execute SQL."""

    execute = getattr(db, "execute", None)
    if execute is None:
        return False
    try:
        execute(_PREFS_SQL)
    except Exception:  # noqa: BLE001 - an unwritable store degrades to defaults
        return False
    return True


def _pref(db: Any, user_id: int | None) -> dict[str, Any] | None:
    """Return one user's preference row, or ``None`` (never raises)."""

    if db is None or not isinstance(user_id, int) or isinstance(user_id, bool):
        return None
    try:
        _ensure_table(db)
        rows = db.query(
            "SELECT * FROM secretary_prefs WHERE user_id = ?", (int(user_id),)
        )
    except Exception:  # noqa: BLE001 - preferences are best effort
        return None
    return rows[0] if rows else None


def is_enabled(db: Any, user_id: int | None, settings: Any) -> bool:
    """Return whether secretary mode is on for ``user_id``.

    ``SECRETARY_MODE=off`` is a deployment-wide switch that wins over every
    per-user row; a user row only ever turns the feature off for that user.
    """

    if settings is not None and not bool(
        getattr(settings, "secretary_mode", True)
    ):
        return False
    row = _pref(db, user_id)
    if row is None:
        return True
    try:
        return bool(int(row.get("enabled", 1) or 0))
    except (TypeError, ValueError):
        return True


def set_enabled(db: Any, user_id: int | None, enabled: bool) -> bool:
    """Store one user's on/off choice, keeping their language preference."""

    if db is None or not isinstance(user_id, int) or isinstance(user_id, bool):
        return False
    if not _ensure_table(db):
        return False
    try:
        db.execute(
            """
            INSERT INTO secretary_prefs (user_id, enabled, language, updated_at)
            VALUES (?, ?, 'auto', ?)
            ON CONFLICT(user_id) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (int(user_id), 1 if enabled else 0, _utc_now()),
        )
    except Exception:  # noqa: BLE001 - a failed write must not break the bot
        return False
    return True


def set_language(db: Any, user_id: int | None, language: str) -> bool:
    """Store one user's language choice, leaving their on/off state alone."""

    if db is None or not isinstance(user_id, int) or isinstance(user_id, bool):
        return False
    choice = str(language or "").strip().lower()
    if choice not in LANGUAGES:
        return False
    if not _ensure_table(db):
        return False
    try:
        db.execute(
            """
            INSERT INTO secretary_prefs (user_id, enabled, language, updated_at)
            VALUES (?, 1, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                language = excluded.language,
                updated_at = excluded.updated_at
            """,
            (int(user_id), choice, _utc_now()),
        )
    except Exception:  # noqa: BLE001 - a failed write must not break the bot
        return False
    return True


def language_for(
    db: Any, user_id: int | None, text: str, settings: Any
) -> str:
    """Resolve ``en`` or ``km`` from the user row, the setting, then the text."""

    row = _pref(db, user_id)
    if row is not None:
        stored = str(row.get("language") or "").strip().lower()
        if stored in LANGUAGES:
            return stored
    configured = str(getattr(settings, "secretary_language", "auto") or "auto")
    configured = configured.strip().lower()
    if configured in {"en", "km"}:
        return configured
    return "km" if _KH_RE.search(text or "") else "en"


def effective_language(
    db: Any, user_id: int | None, text: str, settings: Any
) -> str:
    """Like :func:`language_for` but never returns ``auto``."""

    resolved = language_for(db, user_id, text, settings)
    return resolved if resolved in {"en", "km"} else "en"


def _t(lang: str, en: str, km: str) -> str:
    """Pick the Khmer or English wording for ``lang``."""

    return km if lang == "km" else en


# ---------------------------------------------------------------------------
# Detection helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    """Return the current instant as a UTC ISO-8601 string."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _bare_action(text: str) -> str | None:
    """Return the action kind when the whole message is just a verb."""

    cleaned = _BARE_PREFIX_RE.sub("", text.strip()).strip(" .,!?:;")
    for kind, pattern in _BARE_ACTIONS:
        if pattern.match(cleaned):
            return kind
    return None


def _parse_snooze(text: str, now: datetime) -> tuple[datetime, int] | None:
    """Parse ``snooze 2h`` / ``snooze tomorrow`` into (deadline, hours)."""

    match = _SNOOZE_RE.match(text.strip())
    tail = ""
    if match is not None:
        tail = (match.group(1) or "").strip()
    else:
        khmer = _KH_SNOOZE_RE.match(text.strip())
        if khmer is None:
            return None
        tail = (khmer.group(1) or "").strip()

    lowered = tail.lower()
    if lowered in {"", "tomorrow", "1d", "1 day", "tomorrow morning"}:
        hours = 24
        return now + timedelta(hours=hours), hours
    duration = _DURATION_RE.match(lowered)
    if duration is not None:
        amount = max(int(duration.group(1)), 1)
        unit = duration.group(2).lower()
        if unit.startswith("m"):
            hours = max(1, (amount + 59) // 60)
            return now + timedelta(minutes=amount), hours
        if unit.startswith("d"):
            return now + timedelta(days=amount), amount * 24
        return now + timedelta(hours=amount), amount
    # ``snooze until friday``: let the shared parser find the instant.
    parsed = _deadline(text, now, "UTC")
    if parsed is not None:
        hours = max(1, int((parsed - now).total_seconds() // 3600))
        return parsed, hours
    return now + timedelta(hours=24), 24


def _normalize_khmer_dates(text: str) -> str:
    """Replace Khmer weekday/relative words with the parser's English tokens."""

    normalized = text
    for source, target in _KH_DATES:
        normalized = normalized.replace(source, f" {target} ")
    return " ".join(normalized.split())


def _deadline(text: str, now: datetime, tz: str) -> datetime | None:
    """Parse a deadline instant, returning ``None`` when there is none."""

    try:
        parsed = parse_deadline(text, now, tz)
    except Exception:  # noqa: BLE001 - the parser is best effort
        return None
    return parsed.due_at if parsed is not None else None


def _contact(text: str) -> dict[str, Any] | None:
    """Extract an @handle or a Capitalised name from a title."""

    username = _USERNAME_RE.search(text or "")
    if username is not None:
        return {"tg_username": username.group(1)}
    named = _NAMED_CONTACT_RE.search(text or "")
    if named is not None:
        return {"display_name": named.group(1).strip()}
    return None


def _snooze_target(db: Any, user_id: int | None) -> int | None:
    """Return the newest active follow-up id, else the newest confirmed task."""

    if db is None:
        return None
    try:
        rows = FollowUpManager(db, None).list_active(int(user_id or 0))
    except Exception:  # noqa: BLE001 - a missing table means no follow-ups
        rows = []
    if rows:
        return max(int(row.get("id") or 0) for row in rows)
    try:
        tasks = db.list_tasks(user_id=user_id, status="confirmed")
    except Exception:  # noqa: BLE001 - a missing table means no tasks
        return None
    if tasks:
        return max(int(row.get("id") or 0) for row in tasks)
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def detect_intent(
    text: Any,
    *,
    now: datetime | None = None,
    tz: str = "UTC",
    user_id: int | None = None,
    db: Any = None,
) -> Intent:
    """Classify one private message into an :class:`Intent`.

    The order is deterministic: bare actions (no date), list requests,
    follow-up triggers, automation rules, dated tasks, then chat. The function
    never raises; an unreadable sentence is ``chat``.

    Args:
        text: The user's message.
        now: Injected clock, mainly for tests.
        tz: IANA timezone used to resolve deadlines.
        user_id: Owner of the private chat.
        db: Shared database, used for snooze targets and follow-up checks.

    Returns:
        The classified :class:`Intent`.
    """

    raw = " ".join(str(text or "").split())
    lang = "km" if _KH_RE.search(raw) else "en"
    if not raw:
        return Intent(kind="chat", raw=raw, lang=lang)

    moment = now or datetime.now(timezone.utc)
    zone = str(tz or "UTC")

    try:
        return _classify(raw, moment, zone, user_id, db, lang)
    except Exception:  # noqa: BLE001 - routing must never break the bot
        return Intent(kind="chat", raw=raw, lang=lang)


def _classify(
    raw: str,
    now: datetime,
    tz: str,
    user_id: int | None,
    db: Any,
    lang: str,
) -> Intent:
    """Run the fixed classification order for one non-empty sentence."""

    # 1a. Snooze owns its duration words, so it is checked before the
    #     "action words with no date" gate (``snooze tomorrow`` has a date).
    snoozed = _parse_snooze(raw, now)
    if snoozed is not None:
        due_at, _hours = snoozed
        return Intent(
            kind="snooze",
            due_at=due_at,
            target_id=_snooze_target(db, user_id),
            raw=raw,
            lang=lang,
        )

    # 1b. Bare actions only apply when no deadline is present, so
    #     ``remind me to reply ... by friday`` stays a follow-up.
    has_date = _deadline(raw, now, tz) is not None
    if not has_date:
        action = _bare_action(raw)
        if action is not None:
            return Intent(kind=action, raw=raw, lang=lang)

    # 2. List requests are anchored at the start of the sentence.
    if _LIST_RE.match(raw):
        return Intent(kind="list", raw=raw, lang=lang)

    # 3. Follow-up triggers (English phrase or Khmer wording).
    if TRIGGER_RE.search(raw) or _FOLLOW_UP_KH_RE.search(raw):
        return Intent(kind="follow_up", raw=raw, lang=lang)

    # 4. Recurring rules need both a cadence word and a parseable rule.
    if _AUTOMATION_RE.search(raw):
        rule = parse_rule(raw, now, tz=tz)
        if isinstance(rule, dict):
            return Intent(kind="automation", rule=rule, raw=raw, lang=lang)

    # 5. A deadline plus a leftover title is a task (or a reminder).
    normalized = _normalize_khmer_dates(raw)
    due_at = _deadline(normalized, now, tz)
    if due_at is not None:
        try:
            title = strip_deadline_phrase(normalized, now, tz).strip(" .,!?:;-")
        except Exception:  # noqa: BLE001 - fall back to the raw sentence
            title = normalized
        title = _REMIND_PREFIX_RE.sub("", title).strip(" .,!?:;-")
        if title:
            kind = "reminder" if _REMIND_PREFIX_RE.match(raw) else "task"
            return Intent(
                kind=kind,
                title=title,
                due_at=due_at,
                due_label=parse_deadline(normalized, now, tz).label
                if parse_deadline(normalized, now, tz) is not None
                else "",
                contact=_contact(title),
                raw=raw,
                lang=lang,
            )

    # 6. Everything else belongs to the assistant.
    return Intent(kind="chat", raw=raw, lang=lang)
