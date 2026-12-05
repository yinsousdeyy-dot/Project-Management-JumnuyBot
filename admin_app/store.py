"""Read-only query layer for the admin console.

Every function here issues plain ``SELECT`` statements against the live SQLite
database. Writes are structurally impossible for the console connection
(:func:`open_readonly`), and nothing in this module calls ``execute``/``commit``
on :class:`src.config.Database`.

Tables that only appear once their feature module is constructed
(``usage_events``, ``follow_ups``, ``job_state``, ``audit_log``) are treated as
optional: a missing table yields zero/``""``/``"unknown"`` instead of an error,
so the console works against a freshly initialized database.

This module must stay importable without Streamlit.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final

from src.config import Database, Settings

__all__ = [
    "ASSIGNMENT_STATUSES",
    "ReadOnlyDatabase",
    "consent_ledger",
    "groups",
    "health",
    "open_readonly",
    "overview",
    "readonly_database",
    "reminders",
    "tasks",
    "usage",
]

#: Statuses the assignment engine may store. Always present in ``overview``,
#: even when a status has no rows yet, so dashboards do not shift shape.
ASSIGNMENT_STATUSES: Final[tuple[str, ...]] = (
    "candidate",
    "confirmed",
    "done",
    "dismissed",
)

#: Tables created by feature modules on construction rather than by
#: :meth:`src.config.Database.initialize`. Reported as present/absent so the
#: console can say "not yet created" instead of showing a silent zero.
_OPTIONAL_TABLES: Final[tuple[str, ...]] = (
    "usage_events",
    "follow_ups",
    "job_state",
    "audit_log",
)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    """Return the current instant as an aware UTC datetime."""

    return datetime.now(timezone.utc)


def _day_start(now: datetime) -> datetime:
    """Return midnight UTC of ``now``'s date."""

    return now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def _iso(moment: datetime) -> str:
    """Format ``moment`` like the rest of the codebase (second precision)."""

    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------


def open_readonly(path: str) -> sqlite3.Connection:
    """Open ``path`` in SQLite ``mode=ro`` and return the connection.

    The database is never created and never written: a missing file raises
    :class:`sqlite3.OperationalError`, and any ``INSERT``/``UPDATE`` is refused
    by SQLite itself. Callers own the connection and should close it.

    Args:
        path: Filesystem path to the live SQLite database.

    Returns:
        A connection whose rows behave like dictionaries.

    Raises:
        sqlite3.OperationalError: If the file is missing or not a database.
    """

    # ``Path.as_uri`` percent-encodes spaces and other characters, so a database
    # path with spaces still opens. ``mode=ro`` forbids writes and refuses to
    # create a missing file.
    uri = Path(str(path)).absolute().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    return connection


class ReadOnlyDatabase:
    """Read-only stand-in for :class:`src.config.Database`.

    It exposes the same ``path`` attribute and ``query`` method the store
    layer uses, but only ever executes on a ``mode=ro`` connection. There is no
    ``execute``/``commit``, so a page cannot write to the live database even by
    mistake.

    Args:
        path: Filesystem path to the live SQLite database.
    """

    def __init__(self, path: str) -> None:
        self.path = str(path)
        self._conn: sqlite3.Connection | None = open_readonly(self.path)

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the underlying read-only connection."""

        if self._conn is None:
            raise RuntimeError("Read-only database connection is closed")
        return self._conn

    def query(
        self, sql: str, params: tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        """Execute a ``SELECT`` and return plain dictionaries."""

        cursor = self.connection.execute(sql, tuple(params))
        return [dict(row) for row in cursor.fetchall()]

    def close(self) -> None:
        """Close the connection (idempotent)."""

        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "ReadOnlyDatabase":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        self.close()
        return False


def readonly_database(path: str) -> ReadOnlyDatabase:
    """Open the live database through :class:`ReadOnlyDatabase`.

    Raises:
        sqlite3.OperationalError: If ``path`` does not exist.
    """

    return ReadOnlyDatabase(path)


def _has_table(db: Database, table: str) -> bool:
    """Return whether ``table`` exists, tolerating a closed/broken handle."""

    try:
        rows = db.query(
            "SELECT 1 AS present FROM sqlite_master "
            "WHERE type = 'table' AND name = ? LIMIT 1",
            (table,),
        )
    except (sqlite3.Error, RuntimeError):
        return False
    return bool(rows)


def _scalar(db: Database, sql: str, params: tuple[Any, ...] = ()) -> int:
    """Run a single-value aggregate, returning ``0`` when it cannot run."""

    try:
        rows = db.query(sql, params)
    except (sqlite3.Error, RuntimeError):
        return 0
    if not rows:
        return 0
    value = next(iter(rows[0].values()), 0)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _rows(db: Database, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Run a ``SELECT`` and return rows, or ``[]`` when the table is absent."""

    try:
        return db.query(sql, params)
    except (sqlite3.Error, RuntimeError):
        return []


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


def overview(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """Summarize the whole operation in one dictionary.

    Args:
        db: Live database handle.
        now: Optional reference instant (UTC), mainly for tests.

    Returns:
        Nested counts. Every key is always present; optional tables that do not
        exist yet contribute ``0``. ``calls_this_month`` counts *tasks* whose
        ``last_call_at`` falls in the current UTC month, because calls are
        recorded on the assignment row rather than in a call log.
    """

    reference = now or _utc_now()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    today = reference.astimezone(timezone.utc).date()
    day_start = _day_start(reference)
    month_start = day_start.replace(day=1)

    by_status: dict[str, int] = {}
    for status in ASSIGNMENT_STATUSES:
        by_status[status] = _scalar(
            db, "SELECT COUNT(*) AS total FROM assignments WHERE status = ?", (status,)
        )
    other_status = _scalar(
        db,
        "SELECT COUNT(*) AS total FROM assignments "
        "WHERE status NOT IN (" + ", ".join("?" for _ in ASSIGNMENT_STATUSES) + ")",
        ASSIGNMENT_STATUSES,
    )
    if other_status:
        by_status["other"] = other_status
    total_assignments = sum(by_status.values())

    usage_events_today = _scalar(
        db,
        "SELECT COUNT(*) AS total FROM usage_events WHERE occurred_at >= ?",
        (_iso(day_start),),
    )
    usage_cost_minor_today = _scalar(
        db,
        "SELECT COALESCE(SUM(cost_minor), 0) AS total FROM usage_events "
        "WHERE occurred_at >= ?",
        (_iso(day_start),),
    )

    rem_due_at = _iso(reference.astimezone(timezone.utc) + timedelta(hours=24))
    now_iso = _iso(reference)
    return {
        "generated_at": _iso(reference),
        "database": {
            "path": str(db.path),
            "optional_tables": {name: _has_table(db, name) for name in _OPTIONAL_TABLES},
        },
        "users": _scalar(db, "SELECT COUNT(*) AS total FROM users"),
        "groups": {
            "total": _scalar(db, "SELECT COUNT(*) AS total FROM groups"),
            "authorized": _scalar(
                db, "SELECT COUNT(*) AS total FROM groups WHERE authorized = 1"
            ),
            "pending": _scalar(
                db, "SELECT COUNT(*) AS total FROM groups WHERE authorized = 0"
            ),
        },
        "messages": {
            "total": _scalar(db, "SELECT COUNT(*) AS total FROM messages"),
            "media": _scalar(
                db,
                "SELECT COUNT(*) AS total FROM messages "
                "WHERE media_type <> '' OR file_id <> ''",
            ),
            "today": _scalar(
                db,
                "SELECT COUNT(*) AS total FROM messages WHERE date >= ?",
                (now_iso,),
            ),
        },
        "assignments": {
            "total": total_assignments,
            "by_status": by_status,
        },
        "reminders": {
            "total": _scalar(db, "SELECT COUNT(*) AS total FROM reminders"),
            "unsent": _scalar(
                db, "SELECT COUNT(*) AS total FROM reminders WHERE sent = 0"
            ),
            "due_24h": _scalar(
                db,
                "SELECT COUNT(*) AS total FROM reminders "
                "WHERE sent = 0 AND remind_at >= ? AND remind_at <= ?",
                (now_iso, rem_due_at),
            ),
            "overdue": _scalar(
                db,
                "SELECT COUNT(*) AS total FROM reminders "
                "WHERE sent = 0 AND remind_at < ?",
                (now_iso,),
            ),
        },
        "follow_ups": {
            "active": _scalar(
                db, "SELECT COUNT(*) AS total FROM follow_ups WHERE status = 'active'"
            ),
            "total": _scalar(db, "SELECT COUNT(*) AS total FROM follow_ups"),
        },
        "usage": {
            "day": today.isoformat(),
            "events_today": usage_events_today,
            "cost_minor_today": usage_cost_minor_today,
        },
        "calls": {
            "month": today.strftime("%Y-%m"),
            "this_month": _scalar(
                db,
                "SELECT COUNT(*) AS total FROM assignments "
                "WHERE call_placed = 1 AND last_call_at >= ?",
                (_iso(month_start),),
            ),
        },
    }


# ---------------------------------------------------------------------------
# Groups and consent
# ---------------------------------------------------------------------------


def groups(db: Database) -> list[dict[str, Any]]:
    """Return every group with its consent state and stored message count."""

    return _rows(
        db,
        "SELECT g.chat_id, g.title, g.username, g.authorized, "
        "g.created_at, g.updated_at, "
        "(SELECT COUNT(*) FROM messages AS m WHERE m.chat_id = g.chat_id) "
        "AS message_count "
        "FROM groups AS g "
        "ORDER BY g.authorized ASC, g.title COLLATE NOCASE ASC, g.chat_id ASC",
    )


def consent_ledger(db: Database) -> list[dict[str, Any]]:
    """Return the consent audit trail derivable from stored data.

    There is no dedicated ledger table before Phase B, so the ledger is the
    ``groups`` table itself: one row per chat with the current consent flag and
    the timestamps of when it was first seen and last changed. This is real
    data, not a reconstruction -- the console must not invent consent events.
    """

    return _rows(
        db,
        "SELECT chat_id, title, username, authorized, created_at, updated_at "
        "FROM groups "
        "ORDER BY authorized DESC, updated_at DESC, chat_id ASC",
    )


# ---------------------------------------------------------------------------
# Tasks and reminders
# ---------------------------------------------------------------------------


def tasks(
    db: Database,
    status: str | None = None,
    chat_id: int | None = None,
) -> list[dict[str, Any]]:
    """List assignments, optionally filtered by status and source chat."""

    clauses: list[str] = []
    params: list[Any] = []
    if status is not None and status != "":
        clauses.append("status = ?")
        params.append(str(status))
    if chat_id is not None:
        clauses.append("source_chat_id = ?")
        params.append(int(chat_id))
    sql = (
        "SELECT id, title, status, due_date, priority, urgency, urgent, "
        "owner_user_id, source_chat_id, source_message_id, call_placed, "
        "last_call_at, created_at, updated_at, notes "
        "FROM assignments"
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += (
        " ORDER BY urgent DESC, "
        "CASE WHEN due_date IS NULL OR due_date = '' THEN 1 ELSE 0 END, "
        "due_date ASC, id ASC"
    )
    return _rows(db, sql, tuple(params))


def reminders(
    db: Database,
    due_within_hours: int = 24,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """List unsent reminders due within the next ``due_within_hours``.

    Args:
        db: Live database handle.
        due_within_hours: Forward window. ``0`` means "due now or already late".
        now: Optional reference instant (UTC), mainly for tests.

    Returns:
        Unsent reminders joined with their task title, earliest first. Already
        overdue reminders are included because they still need attention.
    """

    try:
        hours = max(int(due_within_hours), 0)
    except (TypeError, ValueError):
        hours = 24
    reference = now or _utc_now()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    cutoff = _iso(reference + timedelta(hours=hours))
    return _rows(
        db,
        "SELECT r.id, r.assignment_id, r.user_id, r.remind_at, r.sent, "
        "r.created_at, COALESCE(a.title, '') AS title, "
        "a.status AS status, a.due_date AS due_date, a.source_chat_id AS source_chat_id "
        "FROM reminders AS r "
        "LEFT JOIN assignments AS a ON a.id = r.assignment_id "
        "WHERE r.sent = 0 AND r.remind_at <= ? "
        "ORDER BY r.remind_at ASC, r.id ASC",
        (cutoff,),
    )


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


def usage(
    db: Database,
    days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate AI usage per UTC day for the trailing ``days`` window.

    Args:
        db: Live database handle.
        days: Window length in days, clamped to ``1..365``.
        now: Optional reference instant (UTC), mainly for tests.

    Returns:
        ``{"days": n, "by_day": [...], "totals": {...}}``. Days with no events
        are included with zeroes so the series has no gaps. A missing
        ``usage_events`` table yields an all-zero series.
    """

    try:
        window = min(max(int(days), 1), 365)
    except (TypeError, ValueError):
        window = 7

    reference = now or _utc_now()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    today = reference.astimezone(timezone.utc).date()
    start = today - timedelta(days=window - 1)
    rows = _rows(
        db,
        "SELECT substr(occurred_at, 1, 10) AS day, "
        "COUNT(*) AS events, "
        "COALESCE(SUM(tokens_in), 0) AS tokens_in, "
        "COALESCE(SUM(tokens_out), 0) AS tokens_out, "
        "COALESCE(SUM(cost_minor), 0) AS cost_minor "
        "FROM usage_events WHERE occurred_at >= ? "
        "GROUP BY day ORDER BY day ASC",
        (_iso(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)),),
    )
    found = {str(row["day"]): row for row in rows}

    by_day: list[dict[str, Any]] = []
    for offset in range(window):
        day: date = start + timedelta(days=offset)
        key = day.isoformat()
        row = found.get(key, {})
        by_day.append(
            {
                "day": key,
                "events": int(row.get("events", 0) or 0),
                "tokens_in": int(row.get("tokens_in", 0) or 0),
                "tokens_out": int(row.get("tokens_out", 0) or 0),
                "cost_minor": int(row.get("cost_minor", 0) or 0),
            }
        )

    totals = {
        "events": sum(item["events"] for item in by_day),
        "tokens_in": sum(item["tokens_in"] for item in by_day),
        "tokens_out": sum(item["tokens_out"] for item in by_day),
        "cost_minor": sum(item["cost_minor"] for item in by_day),
    }
    return {
        "days": window,
        "start": start.isoformat(),
        "end": today.isoformat(),
        "by_day": by_day,
        "totals": totals,
    }


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def _job_state_columns(db: Database) -> list[str]:
    """Return ``job_state`` columns, following the PRAGMA table-valued function."""

    try:
        return [
            str(row["name"])
            for row in db.query("SELECT name FROM pragma_table_info('job_state')")
        ]
    except (sqlite3.Error, RuntimeError):
        return []


def _scheduler_last_tick(db: Database) -> dict[str, Any] | None:
    """Best-effort read of the newest scheduler heartbeat, or ``None``."""

    if not _has_table(db, "job_state"):
        return None
    columns = set(_job_state_columns(db))
    if not columns:
        return None
    order = next(
        (name for name in ("last_tick", "ticked_at", "updated_at", "next_run_time")
         if name in columns),
        None,
    )
    if order is None:
        return None
    rows = _rows(
        db,
        f"SELECT * FROM job_state WHERE COALESCE({order}, '') <> '' "
        f"ORDER BY {order} DESC LIMIT 1",
    )
    return dict(rows[0]) if rows else None


def health(db: Database, settings: Settings) -> dict[str, Any]:
    """Report whether the console can see the database and the scheduler.

    Args:
        db: Live database handle.
        settings: Runtime settings supplying ``database_path`` and the timezone.

    Returns:
        A dictionary with ``db_reachable`` (a real ``SELECT 1`` succeeded),
        ``db_path``, ``db_size_bytes``, the core table counts, and a
        ``scheduler`` block. Scheduler state is ``"unknown"`` -- never faked --
        when no ``job_state`` table or heartbeat row exists.
    """

    path = str(getattr(settings, "database_path", "") or db.path)
    reachable = True
    error = ""
    try:
        db.query("SELECT 1 AS ok")
    except (sqlite3.Error, RuntimeError) as exc:
        reachable = False
        error = f"{type(exc).__name__}: {exc}"

    size = -1
    try:
        size = max(int(Path(path).stat().st_size), 0) if reachable and path else -1
    except OSError:
        size = -1

    last_tick = _scheduler_last_tick(db) if reachable else None
    return {
        "db_reachable": reachable,
        "db_error": error,
        "db_path": path,
        "db_size_bytes": size,
        "timezone": str(getattr(settings, "default_timezone", "UTC")),
        "tables": {name: _has_table(db, name) for name in _OPTIONAL_TABLES}
        | {"users": _has_table(db, "users")},
        "scheduler": {
            "state": "ok" if last_tick else "unknown",
            "last_tick": last_tick,
        },
    }
