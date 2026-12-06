"""Assignment deadline detection, task tracking, and reminder scheduling
(SCRUM-49, SCRUM-50, SCRUM-51, SCRUM-52).

This module turns raw class-group messages into tracked assignment candidates,
lets students and admins confirm/complete/reschedule tasks, and computes and
dispatches deadline reminders using the ``assignments`` and ``reminders``
tables in :class:`~src.config.Database`.

Everything here is offline-safe and deterministic: no network calls are made,
and timezones fall back cleanly to UTC if an unknown timezone name is supplied.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone, tzinfo
from typing import Any, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.config import Database, Settings
from src.deadline_parser import strip_deadline_phrase
from src.models import Message

__all__ = [
    "AssignmentManager",
    "DeadlineCandidate",
    "ReminderScheduler",
    "VALID_STATUSES",
    "can_manage_task",
    "detect_candidate_deadlines",
    "parse_due_date",
]

logger = logging.getLogger(__name__)

VALID_STATUSES = frozenset({"candidate", "confirmed", "done", "dismissed"})

_DEADLINE_KEYWORDS_RE = re.compile(
    r"\b("
    r"deadline|due|submit|submission|assignment|homework|hw|project|lab|"
    r"report|essay|presentation|quiz|exam|midterm|final|task"
    r")\b",
    re.IGNORECASE,
)

_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_DAY_MONTH_RE = re.compile(
    r"\b(\d{1,2})\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)(?:,?\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)\s+(\d{1,2})(?:,?\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_RELATIVE_DAY_RE = re.compile(
    r"\b(today|tomorrow|(?:next\s+)?(?:mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|"
    r"thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?))\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(
    r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.IGNORECASE,
)

_DEFAULT_DUE_TIME = time(23, 59)
_TITLE_LIMIT = 120


def _as_id(value: Any) -> int | None:
    """Coerce a Telegram id to ``int``, returning ``None`` for anything else."""

    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def can_manage_task(
    row: dict[str, Any] | None,
    actor_id: int | None,
    chat_id: int | None = None,
    *,
    admin_user_ids: Sequence[int] = (),
) -> bool:
    """Return whether ``actor_id`` may confirm/manage the assignment ``row``.

    Without an actor (internal jobs, scripts, and legacy callers) the check is
    permissive, which is the historical behaviour. With an actor supplied, the
    actor must be the task owner, a configured admin, or the task must carry no
    ``source_chat_id`` (a personal/manual task). Merely sharing a group is not
    enough: group tasks belong to the user recorded on them.

    ``chat_id`` identifies the chat the actor is acting in. Every Telegram
    handler passes it, which is what closes the IDOR. An unscoped caller
    (``chat_id=None``) is trusted in-process code with no request context, so
    it keeps the permissive path that predates this check.
    """

    if actor_id is None:
        return True
    if not row:
        return False

    actor = _as_id(actor_id)
    if actor is None:
        return True

    for admin in admin_user_ids or ():
        if _as_id(admin) == actor:
            return True

    owner = _as_id(row.get("owner_user_id"))
    if owner is not None and owner == actor:
        return True

    if _as_id(row.get("source_chat_id")) is None:
        return True

    return chat_id is None


@dataclass(frozen=True)
class DeadlineCandidate:
    """A candidate assignment extracted from a Telegram message."""

    title: str
    due_date: str
    source_chat_id: int
    source_message_id: int
    owner_user_id: int | None = None


def _resolve_tz(tz_name: str) -> tzinfo:
    """Return a ``ZoneInfo`` for ``tz_name``, falling back to UTC."""

    name = (tz_name or "").strip()
    if not name or name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _parse_iso_moment(value: str, fallback_tz: tzinfo = timezone.utc) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware ``datetime``."""

    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=fallback_tz)
    return parsed


def _extract_time(text: str) -> time | None:
    """Extract an explicit clock time like ``17:00`` or ``5:30 PM`` if present."""

    for match in _TIME_RE.finditer(text or ""):
        hour = int(match.group(1))
        minute_raw = match.group(2)
        meridiem = (match.group(3) or "").lower()
        # Require either minutes or AM/PM so standalone day numbers aren't misread.
        if minute_raw is None and not meridiem:
            continue
        minute = int(minute_raw) if minute_raw is not None else 0
        if minute < 0 or minute > 59:
            continue
        if meridiem:
            if hour < 1 or hour > 12:
                continue
            if meridiem == "pm" and hour != 12:
                hour += 12
            elif meridiem == "am" and hour == 12:
                hour = 0
        elif hour < 0 or hour > 23:
            continue
        return time(hour, minute)
    return None


def _safe_date(year: int, month: int, day: int) -> datetime | None:
    """Construct a naive midnight ``datetime`` or return ``None`` if invalid."""

    try:
        return datetime(year, month, day)
    except ValueError:
        return None


def parse_due_date(
    text: str,
    *,
    reference: datetime | None = None,
    tz_name: str = "UTC",
) -> str | None:
    """Parse a due-date expression from ``text`` into a UTC ISO-8601 string.

    Supports ISO dates (``2026-12-05``), ``DD/MM[/YYYY]``, month names
    (``Dec 5``, ``5 December 2026``), and relative phrases (``today``,
    ``tomorrow``, ``Friday``, ``next Friday``). A bare weekday resolves to its
    next occurrence strictly after the reference day. An explicit time like ``17:00`` or
    ``5:30 PM`` is honored; otherwise ``23:59`` in ``tz_name`` is assumed.
    """

    raw = (text or "").strip()
    if not raw:
        return None

    tz = _resolve_tz(tz_name)
    ref_local = (reference or datetime.now(timezone.utc)).astimezone(tz)

    # Full ISO timestamp already supplied.
    iso_full = _parse_iso_moment(raw, fallback_tz=tz)
    if iso_full is not None and ("T" in raw or " " in raw or len(raw) > 10):
        return iso_full.astimezone(timezone.utc).isoformat(timespec="seconds")

    target_date: datetime | None = None

    iso_match = _ISO_DATE_RE.search(raw)
    if iso_match:
        target_date = _safe_date(
            int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
        )

    if target_date is None:
        dm_match = _DAY_MONTH_RE.search(raw)
        if dm_match:
            day = int(dm_match.group(1))
            month = _MONTHS[dm_match.group(2).lower()]
            year = int(dm_match.group(3)) if dm_match.group(3) else ref_local.year
            target_date = _safe_date(year, month, day)
            if target_date is not None and dm_match.group(3) is None:
                if target_date.date() < ref_local.date():
                    target_date = _safe_date(year + 1, month, day)

    if target_date is None:
        md_match = _MONTH_DAY_RE.search(raw)
        if md_match:
            month = _MONTHS[md_match.group(1).lower()]
            day = int(md_match.group(2))
            year = int(md_match.group(3)) if md_match.group(3) else ref_local.year
            target_date = _safe_date(year, month, day)
            if target_date is not None and md_match.group(3) is None:
                if target_date.date() < ref_local.date():
                    target_date = _safe_date(year + 1, month, day)

    if target_date is None:
        slash_match = _SLASH_DATE_RE.search(raw)
        if slash_match:
            first = int(slash_match.group(1))
            second = int(slash_match.group(2))
            year_raw = slash_match.group(3)
            year = ref_local.year
            if year_raw is not None:
                year = int(year_raw)
                if year < 100:
                    year += 2000
            # Prefer DD/MM (standard in Cambodia/universities), fall back to MM/DD.
            target_date = _safe_date(year, second, first)
            if target_date is None:
                target_date = _safe_date(year, first, second)
            if target_date is not None and year_raw is None:
                if target_date.date() < ref_local.date():
                    next_candidate = _safe_date(year + 1, target_date.month, target_date.day)
                    if next_candidate is not None:
                        target_date = next_candidate

    if target_date is None:
        rel_match = _RELATIVE_DAY_RE.search(raw)
        if rel_match:
            phrase = rel_match.group(1).lower()
            base_date = ref_local.date()
            if phrase == "today":
                target_date = datetime.combine(base_date, time.min)
            elif phrase == "tomorrow":
                target_date = datetime.combine(base_date + timedelta(days=1), time.min)
            else:
                weekday_name = phrase.split()[-1]
                target_wd = _WEEKDAYS[weekday_name]
                days_ahead = (target_wd - base_date.weekday()) % 7
                if days_ahead == 0:
                    days_ahead = 7
                target_date = datetime.combine(
                    base_date + timedelta(days=days_ahead), time.min
                )

    if target_date is None:
        return None

    due_clock = _extract_time(raw) or _DEFAULT_DUE_TIME
    local_dt = datetime.combine(target_date.date(), due_clock, tzinfo=tz)
    return local_dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _clean_title(text: str) -> str:
    """Produce a concise single-line title from a message body."""

    first_line = " ".join((text or "").strip().splitlines()[0].split())
    if len(first_line) <= _TITLE_LIMIT:
        return first_line
    return first_line[: _TITLE_LIMIT - 3].rstrip() + "..."


def detect_candidate_deadlines(
    message: Message, *, tz_name: str = "UTC"
) -> list[DeadlineCandidate]:
    """Detect candidate assignment deadlines in a single :class:`Message` (SCRUM-50).

    Returns an empty list when the message has no deadline/assignment keyword
    or no parseable date expression.
    """

    text = (message.text or "").strip()
    if not text or not _DEADLINE_KEYWORDS_RE.search(text):
        return []

    tz = _resolve_tz(tz_name)
    ref = _parse_iso_moment(message.date, fallback_tz=tz) or datetime.now(timezone.utc)
    due_iso = parse_due_date(text, reference=ref, tz_name=tz_name)
    if due_iso is None:
        return []

    title = _clean_title(text)
    if not title:
        return []

    owner = message.user_id if message.user_id else None
    return [
        DeadlineCandidate(
            title=title,
            due_date=due_iso,
            source_chat_id=message.chat_id,
            source_message_id=message.message_id,
            owner_user_id=owner,
        )
    ]


# ---------------------------------------------------------------------------
# Reminder Scheduler (SCRUM-52)
# ---------------------------------------------------------------------------


class ReminderScheduler:
    """Schedule, configure, and collect deadline reminders (SCRUM-52)."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def get_user_lead_minutes(self, user_id: int) -> int:
        """Return the reminder lead time (in minutes) for ``user_id``."""

        user = self.db.get_user(int(user_id))
        if user is not None:
            try:
                return max(int(user["alert_lead_minutes"]), 0)
            except (KeyError, TypeError, ValueError):
                pass
        return max(int(self.settings.reminder_lead_minutes), 0)

    def set_user_lead_minutes(
        self, user_id: int, lead_minutes: int, username: str = ""
    ) -> tuple[bool, str]:
        """Persist a user's preferred reminder lead time in minutes."""

        if lead_minutes < 0 or lead_minutes > 10080:
            return False, "Lead time must be between 0 and 10080 minutes (7 days)."
        existing = self.db.get_user(int(user_id))
        resolved_username = username or (
            str(existing.get("username", "")) if existing else ""
        )
        resolved_tz = (
            str(existing.get("timezone", "")) if existing else ""
        ) or self.settings.default_timezone
        self.db.upsert_user(
            int(user_id),
            username=resolved_username,
            timezone=resolved_tz,
            alert_lead_minutes=int(lead_minutes),
        )
        return True, f"Reminder lead time set to {int(lead_minutes)} minute(s) before due date."

    @staticmethod
    def compute_remind_at(due_date_iso: str, lead_minutes: int) -> str | None:
        """Compute the UTC ISO-8601 ``remind_at`` timestamp."""

        due_dt = _parse_iso_moment(due_date_iso)
        if due_dt is None:
            return None
        remind_dt = due_dt.astimezone(timezone.utc) - timedelta(minutes=max(int(lead_minutes), 0))
        return remind_dt.isoformat(timespec="seconds")

    def schedule_reminder(
        self,
        assignment_id: int,
        user_id: int,
        lead_minutes: int | None = None,
        actor_id: int | None = None,
        chat_id: int | None = None,
    ) -> tuple[int | None, str]:
        """Schedule a reminder for ``assignment_id`` and ``user_id``.

        Avoids creating duplicate unsent reminders for the same
        ``(assignment_id, user_id)`` pair. When ``actor_id`` is supplied it must
        be allowed to manage the task (owner, admin, same chat, or an unscoped
        task); without an actor the historical permissive behaviour holds.
        """

        assignment = self.db.get_assignment(int(assignment_id))
        if assignment is None:
            return None, f"Assignment #{assignment_id} not found."
        if actor_id is not None and not can_manage_task(
            assignment,
            actor_id,
            chat_id,
            admin_user_ids=getattr(self.settings, "admin_user_ids", ()),
        ):
            return None, f"You don't have access to task #{assignment_id}."
        if assignment.get("status") in {"done", "dismissed"}:
            return None, f"Assignment #{assignment_id} is already {assignment.get('status')}."
        due_date = assignment.get("due_date") or ""
        if not due_date:
            return None, f"Assignment #{assignment_id} has no due date."

        lead = (
            max(int(lead_minutes), 0)
            if lead_minutes is not None
            else self.get_user_lead_minutes(int(user_id))
        )
        remind_at = self.compute_remind_at(str(due_date), lead)
        if remind_at is None:
            return None, f"Assignment #{assignment_id} has an invalid due date."

        for existing in self.db.list_reminders(user_id=int(user_id)):
            if (
                int(existing["assignment_id"]) == int(assignment_id)
                and int(existing["sent"]) == 0
                and str(existing["remind_at"]) == remind_at
            ):
                return int(existing["id"]), (
                    f"Reminder #{existing['id']} is already scheduled for {remind_at}."
                )

        reminder_id = self.db.add_reminder(
            int(assignment_id), int(user_id), remind_at, sent=0
        )
        return reminder_id, (
            f"Reminder #{reminder_id} scheduled for {remind_at} "
            f"({lead} min before due date)."
        )

    def collect_due_reminders(
        self, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Find due unsent reminders, mark them sent, and return delivery payloads."""

        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_iso = now_dt.isoformat(timespec="seconds")
        due_rows = self.db.list_due_reminders(now_iso)

        deliveries: list[dict[str, Any]] = []
        for row in due_rows:
            reminder_id = int(row["id"])
            assignment = self.db.get_assignment(int(row["assignment_id"]))
            if not self.db.mark_reminder_sent(reminder_id):
                continue
            if assignment is None or assignment.get("status") in {"done", "dismissed"}:
                continue
            deliveries.append(
                {
                    "reminder_id": reminder_id,
                    "assignment_id": int(row["assignment_id"]),
                    "user_id": int(row["user_id"]),
                    "remind_at": row["remind_at"],
                    "title": assignment.get("title", ""),
                    "due_date": assignment.get("due_date", ""),
                    "source_chat_id": assignment.get("source_chat_id"),
                    "source_message_id": assignment.get("source_message_id"),
                }
            )
        return deliveries

    async def dispatch_due_reminders(
        self, bot: Any, now: datetime | None = None
    ) -> int:
        """Send all due reminders through ``bot.send_message``."""

        deliveries = self.collect_due_reminders(now=now)
        sent_count = 0
        for item in deliveries:
            text = (
                f"Reminder: {item['title']}\n"
                f"Due: {item['due_date']} (Assignment #{item['assignment_id']})"
            )
            try:
                await bot.send_message(chat_id=item["user_id"], text=text)
                sent_count += 1
            except Exception:
                logger.debug(
                    "Could not deliver reminder %s to user %s",
                    item["reminder_id"],
                    item["user_id"],
                )
        return sent_count


# ---------------------------------------------------------------------------
# Assignment Manager (SCRUM-49, SCRUM-50, SCRUM-51)
# ---------------------------------------------------------------------------


class AssignmentManager:
    """Manage detected and manual assignments plus their reminders."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        scheduler: ReminderScheduler | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.scheduler = scheduler or ReminderScheduler(db, settings)

    def _source_exists(self, chat_id: int, message_id: int) -> bool:
        """Return whether an assignment from ``(chat_id, message_id)`` already exists."""

        rows = self.db.query(
            "SELECT 1 FROM assignments "
            "WHERE source_chat_id = ? AND source_message_id = ? LIMIT 1",
            (int(chat_id), int(message_id)),
        )
        return bool(rows)

    def detect_from_message(self, message: Message) -> list[dict[str, Any]]:
        """Detect and store candidate deadlines from ``message`` (idempotent)."""

        if not self.db.is_group_authorized(message.chat_id):
            return []
        if self._source_exists(message.chat_id, message.message_id):
            return []

        candidates = detect_candidate_deadlines(
            message, tz_name=self.settings.default_timezone
        )
        created: list[dict[str, Any]] = []
        for candidate in candidates:
            assignment_id = self.db.add_assignment(
                title=candidate.title,
                due_date=candidate.due_date,
                source_chat_id=candidate.source_chat_id,
                source_message_id=candidate.source_message_id,
                owner_user_id=candidate.owner_user_id,
                status="candidate",
            )
            row = self.db.get_assignment(assignment_id)
            if row is not None:
                created.append(row)
        return created

    def add_task(
        self,
        title: str,
        due_date_text: str,
        *,
        chat_id: int | None = None,
        owner_user_id: int | None = None,
        status: str = "confirmed",
    ) -> tuple[int | None, str]:
        """Manually create a tracked assignment and optionally schedule a reminder."""

        clean_title = " ".join((title or "").split()).strip()
        if not clean_title:
            return None, "Task title cannot be empty."
        if status not in VALID_STATUSES:
            return None, f"Invalid status: {status}"

        due_iso = parse_due_date(
            due_date_text, tz_name=self.settings.default_timezone
        )
        if due_iso is None:
            return None, "Could not understand that due date. Try YYYY-MM-DD or 'tomorrow 17:00'."

        assignment_id = self.db.add_assignment(
            title=clean_title,
            due_date=due_iso,
            source_chat_id=chat_id,
            source_message_id=None,
            owner_user_id=owner_user_id,
            status=status,
        )
        if status == "confirmed" and owner_user_id is not None:
            self.scheduler.schedule_reminder(assignment_id, owner_user_id)
        return assignment_id, f"Saved assignment #{assignment_id}: {clean_title} (due {due_iso})."

    def can_manage_task(
        self,
        row: dict[str, Any] | None,
        actor_id: int | None,
        chat_id: int | None = None,
    ) -> bool:
        """Return whether ``actor_id`` may act on ``row`` (see the module helper)."""

        return can_manage_task(
            row,
            actor_id,
            chat_id,
            admin_user_ids=getattr(self.settings, "admin_user_ids", ()),
        )

    def confirm_task(
        self,
        assignment_id: int,
        actor_id: int | None = None,
        chat_id: int | None = None,
    ) -> tuple[bool, str]:
        """Confirm a candidate assignment and schedule a reminder for ``actor_id``."""

        row = self.db.get_assignment(int(assignment_id))
        if row is None:
            return False, f"Assignment #{assignment_id} not found."
        if not self.can_manage_task(row, actor_id, chat_id):
            return False, f"You don't have access to task #{assignment_id}."

        fields: dict[str, Any] = {"status": "confirmed"}
        if actor_id is not None and not row.get("owner_user_id"):
            fields["owner_user_id"] = int(actor_id)
        self.db.update_assignment(int(assignment_id), **fields)

        target_user = actor_id if actor_id is not None else row.get("owner_user_id")
        if target_user is not None:
            _, rem_msg = self.scheduler.schedule_reminder(int(assignment_id), int(target_user))
            return True, f"Confirmed assignment #{assignment_id}: {row['title']}.\n{rem_msg}"
        return True, f"Confirmed assignment #{assignment_id}: {row['title']}."

    def complete_task(
        self,
        assignment_id: int,
        actor_id: int | None = None,
        chat_id: int | None = None,
    ) -> tuple[bool, str]:
        """Mark an assignment as done."""

        row = self.db.get_assignment(int(assignment_id))
        if row is None:
            return False, f"Assignment #{assignment_id} not found."
        if not self.can_manage_task(row, actor_id, chat_id):
            return False, f"You don't have access to task #{assignment_id}."
        self.db.update_assignment(int(assignment_id), status="done")
        self._cancel_reminders(int(assignment_id))
        return True, f"Marked assignment #{assignment_id} as done: {row['title']}."

    def dismiss_task(
        self,
        assignment_id: int,
        actor_id: int | None = None,
        chat_id: int | None = None,
    ) -> tuple[bool, str]:
        """Dismiss a false-positive candidate assignment."""

        row = self.db.get_assignment(int(assignment_id))
        if row is None:
            return False, f"Assignment #{assignment_id} not found."
        if not self.can_manage_task(row, actor_id, chat_id):
            return False, f"You don't have access to task #{assignment_id}."
        self.db.update_assignment(int(assignment_id), status="dismissed")
        self._cancel_reminders(int(assignment_id))
        return True, f"Dismissed assignment #{assignment_id}: {row['title']}."

    def reschedule_task(
        self,
        assignment_id: int,
        new_due_date_text: str,
        actor_id: int | None = None,
        chat_id: int | None = None,
    ) -> tuple[bool, str]:
        """Update an assignment's due date."""

        row = self.db.get_assignment(int(assignment_id))
        if row is None:
            return False, f"Assignment #{assignment_id} not found."
        if not self.can_manage_task(row, actor_id, chat_id):
            return False, f"You don't have access to task #{assignment_id}."
        due_iso = parse_due_date(
            new_due_date_text, tz_name=self.settings.default_timezone
        )
        if due_iso is None:
            return False, "Could not understand that due date. Try YYYY-MM-DD or 'tomorrow 17:00'."
        self.db.update_assignment(int(assignment_id), due_date=due_iso)
        # An old reminder points at the previous deadline, so it is retired
        # before a fresh one is scheduled at the user's lead time.
        self._cancel_reminders(int(assignment_id))
        target_user = row.get("owner_user_id") or actor_id
        if target_user is not None and row.get("status") not in {"done", "dismissed"}:
            self.scheduler.schedule_reminder(int(assignment_id), int(target_user))
        return True, f"Rescheduled assignment #{assignment_id} to {due_iso}."

    def _cancel_reminders(self, assignment_id: int) -> int:
        """Retire pending reminders for ``assignment_id``, logging failures."""

        try:
            return self.db.cancel_pending_reminders(int(assignment_id))
        except Exception:  # noqa: BLE001 - the status change already happened
            logger.exception(
                "Could not cancel reminders for assignment #%s", assignment_id
            )
            return 0

    def list_tasks(
        self, chat_id: int | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        """List assignments, optionally filtered by chat and status."""

        return self.db.list_assignments(status=status, chat_id=chat_id)

    def resync_from_message(
        self, chat_id: int, message_id: int, new_text: str
    ) -> dict[str, Any]:
        """Re-derive an assignment after its source message was edited.

        A Telegram edit rewrites the stored body but leaves the assignment
        pinned to the retracted deadline, so a reminder could fire for a date
        the lecturer already moved. This method re-parses ``new_text`` and keeps
        the row honest, without ever turning an edit into a new task:

        * ``candidate`` -- the row follows the edit. Title and due date are
          re-derived; a body that no longer names a deadline deletes the row and
          its reminders so a retracted deadline cannot nag. ``prompt`` is the
          updated row only when the due date actually moved, which is what the
          caller uses to decide whether to re-post the confirmation card.
        * any other status (``confirmed``, ``done``, ``dismissed``) -- the row is
          left untouched. ``notice`` carries one short sentence naming the old
          and the new deadline, or saying the deadline is gone while the
          reminder still stands, so the user decides via ``/remind`` or the
          inline ✏️ Edit flow.
        * no assignment sourced from ``(chat_id, message_id)`` -- ``action`` is
          ``"none"`` and both ``prompt``/``notice`` are ``None``. An edit of an
          unrelated message must stay silent.

        Ownership and tenant rules are unchanged: the caller only reaches this
        method after :meth:`~src.message_ingestion.MessageIngestor.apply_edit`
        accepted the chat.

        Args:
            chat_id: Chat the edited message belongs to.
            message_id: Per-chat Telegram identifier of the edited message.
            new_text: The message body after the edit.

        Returns:
            ``{"action": str, "prompt": dict | None, "notice": str | None,
            "old_due": str | None, "new_due": str | None}`` where ``action`` is
            ``"updated"``, ``"deleted"``, ``"noticed"`` or ``"none"``.
        """

        result: dict[str, Any] = {
            "action": "none",
            "prompt": None,
            "notice": None,
            "old_due": None,
            "new_due": None,
        }

        try:
            rows = self.db.query(
                "SELECT * FROM assignments "
                "WHERE source_chat_id = ? AND source_message_id = ? "
                "ORDER BY id ASC LIMIT 1",
                (int(chat_id), int(message_id)),
            )
        except Exception:  # noqa: BLE001 - an edit must never break the loop
            logger.exception("Could not look up the assignment for an edit")
            return result
        if not rows:
            return result

        row = rows[0]
        assignment_id = int(row["id"])
        old_due = row.get("due_date") or None
        old_label = _format_due(old_due, self.settings.default_timezone)
        result["old_due"] = old_due

        parsed = _parse_edited_text(
            new_text, self.settings.default_timezone
        )
        new_due = parsed[1] if parsed is not None else None
        new_title = parsed[0] if parsed is not None else ""
        result["new_due"] = new_due

        if str(row.get("status") or "candidate") == "candidate":
            if parsed is None:
                try:
                    self.db.delete_assignment_with_reminders(assignment_id)
                except Exception:  # noqa: BLE001 - keep the dispatcher alive
                    logger.exception(
                        "Could not delete assignment #%s after its edit",
                        assignment_id,
                    )
                    return result
                result["action"] = "deleted"
                return result

            moved = new_due != old_due
            try:
                self.db.update_assignment(
                    assignment_id, title=new_title, due_date=new_due
                )
                if moved:
                    # A reminder for the retracted date must never fire; a
                    # candidate is unconfirmed, so nothing is rescheduled here
                    # -- confirmation still owns that step.
                    self._cancel_reminders(assignment_id)
            except Exception:  # noqa: BLE001 - the row is already consistent
                logger.exception(
                    "Could not re-sync assignment #%s after its edit", assignment_id
                )
            updated = self.db.get_assignment(assignment_id)
            result["action"] = "updated"
            result["prompt"] = updated if moved else None
            return result

        # A confirmed (or finished) task is never rewritten silently.
        new_label = _format_due(new_due, self.settings.default_timezone)
        if new_due is None:
            if old_due is None:
                return result
            result["notice"] = (
                "That message no longer mentions a deadline. "
                f"The reminder is still set for {old_label} "
                f"(assignment #{assignment_id})."
            )
        else:
            if new_due == old_due:
                return result
            result["notice"] = (
                f"The deadline in that message changed from {old_label} "
                f"to {new_label}. Reply /remind {assignment_id} to move the "
                f"reminder, or use \u270f\ufe0f Edit on the card for "
                f"assignment #{assignment_id}."
            )
        result["action"] = "noticed"
        return result


def _format_due(due_date: Any, tz_name: str) -> str:
    """Render a stored UTC due date for a human, in ``tz_name``."""

    moment = _parse_iso_moment(str(due_date or ""), fallback_tz=_resolve_tz(tz_name))
    if moment is None:
        return str(due_date or "no date")
    return moment.astimezone(_resolve_tz(tz_name)).strftime("%d %b %Y %H:%M")


def _parse_edited_text(text: str, tz_name: str) -> tuple[str, str] | None:
    """Return ``(title, due_iso)`` for ``text``, or ``None`` without a deadline.

    Detection reuses :func:`detect_candidate_deadlines` so an edit is judged by
    exactly the same rules as the original message; only the title is rebuilt
    with :func:`~src.deadline_parser.strip_deadline_phrase` so a re-synced row
    does not carry the raw date phrase that the edit just changed.
    """

    body = " ".join(str(text or "").split())
    if not body:
        return None
    probe = Message(
        chat_id=0,
        message_id=0,
        text=body,
        date=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    candidates = detect_candidate_deadlines(probe, tz_name=tz_name)
    if not candidates:
        return None
    due_iso = candidates[0].due_date
    try:
        cleaned = strip_deadline_phrase(body, tz=tz_name)
    except Exception:  # noqa: BLE001 - fall back to the detected title
        cleaned = ""
    title = _clean_title(cleaned) if cleaned.strip() else candidates[0].title
    return title or candidates[0].title, due_iso
