"""Private-chat personal assistant logic for JumnuyBot.

This module owns every decision behind the five reply-keyboard buttons a user
sees in a private chat: ``⚡ Urgent``, ``⭐ Important``, ``🔎 Search``,
``📝 Summary`` and ``📅 Schedule``. It is deliberately free of Telegram
imports so the whole feature is testable offline: handlers translate updates
into plain arguments, and this module returns plain dictionaries with a
ready-to-send ``reply`` string.

Design rules
------------
* **Never raise.** Every public method tolerates malformed input and degrades
  to an explanatory reply, because a bad message must not stop the bot loop.
* **No hidden network calls.** Urgency analysis may consult the Rayu gateway
  through an injected client and call escalation goes through
  :class:`~src.call_escalation.CallEscalator`; both are inert in tests.
* **Deterministic time.** ``now`` is injectable so deadline maths and reminder
  scheduling are reproducible.

The user's private chat is treated as their own archive: consent is implicit
there, which is why ingestion is always called with
``require_authorization=False`` for private messages.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from html import escape
from sqlite3 import IntegrityError
from typing import Any, Iterable

from src import secretary
from src.call_escalation import CallEscalator, build_call_message
from src.config import Database, Settings
from src.deadline_parser import ParsedDeadline, parse_deadline, strip_deadline_phrase
from src.message_search import MessageSearch, tokenize, visible_chat_ids
from src.models import Message
from src.source_references import render_hit
from src.urgency import UrgencyAnalyzer

__all__ = [
    "BTN_IMPORTANT",
    "BTN_SCHEDULE",
    "BTN_SEARCH",
    "BTN_SUMMARY",
    "BTN_URGENT",
    "MENU_BUTTONS",
    "PENDING_IMPORTANT",
    "PENDING_SCHEDULE",
    "PENDING_SEARCH",
    "PENDING_SUMMARY",
    "PENDING_URGENT",
    "PersonalAssistant",
    "TaskOutcome",
    "is_menu_button",
    "peek_pending",
    "pop_pending",
    "set_pending",
]

logger = logging.getLogger(__name__)

#: Assignment statuses whose reminders must never reach the user.
CLOSED_STATUSES = frozenset({"done", "dismissed"})

# ---------------------------------------------------------------------------
# Reply keyboard labels
# ---------------------------------------------------------------------------

BTN_URGENT = "⚡ Urgent"
BTN_IMPORTANT = "⭐ Important"
BTN_SEARCH = "🔎 Search"
BTN_SUMMARY = "📝 Summary"
BTN_SCHEDULE = "📅 Schedule"

#: Button labels in display order, matching the reply keyboard rows.
MENU_BUTTONS: tuple[str, ...] = (
    BTN_URGENT,
    BTN_IMPORTANT,
    BTN_SEARCH,
    BTN_SUMMARY,
    BTN_SCHEDULE,
)

# Pending-action keys stored per user between two messages.
PENDING_URGENT = "urgent"
PENDING_IMPORTANT = "important"
PENDING_SEARCH = "search"
PENDING_SUMMARY = "recap"
PENDING_SCHEDULE = "schedule"

PENDING_KEY = "pending"

#: Accepted deadline shapes shown when parsing fails.
DEADLINE_HINTS = (
    "2026-12-04, 04/12/2026, 4 Dec 2026, tomorrow, tonight, "
    "in 3 hours, or Friday 5pm"
)

#: Maximum characters of user text stored in a task note.
NOTE_LIMIT = 500

#: Maximum length of a rendered search excerpt.
EXCERPT_LIMIT = 160

#: Reminder added this far before a distant deadline, in hours.
EARLY_REMINDER_HOURS = 24

#: Only add the early reminder when the deadline is beyond this many hours.
EARLY_REMINDER_THRESHOLD_HOURS = 25

#: Window used by the call rate limiter, in hours.
CALL_WINDOW_HOURS = 1

#: Appended to replies whenever a call could not be placed because the user has
#: no verified number. Kept as a constant so every path says the same thing.
CALL_PHONE_HINT = "Add & verify a number with /callme <phone> to get calls."

#: Upcoming window used by the recap, in days.
UPCOMING_DAYS = 7


# ---------------------------------------------------------------------------
# Pending-action bookkeeping
# ---------------------------------------------------------------------------


def is_menu_button(text: Any) -> bool:
    """Return whether ``text`` is exactly one of the five keyboard labels."""

    return isinstance(text, str) and text.strip() in MENU_BUTTONS


def set_pending(bot_data: Any, user_id: int, action: str) -> None:
    """Remember which button ``user_id`` pressed while awaiting its details."""

    try:
        store = bot_data.setdefault(PENDING_KEY, {})
        store[int(user_id)] = action
    except Exception:  # noqa: BLE001 - bookkeeping must never break a reply
        return


def pop_pending(bot_data: Any, user_id: int) -> str:
    """Return and clear the pending action for ``user_id``."""

    try:
        store = bot_data.get(PENDING_KEY) or {}
        return str(store.pop(int(user_id), "") or "")
    except Exception:  # noqa: BLE001 - defensive, see set_pending
        return ""


def peek_pending(bot_data: Any, user_id: int) -> str:
    """Return the pending action for ``user_id`` without clearing it."""

    try:
        store = bot_data.get(PENDING_KEY) or {}
        return str(store.get(int(user_id), "") or "")
    except Exception:  # noqa: BLE001 - defensive, see set_pending
        return ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utc(moment: datetime | None) -> datetime:
    """Return ``moment`` as an aware UTC datetime, defaulting to now."""

    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    """Return ``moment`` as a second-precision ISO-8601 UTC string."""

    return _utc(moment).isoformat(timespec="seconds")


def _excerpt(text: str, limit: int = EXCERPT_LIMIT) -> str:
    """Collapse whitespace in ``text`` and cap it at ``limit`` characters."""

    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(limit - 3, 0)].rstrip() + "..."


def _one_line(text: str, limit: int = 120) -> str:
    """Return a compact single line summary of ``text``."""

    return _excerpt(text, limit) or "(no text)"


def _priority_mark(priority: Any) -> str:
    """Return a short marker for a task priority value."""

    value = str(priority or "normal").lower()
    return {
        "critical": "[!!!]",
        "high": "[!!]",
        "normal": "[ ]",
        "low": "[.]",
    }.get(value, "[ ]")


def _due_label(row: dict[str, Any]) -> str:
    """Return a human readable due date for an assignment row."""

    raw = str(row.get("due_date") or "").strip()
    if not raw:
        return "no deadline"
    parsed = _parse_iso(raw)
    if parsed is None:
        return raw
    return parsed.astimezone(timezone.utc).strftime("%a %d %b %Y %H:%M UTC")


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO-8601 string into an aware UTC datetime, or ``None``."""

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return _utc(parsed)


def _media_marker(message: Message) -> str:
    """Return a ``[file: ...]`` marker for a media message, else ``""``."""

    if not getattr(message, "has_media", False):
        return ""
    name = (message.file_name or "").strip()
    kind = (message.media_type or "").strip() or "file"
    return f" [file: {name or kind}]"


def _looks_like_question(text: str) -> bool:
    """Return whether ``text`` reads as a question rather than a task."""

    clean = (text or "").strip().lower()
    if not clean:
        return False
    if clean.endswith("?"):
        return True
    first = clean.split()[0]
    return first in {"ask", "what", "when", "where", "who", "why", "how", "which"}


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskOutcome:
    """Result of storing and triaging one urgent or important task.

    Attributes:
        assignment_id: Identifier of the stored assignment.
        task: The assignment row after the priority update.
        verdict: Urgency verdict produced by the analyzer.
        call: Call result when escalation was attempted, else ``None``.
        call_state: Short reason describing the escalation decision.
        reminders: Reminder identifiers created for the task.
        reply: Ready-to-send text for the user.
    """

    assignment_id: int
    task: dict[str, Any]
    verdict: Any
    call: Any | None
    call_state: str
    reminders: list[int]
    reply: str

    def as_dict(self) -> dict[str, Any]:
        """Return the outcome as a plain mapping."""

        return {
            "assignment_id": self.assignment_id,
            "task": self.task,
            "verdict": self.verdict,
            "call": self.call,
            "call_state": self.call_state,
            "reminders": list(self.reminders),
            "reply": self.reply,
        }


# ---------------------------------------------------------------------------
# Assistant
# ---------------------------------------------------------------------------


class PersonalAssistant:
    """Decision logic for the private-chat assistant buttons.

    Args:
        settings: Runtime configuration (timezone, reminder lead, call rules).
        db: Shared SQLite storage.
        ingestor: Optional message ingestor; unused here but kept so the
            assistant is constructed the same way as the handler layer expects.
        search: Keyword search over stored messages.
        urgency: Urgency analyzer, possibly AI-backed.
        calls: Call escalator used for critical tasks.
        now: Optional fixed reference instant, mainly for tests.
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        ingestor: Any | None = None,
        search: MessageSearch | None = None,
        urgency: UrgencyAnalyzer | None = None,
        calls: CallEscalator | None = None,
        now: datetime | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.ingestor = ingestor
        self.search = search
        self.urgency = urgency if urgency is not None else UrgencyAnalyzer(settings)
        self.calls = calls if calls is not None else CallEscalator(settings)
        self.now = now

    # -- time --------------------------------------------------------------

    def _now(self, now: datetime | None = None) -> datetime:
        """Resolve the reference instant for one operation."""

        return _utc(now if now is not None else self.now)

    # -- urgent and important ---------------------------------------------

    def handle_urgent(
        self,
        user_id: int,
        text: str,
        username: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Store ``text`` as an urgent task and escalate when critical."""

        return self._triage(
            user_id,
            text,
            username=username,
            urgent_flag=True,
            important_flag=False,
            now=now,
        )

    def handle_important(
        self,
        user_id: int,
        text: str,
        username: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Store ``text`` as an important task without urgent escalation."""

        return self._triage(
            user_id,
            text,
            username=username,
            urgent_flag=False,
            important_flag=True,
            now=now,
        )

    def _triage(
        self,
        user_id: int,
        text: str,
        *,
        username: str,
        urgent_flag: bool,
        important_flag: bool,
        now: datetime | None,
    ) -> dict[str, Any]:
        """Shared urgent/important pipeline: parse, score, store, escalate."""

        reference = self._now(now)
        raw = " ".join(str(text or "").split())
        if not raw:
            return {
                "ok": False,
                "reply": (
                    "Please send the task text, for example:\n"
                    "submit lab report tomorrow 5pm"
                ),
            }

        deadline = self._parse_deadline(raw, reference)
        title = self._title(raw) or "Untitled task"

        verdict = self.urgency.analyze(
            title,
            raw,
            deadline,
            reference,
            urgent_flag=urgent_flag,
            important_flag=important_flag,
        )

        due_iso = _iso(deadline.due_at) if deadline is not None else None
        assignment_id = self.db.add_assignment(
            title,
            due_iso,
            owner_user_id=int(user_id),
            status="candidate",
        )
        self.db.update_assignment(
            assignment_id,
            priority=verdict.priority,
            urgency="urgent" if verdict.urgent else "normal",
            urgent=int(bool(verdict.urgent)),
            notes=raw[:NOTE_LIMIT],
        )

        due_at = deadline.due_at if deadline is not None else None
        reminders = self._schedule_reminders(assignment_id, int(user_id), due_at, reference)

        task = self.db.get_assignment(assignment_id) or {
            "id": assignment_id,
            "title": title,
            "due_date": due_iso,
            "priority": verdict.priority,
            "urgent": int(bool(verdict.urgent)),
        }

        call_result: Any | None = None
        call_state = "not needed"
        if verdict.should_call:
            call_result, call_state = self._escalate(task, verdict, int(user_id), reference)
        elif verdict.urgent:
            call_state = "disabled" if not self.calls.enabled() else "not critical"

        outcome = TaskOutcome(
            assignment_id=assignment_id,
            task=task,
            verdict=verdict,
            call=call_result,
            call_state=call_state,
            reminders=reminders,
            reply="",
        )
        reply = self._render_task_reply(
            outcome, deadline, urgents=urgent_flag, important=important_flag
        )
        payload = outcome.as_dict()
        payload["ok"] = True
        payload["reply"] = reply
        payload["deadline"] = deadline
        return payload

    def _escalate(
        self,
        task: dict[str, Any],
        verdict: Any,
        user_id: int,
        reference: datetime,
    ) -> tuple[Any | None, str]:
        """Call the task owner when their verified number and budget allow it.

        The destination is resolved per user (see :meth:`_resolve_phone`), so
        one person's number is never dialled for another person's task. A
        missing or unverified number, a full call budget and a dry-run
        configuration all skip the network but still leave an audit row in
        ``call_log`` so the once-per-task rule survives restarts.
        """

        resolution = self._resolve_phone(user_id)
        destination = resolution["phone"]

        if not self._dialing_configured():
            # No credentials: never touch the network, but keep the audit trail
            # and honour once-per-task just like a placed call.
            self._record_call_attempt(
                int(task.get("id") or 0),
                user_id,
                reference,
                status="dry_run",
                provider="dry-run",
            )
            return None, "disabled"

        if not destination:
            self._record_call_attempt(
                int(task.get("id") or 0),
                user_id,
                reference,
                status="no_phone",
                provider="",
            )
            return None, "no-phone"

        since = _iso(reference - timedelta(hours=CALL_WINDOW_HOURS))
        try:
            recent = int(self.db.count_recent_calls(user_id, since))
        except Exception:  # noqa: BLE001 - a broken counter must not block
            recent = 0
        if recent >= max(int(self.settings.call_rate_limit_per_hour or 0), 0):
            return None, "rate-limited"

        if self._budget_exhausted(user_id, reference):
            self._record_call_attempt(
                int(task.get("id") or 0),
                user_id,
                reference,
                status="budget_exceeded",
                provider="",
            )
            return None, "budget-exceeded"

        assignment_id = int(task.get("id") or 0)
        try:
            result = self._dial(destination).place_call(
                build_call_message(task, verdict), destination
            )
        except Exception:  # noqa: BLE001 - provider failures are reported, not raised
            self._record_call_attempt(
                assignment_id, user_id, reference, status="failed", provider="twilio"
            )
            return None, "failed"
        if getattr(result, "placed", False):
            self._record_call_attempt(
                assignment_id,
                user_id,
                reference,
                status="placed",
                provider=str(getattr(result, "provider", "") or "twilio"),
                call_sid=str(getattr(result, "call_sid", "") or ""),
            )
            return result, "placed"
        self._record_call_attempt(
            assignment_id,
            user_id,
            reference,
            status="failed",
            provider=str(getattr(result, "provider", "") or "twilio"),
        )
        return result, "failed"

    def _dialing_configured(self) -> bool:
        """Return whether Twilio credentials are present, ignoring the number.

        ``CallEscalator.enabled()`` also requires a global
        ``OWNER_PHONE_NUMBER``. Per-user calls only need the credentials; the
        destination comes from :meth:`_resolve_phone`.
        """

        return all(
            str(getattr(self.settings, name, "") or "").strip()
            for name in (
                "twilio_account_sid",
                "twilio_auth_token",
                "twilio_from_number",
            )
        )

    def _dial(self, destination: str) -> Any:
        """Return an escalator whose ``enabled()`` also accepts ``destination``.

        ``CallEscalator.enabled()`` requires ``settings.owner_phone_number``, a
        global value that no longer exists for per-user calls. A real escalator
        is therefore re-bound to a settings copy carrying the destination and
        sharing the same transport (so injected fakes are preserved). Any other
        object is used as-is: it is already a test double.
        """

        calls = self.calls
        if type(calls) is not CallEscalator:  # injected fake or subclass
            return calls
        if str(calls.settings.owner_phone_number or "").strip() == destination:
            return calls
        if not destination:
            return calls
        bound = replace(calls.settings, owner_phone_number=destination)
        return CallEscalator(bound, transport=calls.transport)

    def _resolve_phone(self, user_id: int) -> dict[str, Any]:
        """Resolve who should be dialled for ``user_id``.

        Returns:
            ``{"phone": str, "source": "user"|"legacy"|""}``. A verified
            per-user number always wins. When the user has no stored number the
            legacy global ``OWNER_PHONE_NUMBER`` is used so an existing install
            keeps working, and ``source`` is ``"legacy"`` so the reply can say
            so. An unverified number never yields a destination.
        """

        try:
            row = self.db.get_user_phone(int(user_id))
        except Exception:  # noqa: BLE001 - a broken read means no number
            row = None
        if row:
            phone = str(row.get("phone_e164") or "").strip()
            if phone and str(row.get("verified_at") or "").strip():
                return {"phone": phone, "source": "user"}
            return {"phone": "", "source": "unverified" if phone else ""}
        legacy = str(self.settings.owner_phone_number or "").strip()
        if legacy:
            return {"phone": legacy, "source": "legacy"}
        return {"phone": "", "source": ""}

    def _budget_exhausted(self, user_id: int, reference: datetime) -> bool:
        """Return whether ``user_id`` already used this month's call budget."""

        budget = max(int(self.settings.call_budget_monthly or 0), 0)
        if budget == 0:
            return True
        try:
            used = int(self.db.count_calls_month(user_id, reference.strftime("%Y-%m")))
        except Exception:  # noqa: BLE001 - an unreadable counter allows the call
            return False
        return used >= budget

    def _render_task_reply(
        self,
        outcome: TaskOutcome,
        deadline: ParsedDeadline | None,
        *,
        urgents: bool,
        important: bool,
    ) -> str:
        """Render the confirmation message for a triaged task."""

        verdict = outcome.verdict
        kind = "Urgent" if urgents else "Important"
        lines = [f"{kind} task saved (#{outcome.assignment_id})."]
        lines.append(f"Task: {outcome.task.get('title') or 'Untitled task'}")
        if deadline is not None:
            lines.append(f"Deadline: {deadline.label}")
        else:
            lines.append("Deadline: none found, so no reminder was scheduled.")
        lines.append(f"Priority: {verdict.priority} (score {verdict.score})")
        if getattr(verdict, "reason", ""):
            lines.append(f"Why: {verdict.reason}")
        if outcome.reminders:
            lines.append(f"Reminders scheduled: {len(outcome.reminders)}")
        lines.append(self._call_line(outcome))
        return "\n".join(lines)

    def _call_line(self, outcome: TaskOutcome) -> str:
        """Describe what happened with the escalation call."""

        state = outcome.call_state
        if state == "placed":
            sid = getattr(outcome.call, "call_sid", "") or ""
            resolution = self._resolve_phone(
                int(outcome.task.get("owner_user_id") or 0)
            )
            phone = resolution["phone"] or self.settings.owner_phone_number
            line = f"Call placed to {phone}."
            if resolution["source"] == "legacy":
                line += (
                    " That is the legacy global OWNER_PHONE_NUMBER; send"
                    " /callme <phone> to use your own number."
                )
            if sid:
                line += f" (sid {sid})"
            return line
        if state == "rate-limited":
            return (
                "Call skipped: hourly call limit reached "
                f"({self.settings.call_rate_limit_per_hour}/hour)."
            )
        if state == "disabled":
            return (
                "Call not placed: escalation is not configured. "
                "Set the TWILIO_* and OWNER_PHONE_NUMBER variables to enable it."
                f"\n{CALL_PHONE_HINT}"
            )
        if state == "no-phone":
            return f"Call not placed: no verified number on file.\n{CALL_PHONE_HINT}"
        if state == "budget-exceeded":
            return (
                "Call skipped: monthly call budget reached "
                f"({self.settings.call_budget_monthly}/month)."
            )
        if state == "failed":
            detail = getattr(outcome.call, "detail", "") or "provider error"
            return f"Call failed: {detail}"
        if state == "not critical":
            return "No call: this task is urgent but not critical."
        return "No call needed for this task."

    # -- deadline and reminders -------------------------------------------

    def _parse_deadline(
        self, text: str, reference: datetime
    ) -> ParsedDeadline | None:
        """Parse a deadline from ``text`` using the configured timezone."""

        try:
            return parse_deadline(
                text, reference, self.settings.default_timezone or "UTC"
            )
        except Exception:  # noqa: BLE001 - the parser is best effort
            return None

    def _title(self, text: str) -> str:
        """Return the task title with any deadline phrase removed."""

        try:
            cleaned = strip_deadline_phrase(text)
        except Exception:  # noqa: BLE001 - fall back to the raw text
            cleaned = ""
        cleaned = " ".join((cleaned or "").split())
        if cleaned:
            return cleaned[:200]
        return " ".join(str(text or "").split())[:200]

    def _schedule_reminders(
        self,
        assignment_id: int,
        user_id: int,
        due_at: datetime | None,
        reference: datetime,
    ) -> list[int]:
        """Create reminder rows for a deadline and return their identifiers.

        A lead-time reminder is always attempted when the deadline is still in
        the future, and a second reminder a day earlier is added for deadlines
        far enough away to make it useful. Reminders in the past are skipped so
        a user is never pinged about a deadline they just created retroactively.
        """

        if due_at is None:
            return []

        lead = timedelta(minutes=max(int(self.settings.reminder_lead_minutes or 0), 0))
        instants: list[datetime] = [due_at - lead]
        if due_at - reference > timedelta(hours=EARLY_REMINDER_THRESHOLD_HOURS):
            instants.append(due_at - timedelta(hours=EARLY_REMINDER_HOURS))

        created: list[int] = []
        seen: set[str] = set()
        for moment in instants:
            if moment <= reference:
                continue
            stamp = _iso(moment)
            if stamp in seen:
                continue
            seen.add(stamp)
            try:
                created.append(
                    self.db.add_reminder(assignment_id, user_id, stamp)
                )
            except Exception:  # noqa: BLE001 - one bad reminder must not abort
                continue
        return created

    # -- search ------------------------------------------------------------

    def handle_search(
        self, user_id: int, query: str, limit: int = 10, now: datetime | None = None
    ) -> dict[str, Any]:
        """Search stored messages and media, returning cited results."""

        clean = " ".join(str(query or "").split())
        if not clean:
            return {
                "ok": False,
                "hits": [],
                "lines": [],
                "reply": (
                    "Send what you are looking for, for example:\n"
                    "lab report photo, or exam schedule pdf"
                ),
            }

        hits: list[Any] = []
        chats = self._visible_chats(user_id)
        if self.search is not None:
            try:
                hits = list(
                    self.search.search(clean, chat_ids=chats, limit=max(int(limit), 1))
                )
            except Exception:  # noqa: BLE001 - search failures degrade to empty
                hits = []

        # One assistant instance serves every reader, so the zone and language
        # are resolved per call and passed down rather than stored on ``self``.
        tz_name = self._reader_tz(user_id)
        lang = self._reader_lang(user_id)

        lines: list[str] = []
        seen: set[tuple[int, int]] = set()
        for index, hit in enumerate(hits, start=1):
            message = getattr(hit, "message", None)
            if message is None:
                continue
            key = (int(getattr(message, "chat_id", 0)), int(getattr(message, "message_id", 0)))
            if key in seen:
                continue
            seen.add(key)
            lines.append(self._render_hit(index, message, tz_name=tz_name, lang=lang))

        for message in self._media_matches(clean, limit, chats):
            key = (int(message.chat_id), int(message.message_id))
            if key in seen:
                continue
            seen.add(key)
            lines.append(
                self._render_hit(len(lines) + 1, message, tz_name=tz_name, lang=lang)
            )

        if not lines:
            reply = f"No stored message or file matches \u201c{escape(clean)}\u201d."
            return {"ok": True, "hits": hits, "lines": [], "reply": reply}

        body = "\n\n".join(lines)
        reply = f"Matches for \u201c{escape(clean)}\u201d:\n\n{body}"
        return {"ok": True, "hits": hits, "lines": lines, "reply": reply}

    def _render_hit(
        self,
        index: int,
        message: Message,
        username: str = "",
        *,
        tz_name: str = "",
        lang: str = "en",
    ) -> str:
        """Render one search hit as an HTML line in the reader's own clock.

        The link is only resolvable for public groups, so the caller may pass
        the group's username; when it is omitted the stored username is looked
        up from the database before falling back to the members-only label.
        ``render_hit`` escapes the excerpt, because replies are sent as HTML.

        Args:
            index: 1-based rank in the result list.
            message: Stored message to render.
            username: Public username of the group, looked up when empty.
            tz_name: The reader's zone; the deployment default when empty.
            lang: ``"km"`` renders Khmer date names.
        """

        if not username:
            username = self._group_value(self.db.get_group_username, message.chat_id)
        return render_hit(
            index,
            message.chat_id,
            message.message_id,
            f"{_excerpt(message.text) or '(no text)'}{_media_marker(message)}",
            message.date,
            username=username,
            title=self._group_value(self.db.get_group_title, message.chat_id),
            tz_name=tz_name or self._default_tz(),
            lang=lang,
        )

    @staticmethod
    def _group_value(lookup: Any, chat_id: int) -> str:
        """Return ``lookup(chat_id)`` as text, tolerating a broken database."""

        try:
            raw = lookup(chat_id)
        except Exception:  # noqa: BLE001 - a label is never worth an exception
            return ""
        return raw.strip() if isinstance(raw, str) else ""

    def _default_tz(self) -> str:
        """Return the deployment-wide zone used when the reader has none."""

        return str(getattr(self.settings, "default_timezone", "UTC") or "UTC")

    def _reader_tz(self, user_id: int) -> str:
        """Return the zone search results are rendered in for ``user_id``.

        ``handle_search`` always serves one reader's own private archive, so
        their stored profile is the right clock; ``default_timezone`` covers a
        user who never set one.
        """

        getter = getattr(self.db, "get_user", None)
        if not callable(getter):
            return self._default_tz()
        try:
            row = getter(user_id)
        except Exception:  # noqa: BLE001 - fall back to the deployment default
            return self._default_tz()
        stored = str((row or {}).get("timezone") or "").strip()
        return stored or self._default_tz()

    def _reader_lang(self, user_id: int) -> str:
        """Return ``km`` or ``en`` for the reader's own results."""

        try:
            return secretary.effective_language(self.db, user_id, "", self.settings)
        except Exception:  # noqa: BLE001 - English is a safe default
            return "en"

    def _media_matches(
        self, query: str, limit: int, chats: Iterable[int]
    ) -> list[Message]:
        """Return matching media messages from the chats visible to the reader."""

        tokens = set(tokenize(query))
        if not tokens:
            return []
        try:
            candidates = self.db.list_messages_for_chats(
                list(chats), media_only=True
            )
        except Exception:  # noqa: BLE001 - media search is an optional extra
            return []

        matches: list[Message] = []
        for message in candidates:
            haystack = " ".join(
                [
                    str(message.file_name or ""),
                    str(message.media_type or ""),
                    str(message.mime_type or ""),
                    str(message.text or ""),
                ]
            )
            if tokens & set(tokenize(haystack)):
                matches.append(message)
        matches.sort(key=lambda item: str(item.date or ""), reverse=True)
        return matches[: max(int(limit), 1)]

    def _visible_chats(self, user_id: int) -> list[int]:
        """Return the chat ids ``user_id`` may read in a private chat.

        Private-chat search must never span every authorized group: a reader
        gets their own private archive plus the groups in which they have
        themselves posted. See :func:`~src.message_search.visible_chat_ids`.
        """

        return visible_chat_ids(self.db, user_id)

    # -- recap -------------------------------------------------------------

    def recap(
        self, user_id: int, hours: int | None = None, now: datetime | None = None
    ) -> dict[str, Any]:
        """Summarize the recent window and the tasks still open."""

        reference = self._now(now)
        window = int(hours if hours is not None else (self.settings.recap_hours or 24))
        window = max(window, 1)
        since = reference - timedelta(hours=window)

        try:
            messages = self.db.list_messages_for_chats([int(user_id)], since=_iso(since))
        except Exception:  # noqa: BLE001 - an empty recap is still valid
            messages = []

        try:
            tasks = self.db.list_tasks(user_id=int(user_id))
        except Exception:  # noqa: BLE001 - see above
            tasks = []

        upcoming_limit = reference + timedelta(days=UPCOMING_DAYS)
        upcoming: list[dict[str, Any]] = []
        for task in tasks:
            due = _parse_iso(task.get("due_date"))
            if due is not None and since <= due <= upcoming_limit:
                upcoming.append(task)
        upcoming.sort(key=lambda row: str(row.get("due_date") or ""))

        lines = [f"Recap of the last {window}h."]
        lines.append(f"Messages: {len(messages)}")
        if messages:
            for message in messages[-5:]:
                lines.append(f"- {_one_line(message.text)}{_media_marker(message)}")
        else:
            lines.append("- Nothing new was stored in this window.")

        lines.append("")
        if tasks:
            lines.append(f"Open tasks: {len(tasks)}")
            for task in tasks[:5]:
                lines.append(
                    f"- {_priority_mark(task.get('priority'))} "
                    f"{task.get('title') or 'Untitled'} ({_due_label(task)})"
                )
        else:
            lines.append("Open tasks: none")

        if upcoming:
            lines.append("")
            lines.append(f"Due in the next {UPCOMING_DAYS} days:")
            for task in upcoming[:5]:
                lines.append(
                    f"- {task.get('title') or 'Untitled'} on {_due_label(task)}"
                )
        elif not tasks:
            lines.append("")
            lines.append("Nothing is scheduled. Use 📅 Schedule to add a deadline.")

        try:
            self.db.set_user_recap(int(user_id), _iso(reference))
        except Exception:  # noqa: BLE001 - the timestamp is informational only
            pass

        return {
            "ok": True,
            "messages": messages,
            "tasks": tasks,
            "upcoming": upcoming,
            "reply": "\n".join(lines),
        }

    # -- scheduling --------------------------------------------------------

    def schedule(
        self, user_id: int, text: str, now: datetime | None = None
    ) -> dict[str, Any]:
        """Create a task from text containing a deadline."""

        reference = self._now(now)
        raw = " ".join(str(text or "").split())
        if not raw:
            return {
                "ok": False,
                "reply": (
                    "Send the task with a date, for example:\n"
                    f"lab report 4 Dec 2026 17:00\nAccepted formats: {DEADLINE_HINTS}"
                ),
            }

        deadline = self._parse_deadline(raw, reference)
        if deadline is None:
            return {
                "ok": False,
                "reply": (
                    "I could not find a date in that message. "
                    f"Accepted formats: {DEADLINE_HINTS}."
                ),
            }

        title = self._title(raw) or "Untitled task"
        assignment_id = self.db.add_assignment(
            title,
            _iso(deadline.due_at),
            owner_user_id=int(user_id),
            status="candidate",
        )
        reminders = self._schedule_reminders(
            assignment_id, int(user_id), deadline.due_at, reference
        )

        lines = [f"Scheduled #{assignment_id}: {title}"]
        lines.append(f"Deadline: {deadline.label}")
        if reminders:
            lead = int(self.settings.reminder_lead_minutes or 0)
            lines.append(f"Reminders: {len(reminders)} (first {lead} min before)")
        else:
            lines.append("Reminders: none (the deadline is too close).")
        return {
            "ok": True,
            "assignment_id": assignment_id,
            "task": self.db.get_assignment(assignment_id),
            "deadline": deadline,
            "reminders": reminders,
            "reply": "\n".join(lines),
        }

    def list_schedule(
        self, user_id: int, include_done: bool = False, now: datetime | None = None
    ) -> dict[str, Any]:
        """List the user's tasks ordered by urgency and due date."""

        try:
            tasks = self.db.list_tasks(
                user_id=int(user_id), include_done=include_done
            )
        except Exception:  # noqa: BLE001 - fall back to an empty list
            tasks = []

        if not tasks:
            return {
                "ok": True,
                "tasks": [],
                "reply": "No tasks scheduled. Use 📅 Schedule to add a deadline.",
            }

        lines = [f"Tasks ({len(tasks)}):"]
        for task in tasks:
            lines.append(
                f"- {_priority_mark(task.get('priority'))} "
                f"#{task.get('id')} {task.get('title') or 'Untitled'} "
                f"({_due_label(task)}) [{task.get('status') or 'candidate'}]"
            )
        return {"ok": True, "tasks": tasks, "reply": "\n".join(lines)}

    def complete_task(self, user_id: int, task_id: int) -> dict[str, Any]:
        """Mark one of the user's tasks as done."""

        try:
            row = self.db.get_assignment(int(task_id))
        except Exception:  # noqa: BLE001 - a bad id is reported, never raised
            row = None
        if row is None or int(row.get("owner_user_id") or 0) != int(user_id):
            return {"ok": False, "reply": f"No task #{task_id} belongs to you."}
        self.db.update_assignment(int(task_id), status="done")
        try:
            self.db.cancel_pending_reminders(int(task_id))
        except Exception:  # noqa: BLE001 - the task is done even if cleanup fails
            logger.exception("Could not cancel reminders for task #%s", task_id)
        return {"ok": True, "reply": f"Task #{task_id} marked done."}

    # -- reminder loop -----------------------------------------------------

    def tick(
        self, now: datetime | None = None, mark: bool = True
    ) -> list[dict[str, Any]]:
        """Return notifications for every reminder that has come due.

        Reminders of tasks that are already ``done`` or ``dismissed`` are
        retired without being delivered: closing a task must never produce
        another ping. An urgent task that has not been called about yet
        triggers at most one escalation call, subject to the hourly limit.

        Args:
            now: Optional reference instant, mainly for tests.
            mark: When ``True`` (the default) every delivered reminder is
                flagged sent immediately, so a repeated tick never sends the
                same notification twice. When ``False`` nothing is flagged and
                the caller must later report successes through
                :meth:`mark_delivered`; that keeps a failed Telegram send
                retryable.

        Returns:
            One notification mapping per deliverable reminder.
        """

        reference = self._now(now)
        try:
            rows = self.db.list_due_reminders(_iso(reference))
        except Exception:  # noqa: BLE001 - a broken read means nothing is due
            return []

        call_used: set[int] = set()
        notifications: list[dict[str, Any]] = []
        for row in rows or []:
            try:
                reminder_id = int(row.get("id") or 0)
                user_id = int(row.get("user_id") or 0)
                assignment_id = int(row.get("assignment_id") or 0)
            except (TypeError, ValueError):
                continue
            if not reminder_id or not user_id:
                continue

            if str(row.get("status") or "") in CLOSED_STATUSES:
                self._retire_reminder(reminder_id)
                continue

            if mark:
                try:
                    self.db.mark_reminder_sent(reminder_id)
                except Exception:  # noqa: BLE001 - retried on the next tick
                    continue

            title = str(row.get("title") or "").strip() or "Untitled task"
            lines = [f"Reminder: {title}"]
            if row.get("due_date"):
                lines.append(f"Due {_due_label(row)}")
            if str(row.get("priority") or "") in {"critical", "high"}:
                lines.append(f"Priority: {row.get('priority')}")

            notifications.append(
                {
                    "reminder_id": reminder_id,
                    "assignment_id": assignment_id,
                    "user_id": user_id,
                    "chat_id": user_id,
                    "text": "\n".join(lines),
                    "priority": str(row.get("priority") or "normal"),
                }
            )

            if assignment_id and assignment_id not in call_used:
                self._tick_call(assignment_id, user_id, reference, call_used)

        return notifications

    def _retire_reminder(self, reminder_id: int) -> None:
        """Flag a reminder as no longer deliverable, logging any failure."""

        try:
            self.db.mark_reminder_sent(reminder_id)
        except Exception:  # noqa: BLE001 - retried on the next tick
            logger.exception("Could not retire reminder #%s", reminder_id)

    def mark_delivered(self, reminder_ids: list[int]) -> int:
        """Flag the reminders a caller really delivered and return the count.

        Used together with ``tick(mark=False)`` so a failed send leaves the
        reminder due for the next tick instead of dropping it silently.

        Args:
            reminder_ids: Identifiers of reminders that reached Telegram.

        Returns:
            How many rows were newly flagged as sent.
        """

        marked = 0
        for raw in reminder_ids or []:
            try:
                reminder_id = int(raw)
            except (TypeError, ValueError):
                continue
            if reminder_id <= 0:
                continue
            try:
                if self.db.mark_reminder_sent(reminder_id):
                    marked += 1
            except Exception:  # noqa: BLE001 - the caller still gets its count
                logger.exception("Could not mark reminder #%s as sent", reminder_id)
        return marked

    def _tick_call(
        self,
        assignment_id: int,
        user_id: int,
        reference: datetime,
        call_used: set[int],
    ) -> None:
        """Escalate one due task by phone when it is still uncalled."""

        if not self._dialing_configured():
            return
        try:
            task = self.db.get_assignment(assignment_id)
        except Exception:  # noqa: BLE001 - skip this task, keep ticking
            return
        if not task or int(task.get("call_placed") or 0):
            return
        if not int(task.get("urgent") or 0):
            return

        destination = self._resolve_phone(user_id)["phone"]
        if not destination:
            # Remember the decision so the same phone-less task is not retried
            # on every tick; the row also documents why no call happened.
            if self._record_call_attempt(
                assignment_id, user_id, reference, status="no_phone", provider=""
            ):
                call_used.add(assignment_id)
            return

        since = _iso(reference - timedelta(hours=CALL_WINDOW_HOURS))
        try:
            recent = int(self.db.count_recent_calls(user_id, since))
        except Exception:  # noqa: BLE001 - treat as no recent calls
            recent = 0
        if recent >= max(int(self.settings.call_rate_limit_per_hour or 0), 0):
            return

        if self._budget_exhausted(user_id, reference):
            if self._record_call_attempt(
                assignment_id,
                user_id,
                reference,
                status="budget_exceeded",
                provider="",
            ):
                call_used.add(assignment_id)
            return

        try:
            result = self._dial(destination).place_call(
                build_call_message(task), destination
            )
        except Exception:  # noqa: BLE001 - a failed call must not stop reminders
            logger.exception("Call escalation for assignment #%s failed", assignment_id)
            self._record_call_attempt(
                assignment_id, user_id, reference, status="failed", provider="twilio"
            )
            return

        status = "placed" if getattr(result, "placed", False) else "failed"
        if str(getattr(result, "provider", "") or "") == "dry-run":
            status = "dry_run"
        if status in {"placed", "dry_run"}:
            call_used.add(assignment_id)
        self._record_call_attempt(
            assignment_id,
            user_id,
            reference,
            status=status,
            provider=str(getattr(result, "provider", "") or "twilio"),
            call_sid=str(getattr(result, "call_sid", "") or ""),
        )
        if status == "dry_run":
            # A simulated call never reaches the phone, but the attempt is still
            # recorded on the assignment so the once-per-task rule survives a
            # restart rather than re-trying the same dry-run on every tick.
            try:
                self.db.record_call_attempt(assignment_id, _iso(reference))
            except Exception:  # noqa: BLE001 - reminders must keep flowing
                logger.exception(
                    "Could not record the call attempt for assignment #%s",
                    assignment_id,
                )

    def _record_call_attempt(
        self,
        assignment_id: int,
        user_id: int,
        reference: datetime,
        status: str = "placed",
        provider: str = "",
        call_sid: str = "",
    ) -> bool:
        """Log a call attempt in ``call_log`` and flag the assignment as called.

        Args:
            assignment_id: Task the attempt belongs to.
            user_id: Owner whose number was (or was not) dialled.
            reference: Instant the decision was made.
            status: ``placed``, ``failed``, ``dry_run``, ``budget_exceeded`` or
                ``no_phone``.
            provider: Transport name, ``dry-run`` or empty.
            call_sid: Provider call identifier when one was returned.

        Returns:
            ``True`` when the attempt was newly logged. A duplicate insert for
            the same assignment is ignored by the unique index and returns
            ``False``; storage failures are logged and also return ``False``
            so reminders keep flowing.
        """

        logged = False
        try:
            logged = bool(
                self.db.record_call(
                    assignment_id,
                    user_id,
                    provider,
                    call_sid,
                    status,
                    created_at=_iso(reference),
                )
            )
        except IntegrityError:
            # Another attempt won the race for this assignment: keep its row.
            logged = False
        except Exception:  # noqa: BLE001 - reminders must keep flowing
            logger.exception(
                "Could not log the call attempt for assignment #%s",
                assignment_id,
            )

        if status == "placed":
            try:
                self.db.record_call_attempt(assignment_id, _iso(reference))
            except Exception:  # noqa: BLE001 - bookkeeping is best effort
                logger.exception(
                    "Could not record the call attempt for assignment #%s",
                    assignment_id,
                )
        return logged

    # -- dispatch ----------------------------------------------------------

    def dispatch(
        self,
        user_id: int,
        action: str,
        text: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run ``action`` for ``user_id`` and always return a reply mapping."""

        try:
            if action == PENDING_URGENT:
                return self.handle_urgent(user_id, text, now=now)
            if action == PENDING_IMPORTANT:
                return self.handle_important(user_id, text, now=now)
            if action == PENDING_SEARCH:
                return self.handle_search(user_id, text, now=now)
            if action == PENDING_SUMMARY:
                return self.recap(user_id, now=now)
            if action == PENDING_SCHEDULE:
                return self.schedule(user_id, text, now=now)
        except Exception:  # noqa: BLE001 - a reply is better than a crash
            return {
                "ok": False,
                "reply": "Something went wrong while handling that. Please try again.",
            }
        return {
            "ok": False,
            "reply": (
                "Use one of the buttons: "
                + ", ".join(MENU_BUTTONS)
                + "."
            ),
        }

    def hint(self) -> str:
        """Return the short help text shown for unrecognized messages."""

        return (
            "Use the buttons above the input bar:\n"
            f"{BTN_URGENT} - save a task and escalate critical ones by phone\n"
            f"{BTN_IMPORTANT} - save a task that matters but is not on fire\n"
            f"{BTN_SEARCH} - find a message, photo or file without scrolling\n"
            f"{BTN_SUMMARY} - recap the recent window and open tasks\n"
            f"{BTN_SCHEDULE} - add a deadline and get reminders\n\n"
            "/today, /week and /month - digest the conversation with "
            "counts, people and sources\n\n"
            f"Deadlines look like: {DEADLINE_HINTS}"
        )


def summarize_messages(messages: Iterable[Message], limit: int = 5) -> list[str]:
    """Return short one-line summaries of the last ``limit`` messages."""

    items = [message for message in messages if str(message.text or "").strip()]
    return [_one_line(message.text) for message in items[-max(limit, 0) :]]
