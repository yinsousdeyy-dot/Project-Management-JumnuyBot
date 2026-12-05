"""User-defined recurring and event-triggered rules (master plan §5.1).

An automation is one small rule such as "every Monday 8am send me this week's
deadlines" or "when a lecturer posts a PDF in this group, tell me". The module
owns a single table, ``automations``, created on construction so that a
database built by an older release keeps working without touching
:data:`src.config.TABLE_SCHEMA` or the five-table schema snapshot.

Design rules:

* **Deterministic, no model calls.** Rule text is matched by a deliberately
  small regular-expression grammar. Time-of-day and relative durations are
  delegated to :mod:`src.deadline_parser` rather than re-implemented here.
* **Timezone-correct.** Every rule carries an IANA ``tz`` (defaulting to
  ``settings.default_timezone``) and next-run instants are computed with
  :class:`zoneinfo.ZoneInfo`, which handles daylight-saving transitions. All
  stored instants are UTC so text comparison in SQL stays valid.
* **Read-only payloads.** :meth:`AutomationEngine.tick` never sends anything;
  it returns payload dictionaries for the Telegram layer. Event rules are
  matched by :meth:`AutomationEngine.on_message`.
* **No chaining.** An automation can never create or trigger another
  automation: bot-authored messages are ignored and :meth:`create` refuses to
  run while the engine is assembling payloads.
"""

from __future__ import annotations

# ``AutomationEngine.list`` shadows the builtin ``list`` inside the class body,
# so annotations there must go through ``builtins``.
import builtins
import json
import logging
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.config import Database, Settings
from src.deadline_parser import parse_deadline

__all__ = [
    "ACTION_KINDS",
    "AutomationEngine",
    "MAX_AUTOMATIONS_PER_OWNER",
    "MAX_CONSECUTIVE_FAILURES",
    "MIN_INTERVAL_SECONDS",
    "STATES",
    "TRIGGER_KINDS",
    "parse_rule",
]

logger = logging.getLogger(__name__)

#: Supported trigger families.
TRIGGER_KINDS = frozenset({"cron", "interval", "event"})

#: Supported action families.
ACTION_KINDS = frozenset(
    {
        "send_deadlines_week",
        "send_digest",
        "notify_keyword",
        "notify_new_document",
        "custom_text",
    }
)

#: Lifecycle states a rule can be in.
STATES = frozenset({"active", "paused", "completed", "expired", "error"})

#: Hard cap per owner, so one user cannot flood the tick loop.
MAX_AUTOMATIONS_PER_OWNER = 20

#: Consecutive failures before a rule is parked in the ``error`` state.
MAX_CONSECUTIVE_FAILURES = 3

#: Shortest accepted repeating interval, to keep the 5-minute tick sane.
MIN_INTERVAL_SECONDS = 60

#: Hours of confirmed deadlines covered by the default ``send_deadlines_week``.
DEFAULT_DEADLINE_WINDOW_HOURS = 7 * 24

#: Rows returned to the digest action, newest last.
DIGEST_MESSAGE_WINDOW = 20

#: Clock used when a rule names a weekday or a day but no time.
DEFAULT_HOUR = 8
DEFAULT_MINUTE = 0

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS automations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
    scope_chat_id INTEGER,
    trigger_kind TEXT NOT NULL,
    trigger_spec TEXT NOT NULL DEFAULT '{}',
    action_kind TEXT NOT NULL,
    action_spec TEXT NOT NULL DEFAULT '{}',
    tz TEXT NOT NULL DEFAULT 'UTC',
    state TEXT NOT NULL DEFAULT 'active',
    last_run_at TEXT NOT NULL DEFAULT '',
    next_run_at TEXT NOT NULL DEFAULT '',
    run_count INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_automations_owner_state "
    "ON automations (owner_user_id, state)",
    "CREATE INDEX IF NOT EXISTS idx_automations_due "
    "ON automations (state, next_run_at)",
)

_WEEKDAY_NAMES = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

_WEEKDAY_INDEX: dict[str, int] = {}
for _position, _name in enumerate(_WEEKDAY_NAMES):
    _WEEKDAY_INDEX[_name] = _position
    _WEEKDAY_INDEX[_name[:3]] = _position
for _alias, _position in {
    "tues": 1,
    "weds": 2,
    "thur": 3,
    "thurs": 3,
}.items():
    _WEEKDAY_INDEX[_alias] = _position

_WEEKDAY_ALT = "|".join(sorted(_WEEKDAY_INDEX, key=len, reverse=True))

_UNIT_SECONDS: dict[str, int] = {
    "minute": 60,
    "minutes": 60,
    "min": 60,
    "mins": 60,
    "hour": 3600,
    "hours": 3600,
    "hr": 3600,
    "hrs": 3600,
    "day": 86400,
    "days": 86400,
    "week": 604800,
    "weeks": 604800,
}

_TRIGGER_WEEKLY_RE = re.compile(rf"\bevery\s+({_WEEKDAY_ALT})\b", re.IGNORECASE)
_TRIGGER_DAILY_RE = re.compile(r"\bevery\s+day\b", re.IGNORECASE)
_TRIGGER_INTERVAL_RE = re.compile(
    r"\bevery\s+(\d{1,4})\s+(minutes?|mins?|hours?|hrs?|days?|weeks?)\b",
    re.IGNORECASE,
)
_TRIGGER_ONCE_RE = re.compile(
    r"\bin\s+(\d{1,4})\s+(minutes?|mins?|hours?|hrs?|days?|weeks?)\b",
    re.IGNORECASE,
)
_TRIGGER_EVENT_RE = re.compile(r"\bwhen\s+(.+)$", re.IGNORECASE | re.DOTALL)
_GROUP_HINT_RE = re.compile(
    r"\bin\s+(this\s+(?:group|chat)|@[A-Za-z0-9_]+|-?\d+)\s*$",
    re.IGNORECASE,
)

_ACTION_REMIND_LEAD_RE = re.compile(
    r"\bremind\s+me\s+(\d{1,3})\s+(days?|hours?)\s+before\s+"
    r"(?:(?:every|the|each)\s+)?(?:confirmed\s+)?deadlines?\b",
    re.IGNORECASE,
)
_ACTION_DEADLINES_RE = re.compile(
    r"(?:send\s+me\s+)?(?:(?:this|next)\s+week['\u2019]s\s+)?deadlines?\b",
    re.IGNORECASE,
)
_ACTION_DIGEST_RE = re.compile(
    r"\b(?:send\s+me\s+(?:a\s+|the\s+)?)?(?:digest|summary|recap)\b",
    re.IGNORECASE,
)
_ACTION_REMIND_TEXT_RE = re.compile(r"\bremind\s+me(?:\s+to)?\s+(.+)$", re.IGNORECASE)
_ACTION_TELL_RE = re.compile(r"\btell\s+me\b", re.IGNORECASE)
_ACTION_SEND_RE = re.compile(r"\bsend\s+me\s+(.+)$", re.IGNORECASE)
_TRAILING_ACTION_RE = re.compile(
    r"\b(?:and\s+)?(?:tell|notify|ping|message|alert|remind|send)\s+me\b.*$",
    re.IGNORECASE,
)
_TRAILING_CLAUSE_RE = re.compile(
    r"\b(?:is|are|was|were)?\s*(?:posted|mentioned|shared|sent|uploaded)\b.*$",
    re.IGNORECASE,
)
_UNTIL_RE = re.compile(r"\buntil\s+(.+)$", re.IGNORECASE)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_WHITESPACE_RE = re.compile(r"\s+")

#: Guidance returned by :meth:`AutomationEngine.create` for unusable text.
PARSE_HINT = (
    "I could not read that rule. Try one of:\n"
    "- every monday 8am send me this week's deadlines\n"
    "- every day at 9am send a digest\n"
    "- every 12 hours send me this week's deadlines\n"
    "- in 2 hours remind me to check the portal\n"
    "- when a lecturer posts a PDF tell me"
)


def _utc_now() -> datetime:
    """Return the current instant as an aware UTC datetime."""

    return datetime.now(timezone.utc)


def _as_utc(moment: datetime | str | None) -> datetime:
    """Normalise ``moment`` to an aware UTC datetime.

    ``None`` means "now"; naive datetimes and ISO strings without an offset are
    interpreted as UTC so callers never need to think about the server zone.
    """

    if moment is None:
        return _utc_now()
    if isinstance(moment, str):
        parsed = _parse_iso(moment)
        return parsed or _utc_now()
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO-8601 instant into an aware UTC datetime, or ``None``."""

    if isinstance(value, datetime):
        return _as_utc(value)
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    """Render an instant as a UTC ISO-8601 string (text-sortable)."""

    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _resolve_zone(tz_name: str | tzinfo | None) -> tzinfo:
    """Return a usable ``tzinfo`` for ``tz_name``, falling back to UTC."""

    if isinstance(tz_name, tzinfo):
        return tz_name
    name = str(tz_name or "").strip()
    if not name or name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _combine_local(
    day: date, hour: int, minute: int, zone: tzinfo
) -> datetime:
    """Build an aware instant for ``day`` at ``hour:minute`` in ``zone``.

    Wall-clock times that do not exist because of a daylight-saving jump (for
    example 02:30 on a spring-forward Sunday) are shifted forward by an hour so
    the rule still fires; ambiguous times resolve to their first occurrence
    (``fold=0``), which keeps the result deterministic.
    """

    naive = datetime(day.year, day.month, day.day, hour, minute)
    candidate = naive.replace(tzinfo=zone, fold=0)
    round_trip = candidate.astimezone(timezone.utc).astimezone(zone)
    if round_trip.replace(tzinfo=None) != naive:
        candidate = (naive + timedelta(hours=1)).replace(tzinfo=zone, fold=0)
    return candidate


def _parse_duration(amount: str, unit: str) -> int:
    """Return a duration in seconds for ``amount`` of ``unit``."""

    try:
        count = int(amount)
    except (TypeError, ValueError):
        return 0
    seconds = _UNIT_SECONDS.get(str(unit).lower().rstrip("."), 0)
    return max(count, 0) * seconds


def _clock_from(
    text: str, reference: datetime, tz_name: str
) -> tuple[int, int] | None:
    """Extract ``(hour, minute)`` from ``text`` via :mod:`src.deadline_parser`."""

    if not text.strip():
        return None
    parsed = parse_deadline(text, now=reference, tz=tz_name)
    if parsed is None or not parsed.has_time:
        return None
    local = parsed.due_at.astimezone(_resolve_zone(tz_name))
    return local.hour, local.minute


def _parse_event_subject(subject: str) -> tuple[dict[str, Any], str] | None:
    """Turn "a lecturer posts a PDF in this group" into a trigger + action."""

    text = subject.strip().strip(" .,!?:;")
    text = _TRAILING_ACTION_RE.sub("", text).strip()
    group: str | None = None
    hint = _GROUP_HINT_RE.search(text)
    if hint is not None:
        group = hint.group(1).strip()
        text = text[: hint.start()].strip()

    text = re.sub(r"^(?:a|an|the)\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"^(?:lecturer|teacher|instructor|professor|someone|somebody|anyone|"
        r"student|admin)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"^(?:posts?|sends?|shares?|uploads?|says?|mentions?|writes?|asks?)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )

    if re.search(
        r"\b(?:pdf|pdfs|document|documents|file|files|attachment)\b", text, re.I
    ):
        file_type = "pdf" if re.search(r"\bpdfs?\b", text, re.I) else ""
        spec: dict[str, Any] = {"kind": "document", "file_type": file_type}
        if group is not None:
            spec["group"] = group
        return spec, "notify_new_document"

    text = _TRAILING_CLAUSE_RE.sub("", text).strip()
    keyword = re.sub(
        r"^(?:word|the\s+word|keyword|about|anything\s+about)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    keyword = re.sub(r"\s+in\s+.*$", "", keyword)
    keyword = keyword.strip(" \"'\u201c\u201d")
    if not keyword:
        return None
    spec = {"kind": "keyword", "keyword": keyword}
    if group is not None:
        spec["group"] = group
    return spec, "notify_keyword"


def _parse_trigger(
    text: str, reference: datetime, tz_name: str
) -> dict[str, Any] | None:
    """Return a trigger spec for the first recognised schedule in ``text``."""

    match = _TRIGGER_WEEKLY_RE.search(text)
    if match is not None:
        weekday = _WEEKDAY_INDEX.get(match.group(1).lower())
        if weekday is None:
            return None
        clock = _clock_from(text[match.end() :], reference, tz_name)
        hour, minute = clock or (DEFAULT_HOUR, DEFAULT_MINUTE)
        return {"kind": "weekly", "weekday": weekday, "hour": hour, "minute": minute}

    match = _TRIGGER_DAILY_RE.search(text)
    if match is not None:
        clock = _clock_from(text[match.end() :], reference, tz_name)
        hour, minute = clock or (DEFAULT_HOUR, DEFAULT_MINUTE)
        return {"kind": "daily", "hour": hour, "minute": minute}

    match = _TRIGGER_INTERVAL_RE.search(text)
    if match is not None:
        seconds = _parse_duration(match.group(1), match.group(2))
        if seconds <= 0:
            return None
        return {"kind": "interval", "seconds": max(seconds, MIN_INTERVAL_SECONDS)}

    match = _TRIGGER_ONCE_RE.search(text)
    if match is not None:
        phrase = match.group(0)
        seconds = _parse_duration(match.group(1), match.group(2))
        if seconds <= 0:
            return None
        if str(match.group(2)).lower().startswith("week"):
            # The shared parser understands minutes/hours/days only; express
            # weeks as days so there is still exactly one date implementation.
            phrase = f"in {int(match.group(1)) * 7} days"
        parsed = parse_deadline(phrase, now=reference, tz=tz_name)
        if parsed is None:
            return None
        return {"kind": "once", "at": _iso(parsed.due_at)}

    match = _TRIGGER_EVENT_RE.search(text)
    if match is not None:
        event = _parse_event_subject(match.group(1))
        if event is None:
            return None
        spec, _ = event
        return spec

    if _ACTION_REMIND_LEAD_RE.search(text) is not None:
        # "remind me 1 day before every confirmed deadline" names no clock, so
        # it is checked once a day at the default hour.
        return {
            "kind": "daily",
            "hour": DEFAULT_HOUR,
            "minute": DEFAULT_MINUTE,
            "deadline_scan": True,
        }

    return None


def _parse_action(
    text: str, trigger: dict[str, Any], reference: datetime, tz_name: str
) -> tuple[str, dict[str, Any], tuple[int, int] | None] | None:
    """Return ``(action_kind, action_spec, span_to_cut)`` for ``text``."""

    match = _ACTION_REMIND_LEAD_RE.search(text)
    if match is not None:
        seconds = _parse_duration(match.group(1), match.group(2))
        hours = max(seconds // 3600, 1)
        return (
            "send_deadlines_week",
            {"window_hours": hours},
            match.span(),
        )

    match = _ACTION_DEADLINES_RE.search(text)
    if match is not None:
        return (
            "send_deadlines_week",
            {"window_hours": DEFAULT_DEADLINE_WINDOW_HOURS},
            match.span(),
        )

    match = _ACTION_DIGEST_RE.search(text)
    if match is not None:
        return "send_digest", {"messages": DIGEST_MESSAGE_WINDOW}, match.span()

    match = _ACTION_REMIND_TEXT_RE.search(text)
    if match is not None:
        reminder = match.group(1).strip(" .,!?:;")
        if reminder:
            return "custom_text", {"text": reminder}, match.span()
        return None

    match = _ACTION_TELL_RE.search(text)
    if match is not None:
        kind = str(trigger.get("kind", ""))
        if kind == "document":
            return "notify_new_document", {}, match.span()
        if kind == "keyword":
            return "notify_keyword", {"keyword": trigger.get("keyword", "")}, match.span()
        return None

    match = _ACTION_SEND_RE.search(text)
    if match is not None:
        body = match.group(1).strip(" .,!?:;")
        if body:
            return "custom_text", {"text": body}, match.span()
        return None

    return None


def parse_rule(
    text: str,
    reference: datetime | None = None,
    *,
    tz: str | None = None,
) -> dict[str, Any] | None:
    """Parse one automation rule with a small, deterministic grammar.

    Recognised schedules are ``every <weekday> [at <time>]``,
    ``every day [at <time>]``, ``every <N> <unit>``, ``in <N> <unit>`` and
    ``when <keyword|pdf|document> [in <group>]``. Recognised actions are
    "send me this week's deadlines", "digest", "tell me" and
    "remind me to <text>"; a trailing ``until <date>`` bounds the rule.

    Args:
        text: Free text such as ``"every monday 8am send me deadlines"``.
        reference: Reference instant for relative durations and weekday
            resolution. Defaults to the current UTC instant.
        tz: IANA zone used to resolve clock times. Defaults to UTC.

    Returns:
        ``{"trigger_kind", "trigger_spec", "action_kind", "action_spec",
        "summary"}`` or ``None`` when no schedule can be recognised. The
        function never raises.
    """

    if not isinstance(text, str) or not text.strip():
        return None
    moment = _as_utc(reference)
    tz_name = str(tz or "UTC")

    try:
        working = _WHITESPACE_RE.sub(" ", text).strip()
        until: str | None = None
        match = _UNTIL_RE.search(working)
        if match is not None:
            parsed = parse_deadline(match.group(1).strip(), now=moment, tz=tz_name)
            if parsed is not None:
                until = _iso(parsed.due_at)
                working = working[: match.start()].strip()

        trigger = _parse_trigger(working, moment, tz_name)
        if trigger is None:
            return None

        action = _parse_action(working, trigger, moment, tz_name)
        if action is not None:
            action_kind, action_spec, span = action
            if span is not None:
                working = (working[: span[0]] + " " + working[span[1] :]).strip()
        else:
            kind = str(trigger.get("kind", ""))
            if kind == "document":
                action_kind, action_spec = "notify_new_document", {}
            elif kind == "keyword":
                action_kind = "notify_keyword"
                action_spec = {"keyword": trigger.get("keyword", "")}
            else:
                action_kind = "custom_text"
                action_spec = {"text": "Automation reminder."}

        if until is not None:
            trigger["until"] = until

        return {
            "trigger_kind": _trigger_kind(trigger),
            "trigger_spec": trigger,
            "action_kind": action_kind,
            "action_spec": action_spec,
            "summary": _summarise(trigger, action_kind, action_spec),
        }
    except Exception:  # noqa: BLE001 - parsing is best effort by contract
        logger.debug("Automation rule could not be parsed", exc_info=True)
        return None


def _trigger_kind(trigger: dict[str, Any]) -> str:
    """Map a concrete trigger spec onto its storage family."""

    kind = str(trigger.get("kind", ""))
    if kind in {"keyword", "document"}:
        return "event"
    if kind == "interval":
        return "interval"
    if kind == "once":
        return "interval"
    return "cron"


def _summarise(
    trigger: dict[str, Any], action_kind: str, action_spec: dict[str, Any]
) -> str:
    """Render a one-line, human-readable description of a parsed rule."""

    kind = str(trigger.get("kind", ""))
    if kind == "weekly":
        weekday = _WEEKDAY_NAMES[int(trigger.get("weekday", 0)) % 7]
        when = (
            f"every {weekday} at {int(trigger.get('hour', 0)):02d}:"
            f"{int(trigger.get('minute', 0)):02d}"
        )
    elif kind == "daily":
        when = (
            f"every day at {int(trigger.get('hour', 0)):02d}:"
            f"{int(trigger.get('minute', 0)):02d}"
        )
    elif kind == "interval":
        when = f"every {_human_duration(int(trigger.get('seconds', 0)))}"
    elif kind == "once":
        when = f"once at {trigger.get('at', '')}"
    elif kind == "keyword":
        when = f"when \u201c{trigger.get('keyword', '')}\u201d is mentioned"
    elif kind == "document":
        label = "PDF" if trigger.get("file_type") == "pdf" else "document"
        when = f"when a {label} is posted"
    else:  # pragma: no cover - defensive; _parse_trigger never yields this
        when = "on an unknown schedule"

    if action_kind == "send_deadlines_week":
        hours = int(action_spec.get("window_hours", DEFAULT_DEADLINE_WINDOW_HOURS))
        action = f"send deadlines due in the next {_human_duration(hours * 3600)}"
    elif action_kind == "send_digest":
        action = "send a digest"
    elif action_kind == "notify_keyword":
        action = "tell me"
    elif action_kind == "notify_new_document":
        action = "tell me"
    else:
        action = f"send \u201c{action_spec.get('text', '')}\u201d"
    return f"{when} \u2192 {action}"


def _human_duration(seconds: int) -> str:
    """Render a duration in seconds as a compact English phrase."""

    for unit, size in (
        ("week", 7 * 86400),
        ("day", 86400),
        ("hour", 3600),
        ("minute", 60),
    ):
        if seconds and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} seconds"


def _loads(value: Any) -> dict[str, Any]:
    """Return a JSON object column as a dict, tolerating junk."""

    if isinstance(value, dict):
        return dict(value)
    text = str(value or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _dumps(value: dict[str, Any]) -> str:
    """Serialise a spec deterministically so duplicates compare byte-equal."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _first_sentence(text: str, limit: int = 160) -> str:
    """Return the first sentence of ``text``, whitespace-collapsed and capped."""

    clean = _WHITESPACE_RE.sub(" ", str(text or "")).strip()
    if not clean:
        return ""
    sentence = _SENTENCE_SPLIT_RE.split(clean, maxsplit=1)[0].strip()
    if len(sentence) > limit:
        sentence = sentence[: max(limit - 3, 0)].rstrip() + "..."
    return sentence


def _message_info(message: Any) -> dict[str, Any] | None:
    """Normalise a Telegram ``Message`` (or dict) into the fields we match on."""

    if message is None:
        return None

    def pick(name: str, default: Any = None) -> Any:
        if isinstance(message, dict):
            return message.get(name, default)
        return getattr(message, name, default)

    chat_id = pick("chat_id")
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        chat = pick("chat")
        candidate = getattr(chat, "id", None) if chat is not None else None
        chat_id = candidate if isinstance(candidate, int) else None
    if chat_id is None:
        return None

    document = pick("document")
    sender = pick("from_user")
    text = pick("text") or pick("caption") or ""
    return {
        "chat_id": int(chat_id),
        "text": str(text),
        "is_document": document is not None,
        "file_name": str(getattr(document, "file_name", "") or ""),
        "mime_type": str(getattr(document, "mime_type", "") or ""),
        "is_bot": bool(getattr(sender, "is_bot", False)),
    }


def _is_pdf(info: dict[str, Any]) -> bool:
    """Return whether an event message carries a PDF document."""

    name = str(info.get("file_name") or "").lower()
    mime = str(info.get("mime_type") or "").lower()
    return name.endswith(".pdf") or mime == "application/pdf"


class AutomationEngine:
    """Storage and scheduling for user-defined automation rules.

    Args:
        db: Shared storage handle. The ``automations`` table and its indexes
            are created idempotently in the constructor, so the module can be
            added to an existing database without a schema migration.
        settings: Runtime settings; ``default_timezone`` is copied onto each
            new rule.

    Every method is synchronous and offline. The Telegram layer calls it
    through :meth:`src.bot_services.BotServices.call` so the shared SQLite
    connection is never used concurrently.
    """

    def __init__(self, db: Database, settings: Settings | None = None) -> None:
        self.db = db
        self.settings = settings
        self._execution_depth = 0
        self.db.execute(_TABLE_SQL)
        for statement in _INDEX_SQL:
            self.db.execute(statement)

    # -- configuration -----------------------------------------------------

    @property
    def default_timezone(self) -> str:
        """Return the configured default zone, falling back to ``"UTC"``."""

        name = str(getattr(self.settings, "default_timezone", "") or "").strip()
        return name or "UTC"

    def parse_rule(
        self, text: str, reference: datetime | None = None
    ) -> dict[str, Any] | None:
        """Parse ``text`` using the engine's configured default timezone."""

        return parse_rule(text, reference, tz=self.default_timezone)

    # -- no-chaining guard -------------------------------------------------

    @contextmanager
    def _executing(self) -> Iterator[None]:
        """Mark that payloads are being assembled, so creation is refused."""

        self._execution_depth += 1
        try:
            yield
        finally:
            self._execution_depth -= 1

    # -- row helpers -------------------------------------------------------

    @staticmethod
    def _row(row: dict[str, Any]) -> dict[str, Any]:
        """Decode a stored row's JSON specs into dictionaries."""

        rule = dict(row)
        rule["trigger_spec"] = _loads(rule.get("trigger_spec"))
        rule["action_spec"] = _loads(rule.get("action_spec"))
        return rule

    def get(self, automation_id: int) -> dict[str, Any] | None:
        """Return one rule as a decoded dictionary, or ``None``."""

        rows = self.db.query(
            "SELECT * FROM automations WHERE id = ?", (int(automation_id),)
        )
        return self._row(rows[0]) if rows else None

    def list(
        self, owner_user_id: int, include_paused: bool = False
    ) -> list[dict[str, Any]]:
        """List one owner's rules, oldest first.

        Active and failed rules are always shown: a failed rule needs the
        owner's attention, so hiding it would be worse than showing it.
        Paused rules appear only with ``include_paused=True``.
        """

        states = ["active", "error"]
        if include_paused:
            states.append("paused")
        placeholders = ", ".join("?" for _ in states)
        rows = self.db.query(
            f"SELECT * FROM automations WHERE owner_user_id = ? "
            f"AND state IN ({placeholders}) ORDER BY id ASC",
            (int(owner_user_id), *states),
        )
        return [self._row(row) for row in rows]

    # -- lifecycle ---------------------------------------------------------

    def create(
        self,
        owner_user_id: int,
        text: str,
        scope_chat_id: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Create a rule from free text and return a result dictionary.

        Returns:
            ``{"ok": True, "deduped": bool, "automation": dict}`` on success,
            or ``{"ok": False, "reason": str, "message": str}`` when the text
            is unreadable, the owner is unknown, the per-owner cap is reached,
            or creation was attempted from inside an automation run.
        """

        if self._execution_depth:
            return {
                "ok": False,
                "reason": "no_chaining",
                "message": "Automations cannot create other automations.",
            }

        owner = _coerce_id(owner_user_id)
        if owner is None:
            return {
                "ok": False,
                "reason": "invalid_owner",
                "message": "An automation needs a valid owner.",
            }

        moment = _as_utc(now)
        parsed = parse_rule(text, moment, tz=self.default_timezone)
        if parsed is None:
            return {"ok": False, "reason": "unparsed", "message": PARSE_HINT}

        trigger_spec = dict(parsed["trigger_spec"])
        trigger_kind = parsed["trigger_kind"]
        action_kind = parsed["action_kind"]
        action_spec = dict(parsed["action_spec"])
        scope = self._resolve_scope(trigger_spec, scope_chat_id)

        used = self.db.query(
            "SELECT COUNT(*) AS total FROM automations "
            "WHERE owner_user_id = ? AND state IN ('active', 'paused', 'error')",
            (owner,),
        )
        if int(used[0]["total"] if used else 0) >= MAX_AUTOMATIONS_PER_OWNER:
            return {
                "ok": False,
                "reason": "limit",
                "message": (
                    f"You already have {MAX_AUTOMATIONS_PER_OWNER} automations. "
                    "Delete one first."
                ),
            }

        existing = self._find_duplicate(
            owner, scope, trigger_kind, trigger_spec, action_kind, action_spec
        )
        if existing is not None:
            return {"ok": True, "deduped": True, "automation": existing}

        tz_name = self.default_timezone
        next_run = self.compute_next(trigger_spec, tz_name, moment) or ""
        stamp = _iso(moment)
        cursor = self.db.execute(
            """
            INSERT INTO automations
                (owner_user_id, scope_chat_id, trigger_kind, trigger_spec,
                 action_kind, action_spec, tz, state, last_run_at, next_run_at,
                 run_count, consecutive_failures, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', '', ?, 0, 0, ?, ?)
            """,
            (
                owner,
                scope,
                trigger_kind,
                _dumps(trigger_spec),
                action_kind,
                _dumps(action_spec),
                tz_name,
                next_run,
                stamp,
                stamp,
            ),
        )
        created = self.get(int(cursor.lastrowid or 0))
        return {"ok": True, "deduped": False, "automation": created or {}}

    def _resolve_scope(
        self, trigger_spec: dict[str, Any], scope_chat_id: int | None
    ) -> int | None:
        """Resolve a parsed ``in <group>`` hint into a chat id when possible."""

        hint = trigger_spec.pop("group", None)
        if isinstance(hint, str):
            text = hint.strip()
            if text.lower().startswith("this"):
                return _coerce_id(scope_chat_id)
            if re.fullmatch(r"-?\d+", text):
                return int(text)
        return _coerce_id(scope_chat_id)

    def _find_duplicate(
        self,
        owner: int,
        scope: int | None,
        trigger_kind: str,
        trigger_spec: dict[str, Any],
        action_kind: str,
        action_spec: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Return an existing identical rule, ignoring paused/dead rows."""

        rows = self.db.query(
            "SELECT * FROM automations WHERE owner_user_id = ? "
            "AND trigger_kind = ? AND action_kind = ? "
            "AND state IN ('active', 'paused', 'error') ORDER BY id ASC",
            (owner, trigger_kind, action_kind),
        )
        wanted_trigger = _dumps(trigger_spec)
        wanted_action = _dumps(action_spec)
        for row in rows:
            stored = self._row(row)
            if stored.get("scope_chat_id") != scope:
                continue
            if _dumps(stored["trigger_spec"]) != wanted_trigger:
                continue
            if _dumps(stored["action_spec"]) != wanted_action:
                continue
            return stored
        return None

    def pause(
        self, automation_id: int, owner_user_id: int | None = None
    ) -> dict[str, Any]:
        """Pause an active (or failed) rule."""

        return self._set_state(
            automation_id,
            owner_user_id,
            allowed={"active", "error"},
            new_state="paused",
        )

    def resume(
        self,
        automation_id: int,
        owner_user_id: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Reactivate a paused or failed rule and recompute its next run."""

        result = self._set_state(
            automation_id,
            owner_user_id,
            allowed={"paused", "error"},
            new_state="active",
        )
        if not result.get("ok"):
            return result
        rule = result["automation"]
        if rule.get("trigger_kind") == "event":
            return result
        moment = _as_utc(now)
        next_run = self.compute_next(rule["trigger_spec"], rule["tz"], moment) or ""
        self.db.execute(
            "UPDATE automations SET next_run_at = ?, consecutive_failures = 0, "
            "updated_at = ? WHERE id = ?",
            (next_run, _iso(moment), int(automation_id)),
        )
        refreshed = self.get(int(automation_id))
        return {"ok": True, "automation": refreshed or rule}

    def delete(
        self, automation_id: int, owner_user_id: int | None = None
    ) -> dict[str, Any]:
        """Delete a rule permanently."""

        rule = self._owned(automation_id, owner_user_id)
        if rule is None:
            return {"ok": False, "reason": "not_found", "message": "No such automation."}
        self.db.execute("DELETE FROM automations WHERE id = ?", (int(automation_id),))
        return {"ok": True, "automation": rule}

    def _owned(
        self, automation_id: Any, owner_user_id: int | None
    ) -> dict[str, Any] | None:
        """Return a rule when it exists and belongs to ``owner_user_id``."""

        rule_id = _coerce_id(automation_id)
        if rule_id is None:
            return None
        rule = self.get(rule_id)
        if rule is None:
            return None
        if owner_user_id is not None:
            owner = _coerce_id(owner_user_id)
            if owner is None or int(rule["owner_user_id"]) != owner:
                return None
        return rule

    def _set_state(
        self,
        automation_id: int,
        owner_user_id: int | None,
        *,
        allowed: set[str],
        new_state: str,
    ) -> dict[str, Any]:
        """Move a rule to ``new_state`` when its current state is allowed."""

        rule = self._owned(automation_id, owner_user_id)
        if rule is None:
            return {"ok": False, "reason": "not_found", "message": "No such automation."}
        if str(rule["state"]) not in allowed:
            return {
                "ok": False,
                "reason": "not_allowed",
                "message": f"Automation #{rule['id']} is {rule['state']}.",
                "automation": rule,
            }
        self.db.execute(
            "UPDATE automations SET state = ?, updated_at = ? WHERE id = ?",
            (new_state, _iso(_utc_now()), int(rule["id"])),
        )
        return {"ok": True, "automation": self.get(int(rule["id"])) or rule}

    # -- scheduling --------------------------------------------------------

    @staticmethod
    def compute_next(
        spec: dict[str, Any] | str,
        tz: str | tzinfo | None,
        after: datetime | str | None,
    ) -> str | None:
        """Return the next UTC ISO-8601 instant strictly after ``after``.

        Weekday and daily rules keep their wall-clock time across daylight
        saving transitions: :func:`_combine_local` resolves the local time in
        ``tz`` and handles skipped and ambiguous hours deterministically.

        Returns:
            A UTC ISO-8601 string, or ``None`` for event rules, one-shot rules
            already in the past, schedules beyond an ``until`` bound, or
            unknown specs.
        """

        parsed = spec if isinstance(spec, dict) else _loads(spec)
        moment = _as_utc(after)
        zone = _resolve_zone(tz)
        kind = str(parsed.get("kind", ""))

        if kind == "event":
            return None

        if kind == "once":
            at = _parse_iso(parsed.get("at"))
            if at is None or at <= moment:
                return None
            return _iso(at)

        if kind == "interval":
            try:
                seconds = int(parsed.get("seconds", 0))
            except (TypeError, ValueError):
                return None
            if seconds <= 0:
                return None
            return _iso(moment + timedelta(seconds=max(seconds, MIN_INTERVAL_SECONDS)))

        local = moment.astimezone(zone)
        try:
            hour = int(parsed.get("hour", DEFAULT_HOUR))
            minute = int(parsed.get("minute", DEFAULT_MINUTE))
        except (TypeError, ValueError):
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None

        candidate: datetime | None = None
        if kind == "daily":
            day = local.date()
            for _ in range(8):
                attempt = _combine_local(day, hour, minute, zone)
                if attempt > local:
                    candidate = attempt
                    break
                day = day + timedelta(days=1)
        elif kind == "weekly":
            try:
                weekday = int(parsed.get("weekday", 0)) % 7
            except (TypeError, ValueError):
                return None
            ahead = (weekday - local.weekday()) % 7
            day = local.date() + timedelta(days=ahead)
            attempt = _combine_local(day, hour, minute, zone)
            if attempt <= local:
                attempt = _combine_local(day + timedelta(days=7), hour, minute, zone)
            candidate = attempt

        if candidate is None:
            return None

        until = _parse_iso(parsed.get("until"))
        if until is not None and candidate > until:
            return None
        return _iso(candidate)

    def due(self, now: datetime | None = None) -> builtins.list[dict[str, Any]]:
        """Return active rules whose ``next_run_at`` is due at ``now``."""

        moment = _iso(_as_utc(now))
        rows = self.db.query(
            "SELECT * FROM automations WHERE state = 'active' "
            "AND next_run_at <> '' AND next_run_at <= ? "
            "ORDER BY next_run_at ASC, id ASC",
            (moment,),
        )
        return [self._row(row) for row in rows]

    def mark_run(
        self,
        automation_id: int,
        ok: bool,
        error: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record one run attempt and advance the rule's schedule.

        A successful run resets the failure counter and moves
        ``next_run_at`` forward; a one-shot rule that has fired (or a repeating
        rule whose ``until`` bound has been reached) becomes ``completed``.
        After :data:`MAX_CONSECUTIVE_FAILURES` failures the rule is parked in
        ``error`` until the owner resumes or deletes it.
        """

        rule = self.get(int(automation_id))
        if rule is None:
            return {"ok": False, "reason": "not_found", "message": "No such automation."}

        moment = _as_utc(now)
        stamp = _iso(moment)
        failures = int(rule.get("consecutive_failures") or 0)

        if ok:
            failures = 0
            state = str(rule["state"])
            if state == "active" and rule["trigger_kind"] != "event":
                next_run = self.compute_next(rule["trigger_spec"], rule["tz"], moment)
                if next_run:
                    next_run_at = next_run
                else:
                    next_run_at = ""
                    state = "completed"
            else:
                next_run_at = "" if rule["trigger_kind"] == "event" else rule["next_run_at"]
        else:
            failures += 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                state = "error"
                next_run_at = str(rule.get("next_run_at") or "")
            else:
                state = str(rule["state"])
                next_run = (
                    self.compute_next(rule["trigger_spec"], rule["tz"], moment)
                    if rule["trigger_kind"] != "event"
                    else None
                )
                next_run_at = next_run or str(rule.get("next_run_at") or "")

        self.db.execute(
            "UPDATE automations SET state = ?, last_run_at = ?, next_run_at = ?, "
            "run_count = run_count + 1, consecutive_failures = ?, updated_at = ? "
            "WHERE id = ?",
            (state, stamp, next_run_at, failures, stamp, int(rule["id"])),
        )
        if not ok and error:
            logger.info("Automation #%s failed (%s): %s", rule["id"], failures, error)
        return {"ok": True, "automation": self.get(int(rule["id"])) or rule}

    def expire_stale(self, now: datetime | None = None) -> int:
        """Mark rules past their ``until`` bound as ``expired``.

        Returns:
            The number of rules that changed state.
        """

        moment = _as_utc(now)
        rows = self.db.query(
            "SELECT * FROM automations WHERE state IN ('active', 'paused')"
        )
        expired = 0
        for row in rows:
            rule = self._row(row)
            until = _parse_iso(rule["trigger_spec"].get("until"))
            if until is None or moment < until:
                continue
            self.db.execute(
                "UPDATE automations SET state = 'expired', updated_at = ? WHERE id = ?",
                (_iso(moment), int(rule["id"])),
            )
            expired += 1
        return expired

    # -- payloads ----------------------------------------------------------

    def tick(self, now: datetime | None = None) -> builtins.list[dict[str, Any]]:
        """Return delivery payloads for every rule that is due at ``now``.

        The engine never sends anything and never marks a rule as run: the
        Telegram layer reports the outcome through :meth:`mark_run`, so a send
        failure stays retryable. Each payload is
        ``{"automation_id", "chat_id", "text", "action_kind"}`` where
        ``chat_id`` is the owner's private chat.

        Event rules are excluded here: they are matched by :meth:`on_message`.
        """

        moment = _as_utc(now)
        self.expire_stale(moment)
        payloads: builtins.list[dict[str, Any]] = []
        with self._executing():
            for rule in self.due(moment):
                if rule["trigger_kind"] == "event":
                    continue
                try:
                    text = self._payload_text(rule, moment)
                except Exception:  # noqa: BLE001 - one bad rule must not stop the tick
                    logger.exception("Could not assemble automation #%s", rule["id"])
                    continue
                if not text:
                    continue
                payloads.append(
                    {
                        "automation_id": int(rule["id"]),
                        "chat_id": int(rule["owner_user_id"]),
                        "text": text,
                        "action_kind": str(rule["action_kind"]),
                    }
                )
        return payloads

    def _payload_text(self, rule: dict[str, Any], now: datetime) -> str:
        """Build the message body for one due rule."""

        action = str(rule["action_kind"])
        spec = rule["action_spec"]
        if action == "send_deadlines_week":
            window = int(spec.get("window_hours", DEFAULT_DEADLINE_WINDOW_HOURS))
            return self._deadlines_text(int(rule["owner_user_id"]), now, window)
        if action == "send_digest":
            return self._digest_text(rule.get("scope_chat_id"))
        if action == "custom_text":
            return str(spec.get("text") or "")
        return ""

    def _deadlines_text(self, owner: int, now: datetime, window_hours: int) -> str:
        """Summarise the owner's confirmed deadlines inside the window."""

        window = max(int(window_hours), 1)
        end = now + timedelta(hours=window)
        rows = self.db.query(
            "SELECT id, title, due_date FROM assignments "
            "WHERE owner_user_id = ? AND status = 'confirmed'",
            (owner,),
        )
        items: builtins.list[tuple[datetime, str]] = []
        for row in rows:
            due = _parse_iso(row.get("due_date"))
            if due is None or due < now or due > end:
                continue
            items.append((due, str(row.get("title") or "").strip()))
        items.sort(key=lambda item: (item[0], item[1]))

        header = f"Deadlines in the next {_human_duration(window * 3600)}:"
        if not items:
            return f"{header}\nnone"
        lines = [header]
        for due, title in items:
            label = due.strftime("%Y-%m-%d %H:%M")
            lines.append(f"- {label} UTC - {title or '(untitled)'}")
        return "\n".join(lines)

    def _digest_text(self, scope_chat_id: Any) -> str:
        """Return one deterministic line about the group's recent messages."""

        chat_id = _coerce_id(scope_chat_id)
        if chat_id is None:
            return "Digest: no group is linked to this automation."
        messages = self.db.list_messages(chat_id=chat_id)
        recent = [m for m in messages[-DIGEST_MESSAGE_WINDOW:] if str(m.text).strip()]
        if not recent:
            return f"Digest for chat {chat_id}: no recent messages."
        latest = recent[-1]
        sentence = _first_sentence(latest.text) or "(empty message)"
        author = str(getattr(latest, "sender_name", "") or "").strip()
        prefix = f"{author}: " if author else ""
        return f"Digest for chat {chat_id}: {prefix}{sentence}"

    def on_message(self, message: Any) -> builtins.list[dict[str, Any]]:
        """Match an incoming message against every active event rule.

        Args:
            message: A Telegram ``Message`` (or a mapping with the same
                fields).

        Returns:
            Payloads for the owners of matching rules, in rule-id order. Each
            payload has the same shape as :meth:`tick`. Bot-authored messages
            are ignored, which is what makes automation chaining impossible.
        """

        info = _message_info(message)
        if info is None or info.get("is_bot"):
            return []

        payloads: builtins.list[dict[str, Any]] = []
        with self._executing():
            rows = self.db.query(
                "SELECT * FROM automations WHERE state = 'active' "
                "AND trigger_kind = 'event' ORDER BY id ASC"
            )
            for row in rows:
                rule = self._row(row)
                scope = _coerce_id(rule.get("scope_chat_id"))
                if scope is not None and scope != info["chat_id"]:
                    continue
                text = self._event_text(rule, info)
                if not text:
                    continue
                payloads.append(
                    {
                        "automation_id": int(rule["id"]),
                        "chat_id": int(rule["owner_user_id"]),
                        "text": text,
                        "action_kind": str(rule["action_kind"]),
                    }
                )
                stamp = _iso(_utc_now())
                self.db.execute(
                    "UPDATE automations SET last_run_at = ?, "
                    "run_count = run_count + 1, updated_at = ? WHERE id = ?",
                    (stamp, stamp, int(rule["id"])),
                )
        return payloads

    def _event_text(self, rule: dict[str, Any], info: dict[str, Any]) -> str:
        """Return the notification body when ``info`` matches ``rule``."""

        spec = rule["trigger_spec"]
        kind = str(spec.get("kind", ""))
        chat = info["chat_id"]
        if kind == "document":
            if not info["is_document"]:
                return ""
            if spec.get("file_type") == "pdf" and not _is_pdf(info):
                return ""
            label = info.get("file_name") or "an unnamed file"
            return f"New document in chat {chat}: {label}"
        if kind == "keyword":
            keyword = str(spec.get("keyword") or "").strip()
            if not keyword:
                return ""
            if keyword.lower() not in str(info.get("text") or "").lower():
                return ""
            excerpt = _first_sentence(info.get("text") or "", 120)
            return f"Keyword \u201c{keyword}\u201d matched in chat {chat}: {excerpt}"
        return ""


def _coerce_id(value: Any) -> int | None:
    """Coerce a Telegram id to ``int``, rejecting booleans and junk."""

    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
