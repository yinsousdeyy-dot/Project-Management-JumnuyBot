"""Offline tests for deadline detection, task tracking, and reminders
(SCRUM-49, SCRUM-50, SCRUM-51, SCRUM-52).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock


def _run_coro(coro: Any) -> Any:
    """Drive a simple coroutine that only awaits already-ready coroutines."""

    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value

from src.assignment_manager import (
    AssignmentManager,
    ReminderScheduler,
    detect_candidate_deadlines,
    parse_due_date,
)
from src.config import Database, Settings
from src.models import Message


def _make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_path": ":memory:",
        "default_timezone": "Asia/Phnom_Penh",
        "reminder_lead_minutes": 60,
        "admin_user_ids": (1,),
        "bot_username": "jumnuybot",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_parse_due_date_iso_and_relative() -> None:
    ref = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)  # 10:00 +07:00
    iso_res = parse_due_date("Submit by 2026-12-05 17:00", reference=ref, tz_name="Asia/Phnom_Penh")
    assert iso_res == "2026-12-05T10:00:00+00:00"

    tomorrow_res = parse_due_date("Due tomorrow at 5:30 PM", reference=ref, tz_name="Asia/Phnom_Penh")
    assert tomorrow_res == "2026-12-01T10:30:00+00:00"


def test_detect_candidate_deadlines_and_idempotence() -> None:
    db = Database(":memory:")
    settings = _make_settings()
    manager = AssignmentManager(db, settings)

    msg = Message(
        chat_id=-1001234567890,
        message_id=10,
        text="Assignment 3 report is due 2026-12-10 at 17:00.",
        date="2026-11-30T03:00:00+00:00",
        user_id=42,
        sender_name="Prof",
    )

    # Unauthorized group must not store anything.
    assert manager.detect_from_message(msg) == []

    db.upsert_group(-1001234567890, "CS101", authorized=True)
    created = manager.detect_from_message(msg)
    assert len(created) == 1
    assert created[0]["status"] == "candidate"
    assert created[0]["due_date"] == "2026-12-10T10:00:00+00:00"

    # Replaying the same message is idempotent.
    assert manager.detect_from_message(msg) == []

    # Non-deadline chatter is ignored.
    chatter = Message(
        chat_id=-1001234567890,
        message_id=11,
        text="Good morning everyone, see you on 2026-12-10!",
        date="2026-11-30T03:05:00+00:00",
    )
    assert detect_candidate_deadlines(chatter) == []
    db.close()


def test_confirm_complete_reschedule_and_reminders() -> None:
    db = Database(":memory:")
    settings = _make_settings(reminder_lead_minutes=30)
    scheduler = ReminderScheduler(db, settings)
    manager = AssignmentManager(db, settings, scheduler=scheduler)

    db.upsert_group(-1001234567890, "CS101", authorized=True)
    msg = Message(
        chat_id=-1001234567890,
        message_id=20,
        text="Final project submission deadline 2026-12-15 17:00",
        date="2026-11-30T03:00:00+00:00",
        user_id=99,
    )
    created = manager.detect_from_message(msg)
    aid = int(created[0]["id"])

    # Configure user lead time to 45 minutes.
    ok, _ = scheduler.set_user_lead_minutes(500, 45, username="student")
    assert ok is True
    assert scheduler.get_user_lead_minutes(500) == 45

    # Confirming schedules a reminder 45 minutes before due_date (10:00 UTC -> 09:15 UTC).
    ok, confirm_msg = manager.confirm_task(aid, actor_id=500)
    assert ok is True
    assert "Confirmed assignment" in confirm_msg

    reminders = db.list_reminders(user_id=500)
    assert len(reminders) == 1
    assert reminders[0]["remind_at"] == "2026-12-15T09:15:00+00:00"
    assert reminders[0]["sent"] == 0

    # Duplicate scheduling with same lead time reuses existing reminder.
    rem_id, _ = scheduler.schedule_reminder(aid, 500)
    assert rem_id == reminders[0]["id"]
    assert len(db.list_reminders(user_id=500)) == 1

    # Before remind_at, nothing is due.
    early = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
    assert scheduler.collect_due_reminders(now=early) == []

    # At remind_at, reminder is collected and marked sent.
    due_now = datetime(2026, 12, 15, 9, 15, tzinfo=timezone.utc)
    bot = AsyncMock()
    sent_count = _run_coro(scheduler.dispatch_due_reminders(bot, now=due_now))
    assert sent_count == 1
    bot.send_message.assert_awaited_once()
    assert db.list_reminders(user_id=500)[0]["sent"] == 1

    # Complete task and reschedule check.
    ok, _ = manager.reschedule_task(aid, "2026-12-20 12:00")
    assert ok is True
    assert db.get_assignment(aid)["due_date"] == "2026-12-20T05:00:00+00:00"

    ok, _ = manager.complete_task(aid)
    assert ok is True
    assert db.get_assignment(aid)["status"] == "done"

    # Scheduling on a done task is refused.
    rem_none, _ = scheduler.schedule_reminder(aid, 500)
    assert rem_none is None
    db.close()


def test_manual_add_and_dismiss() -> None:
    db = Database(":memory:")
    settings = _make_settings()
    manager = AssignmentManager(db, settings)

    aid, msg = manager.add_task(
        "Lab 4 submission",
        "2026-12-08 18:00",
        chat_id=-1001,
        owner_user_id=77,
    )
    assert aid is not None
    assert "Saved assignment" in msg
    assert len(manager.list_tasks(chat_id=-1001, status="confirmed")) == 1

    ok, _ = manager.dismiss_task(aid)
    assert ok is True
    assert db.get_assignment(aid)["status"] == "dismissed"
    db.close()
