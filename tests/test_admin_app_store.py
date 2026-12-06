"""Tests for the admin console read-only query layer (``admin_app.store``).

Every test builds an in-memory :class:`src.config.Database` and calls
``store`` functions directly. No Streamlit import happens: that is asserted
explicitly so the store can never drift into depending on the UI framework.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from admin_app import store
from src.ai_usage import UsageMeter
from src.config import Database, Settings

NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


@pytest.fixture()
def live_db() -> Database:
    """An in-memory database seeded with a small, deterministic operation."""

    db = Database(":memory:")
    # users: 2
    db.upsert_user(1, "alice", "Asia/Bangkok", 60)
    db.upsert_user(2, "bob", "UTC", 30)

    # groups: 3 total, 2 authorized, 1 pending
    db.upsert_group(-1001, "CS301", authorized=True)
    db.upsert_group(-1002, "MATH202", authorized=True)
    db.upsert_group(-1003, "PHYS101", authorized=False)
    db.set_group_username(-1001, "@cs301")

    # messages: 3, one of them media
    db.add_message(
        __import__("src.models", fromlist=["Message"]).Message(
            chat_id=-1001, message_id=10, text="Exam moved", date=_iso(NOW)
        )
    )
    db.add_message(
        __import__("src.models", fromlist=["Message"]).Message(
            chat_id=-1001, message_id=11, text="Slides", date="2026-01-01T00:00:00+00:00",
            media_type="document", file_id="f1", file_name="slides.pdf",
        )
    )
    db.add_message(
        __import__("src.models", fromlist=["Message"]).Message(
            chat_id=-1002, message_id=12, text="Homework due", date=_iso(NOW)
        )
    )

    # assignments: candidate 2, confirmed 1, done 1, dismissed 1
    candidate = db.add_assignment("Draft plan", "2026-06-20", -1001, 10, 1, "candidate")
    db.add_assignment("Second draft", None, -1001, 11, 1, "candidate")
    db.add_assignment("Submit report", "2026-06-18", -1002, 12, 2, "confirmed")
    db.add_assignment("Finished task", "2026-06-01", -1001, 10, 1, "done")
    db.add_assignment("Junk", None, -1001, 10, 1, "dismissed")
    db.update_assignment(candidate, urgent=1)

    # reminders: 3 total, 2 unsent; one due in 2h, one overdue, one already sent
    db.add_reminder(candidate, 1, _iso(NOW + timedelta(hours=2)))
    db.add_reminder(candidate, 1, _iso(NOW - timedelta(days=3)))
    sent = db.add_reminder(candidate, 1, _iso(NOW - timedelta(hours=1)))
    db.mark_reminder_sent(sent)

    # usage_events exists once the meter is constructed: 2 today, 1 long ago
    meter = UsageMeter(db)
    meter.record(1, -1001, "announcement_summary", cost_minor=7,
                 occurred_at=_iso(NOW))
    meter.record(2, -1002, "study_assistant", cost_minor=5, occurred_at=_iso(NOW))
    meter.record(1, -1001, "announcement_summary", cost_minor=3,
                 occurred_at=_iso(NOW - timedelta(days=40)))

    yield db
    db.close()


def test_store_does_not_import_streamlit() -> None:
    assert not [name for name in sys.modules if name.startswith("streamlit")]


def test_overview_returns_every_documented_key(live_db: Database) -> None:
    data = store.overview(live_db, now=NOW)

    assert set(data) == {
        "generated_at",
        "database",
        "users",
        "groups",
        "messages",
        "assignments",
        "reminders",
        "follow_ups",
        "usage",
        "calls",
    }
    assert set(data["groups"]) == {"total", "authorized", "pending"}
    assert set(data["assignments"]) == {"total", "by_status"}
    assert set(data["reminders"]) == {"total", "unsent", "due_24h", "overdue"}
    assert set(data["follow_ups"]) == {"active", "total"}
    assert set(data["usage"]) == {"day", "events_today", "cost_minor_today"}
    assert set(data["calls"]) == {"month", "this_month"}


def test_overview_counts(live_db: Database) -> None:
    data = store.overview(live_db, now=NOW)

    assert data["users"] == 2
    assert data["groups"] == {"total": 3, "authorized": 2, "pending": 1}
    assert data["messages"]["total"] == 3
    assert data["messages"]["media"] == 1
    assert data["messages"]["today"] == 2
    assert data["assignments"]["total"] == 5
    assert data["assignments"]["by_status"] == {
        "candidate": 2,
        "confirmed": 1,
        "done": 1,
        "dismissed": 1,
    }
    assert data["reminders"]["total"] == 3
    assert data["reminders"]["unsent"] == 2
    # due_24h is a forward window: one reminder is 2h ahead, one is 3 days late.
    assert data["reminders"]["due_24h"] == 1
    assert data["reminders"]["overdue"] == 1
    assert data["usage"]["day"] == "2026-06-15"
    assert data["usage"]["events_today"] == 2
    assert data["usage"]["cost_minor_today"] == 12


def test_overview_reports_optional_tables_honestly(live_db: Database) -> None:
    tables = store.overview(live_db, now=NOW)["database"]["optional_tables"]

    assert tables["usage_events"] is True
    assert tables["follow_ups"] is False
    assert tables["job_state"] is False
    assert tables["audit_log"] is False


def test_overview_ignores_unknown_statuses_but_still_counts_them(
    live_db: Database,
) -> None:
    live_db.add_assignment("Weird", None, -1001, 10, 1, "archived")

    by_status = store.overview(live_db, now=NOW)["assignments"]

    assert by_status["by_status"]["other"] == 1
    assert by_status["total"] == 6


def test_overview_on_an_empty_database_is_all_zeroes() -> None:
    with Database(":memory:") as empty:
        data = store.overview(empty, now=NOW)

    assert data["users"] == 0
    assert data["groups"]["total"] == 0
    assert data["messages"]["total"] == 0
    assert data["assignments"]["total"] == 0
    assert data["reminders"]["total"] == 0
    # No tables at all: the optional counters degrade to zero, never raise.
    assert data["follow_ups"] == {"active": 0, "total": 0}
    assert data["usage"]["events_today"] == 0
    assert data["calls"]["this_month"] == 0


def test_groups_lists_consent_and_message_counts(live_db: Database) -> None:
    rows = store.groups(live_db)

    assert [row["chat_id"] for row in rows] == [-1003, -1001, -1002]
    by_id = {row["chat_id"]: row for row in rows}
    assert by_id[-1001]["authorized"] == 1
    assert by_id[-1001]["username"] == "cs301"
    assert by_id[-1001]["message_count"] == 2
    assert by_id[-1002]["message_count"] == 1
    assert by_id[-1003]["message_count"] == 0
    # Unauthorized groups sort first so pending consent is never buried.
    assert rows[0]["authorized"] == 0


def test_consent_ledger_is_the_groups_table(live_db: Database) -> None:
    ledger = store.consent_ledger(live_db)

    assert len(ledger) == 3
    assert set(ledger[0]) == {
        "chat_id",
        "title",
        "username",
        "authorized",
        "created_at",
        "updated_at",
    }
    assert [row["authorized"] for row in ledger] == [1, 1, 0]


def test_tasks_filters(live_db: Database) -> None:
    assert len(store.tasks(live_db)) == 5
    assert len(store.tasks(live_db, status="candidate")) == 2
    assert len(store.tasks(live_db, chat_id=-1002)) == 1
    assert len(store.tasks(live_db, status="candidate", chat_id=-1001)) == 2
    assert store.tasks(live_db, status="nope") == []
    # An empty status string means "no filter", not "match empty".
    assert len(store.tasks(live_db, status="")) == 5


def test_tasks_orders_urgent_first_then_due_date(live_db: Database) -> None:
    titles = [row["title"] for row in store.tasks(live_db)]

    assert titles[0] == "Draft plan"  # urgent
    assert titles.index("Submit report") < titles.index("Second draft")


def test_tasks_returns_the_columns_the_console_renders(live_db: Database) -> None:
    row = store.tasks(live_db, status="confirmed")[0]

    for column in ("id", "title", "status", "due_date", "priority", "urgency",
                   "call_placed", "last_call_at", "source_chat_id"):
        assert column in row


def test_reminders_window(live_db: Database) -> None:
    within_24h = store.reminders(live_db, due_within_hours=24, now=NOW)
    within_48h = store.reminders(live_db, due_within_hours=48, now=NOW)
    due_now = store.reminders(live_db, due_within_hours=0, now=NOW)

    # The overdue reminder is always included: it still needs attention.
    assert len(within_24h) == 2
    assert len(within_48h) == 2
    assert len(due_now) == 1
    assert [row["remind_at"] for row in within_48h] == [
        _iso(NOW - timedelta(days=3)),
        _iso(NOW + timedelta(hours=2)),
    ]
    assert all(row["sent"] == 0 for row in within_48h)
    assert all(row["title"] == "Draft plan" for row in within_48h)


def test_reminders_excludes_the_sent_reminder(live_db: Database) -> None:
    rows = store.reminders(live_db, due_within_hours=24, now=NOW)

    assert all(row["sent"] == 0 for row in rows)
    assert len(rows) == 2


def test_reminders_handles_a_bogus_window(live_db: Database) -> None:
    # A non-numeric window falls back to 24 hours instead of raising.
    bogus = store.reminders(live_db, due_within_hours="junk", now=NOW)  # type: ignore[arg-type]
    fallback = store.reminders(live_db, due_within_hours=24, now=NOW)

    assert bogus == fallback


def test_usage_series_has_no_gaps(live_db: Database) -> None:
    data = store.usage(live_db, days=7, now=NOW)

    assert data["days"] == 7
    assert len(data["by_day"]) == 7
    days = [row["day"] for row in data["by_day"]]
    assert days == sorted(days)
    assert days[0] == "2026-06-09"
    assert days[-1] == "2026-06-15"
    assert data["start"] == "2026-06-09"
    assert data["end"] == "2026-06-15"
    assert data["totals"]["events"] == 2  # the 40-day-old event is out of range
    assert data["totals"]["cost_minor"] == 12
    assert data["by_day"][-1]["events"] == 2
    assert data["by_day"][0]["events"] == 0


def test_usage_includes_a_longer_window(live_db: Database) -> None:
    data = store.usage(live_db, days=60, now=NOW)

    assert data["totals"]["events"] == 3
    assert data["totals"]["cost_minor"] == 15


def test_usage_without_the_table_reads_as_zero() -> None:
    with Database(":memory:") as empty:
        data = store.usage(empty, days=3)

    assert data["days"] == 3
    assert data["totals"] == {"events": 0, "tokens_in": 0, "tokens_out": 0,
                              "cost_minor": 0}
    assert all(row["events"] == 0 for row in data["by_day"])


def test_usage_clamps_the_window(live_db: Database) -> None:
    assert store.usage(live_db, days=0)["days"] == 1
    assert store.usage(live_db, days=10_000)["days"] == 365
    assert store.usage(live_db, days="junk")["days"] == 7  # type: ignore[arg-type]


def test_health_reports_reachable_database(live_db: Database) -> None:
    settings = Settings(database_path=":memory:")

    report = store.health(live_db, settings)

    assert report["db_reachable"] is True
    assert report["db_error"] == ""
    assert report["tables"]["users"] is True
    assert report["tables"]["audit_log"] is False
    # No job_state table exists, so the scheduler is unknown, never invented.
    assert report["scheduler"] == {"state": "unknown", "last_tick": None}


def test_health_uses_the_settings_path_and_size(live_db: Database) -> None:
    settings = Settings(database_path="jumnuybot.db")

    report = store.health(live_db, settings)

    assert report["db_path"] == "jumnuybot.db"
    assert report["db_size_bytes"] > 0  # the live file exists in this checkout


def test_health_reports_a_closed_database() -> None:
    db = Database(":memory:")
    db.close()

    report = store.health(db, Settings())

    assert report["db_reachable"] is False
    assert "closed" in report["db_error"].lower()


def test_health_reads_a_job_state_heartbeat() -> None:
    with Database(":memory:") as db:
        db.execute(
            "CREATE TABLE job_state (job_id TEXT PRIMARY KEY, last_tick TEXT)"
        )
        db.execute(
            "INSERT INTO job_state VALUES ('reminders', ?)",
            ("2026-06-15T11:00:00+00:00",),
        )
        db.execute(
            "INSERT INTO job_state VALUES ('digest', ?)",
            ("2026-06-15T10:00:00+00:00",),
        )

        report = store.health(db, Settings())

    assert report["scheduler"]["state"] == "ok"
    assert report["scheduler"]["last_tick"]["job_id"] == "reminders"
    assert report["scheduler"]["last_tick"]["last_tick"] == "2026-06-15T11:00:00+00:00"


def test_health_reports_unknown_when_job_state_has_no_usable_columns() -> None:
    with Database(":memory:") as db:
        db.execute("CREATE TABLE job_state (job_id TEXT PRIMARY KEY)")

        report = store.health(db, Settings())

    assert report["scheduler"] == {"state": "unknown", "last_tick": None}


def test_open_readonly_refuses_writes_and_missing_files(tmp_path: Path) -> None:
    path = tmp_path / "live with space.sqlite"
    with Database(str(path)) as writable:
        writable.upsert_user(1, "alice")

    db = store.readonly_database(str(path))
    try:
        assert store.overview(db)["users"] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.query("INSERT INTO users (user_id, created_at) VALUES (9, 'x')")
    finally:
        db.close()

    with pytest.raises(sqlite3.OperationalError):
        store.readonly_database(str(tmp_path / "absent.sqlite"))
    # Opening read-only must not create the file.
    assert not (tmp_path / "absent.sqlite").exists()


def test_readonly_database_has_no_write_methods(tmp_path: Path) -> None:
    path = tmp_path / "live.sqlite"
    Database(str(path)).close()

    db = store.readonly_database(str(path))
    try:
        assert not hasattr(db, "execute")
        assert not hasattr(db, "add_assignment")
        assert db.path == str(path)
    finally:
        db.close()
