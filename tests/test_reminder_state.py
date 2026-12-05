"""Reminder-state regressions: closed tasks, mark-after-send, due ordering.

Offline only: in-memory SQLite, a local fake call transport, and injected
``now`` values so the reminder loop is fully deterministic.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from src import bot_handlers
from src.assignment_manager import AssignmentManager, ReminderScheduler
from src.bot_services import build_services
from src.config import Database, Settings
from src.personal_assistant import PersonalAssistant

USER_ID = 700
NOW = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings with no Twilio credentials."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "admin_user_ids": (1,),
        "bot_username": "testbot",
        "default_timezone": "UTC",
        "reminder_lead_minutes": 60,
        "recap_hours": 24,
        "call_escalation_enabled": True,
        "call_rate_limit_per_hour": 3,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_assistant(settings: Settings | None = None, now: datetime = NOW) -> PersonalAssistant:
    """Build a PersonalAssistant on an isolated in-memory database."""

    resolved = settings or make_settings()
    database = Database(":memory:")
    services = build_services(resolved, db=database)
    return PersonalAssistant(
        resolved,
        database,
        services.ingestor,
        services.search,
        services.urgency,
        services.calls,
        now=now,
    )


def make_services(settings: Settings | None = None) -> Any:
    """Build BotServices on an isolated in-memory database."""

    return build_services(settings or make_settings(), db=Database(":memory:"))


def test_done_task_reminder_is_not_delivered() -> None:
    """A reminder that survived on a closed task is retired, never sent."""

    assistant = make_assistant()
    created = assistant.schedule(USER_ID, "hand in essay 2026-11-30 10:00", now=NOW)
    assistant.db.update_assignment(created["assignment_id"], status="done")

    later = NOW + timedelta(days=1)
    notifications = assistant.tick(later)

    assert notifications == []
    assert [row["sent"] for row in assistant.db.list_reminders(USER_ID)] == [1] * len(
        assistant.db.list_reminders(USER_ID)
    )


def test_dismissed_task_reminder_is_not_delivered() -> None:
    """Dismissed tasks follow the same rule as done ones."""

    assistant = make_assistant()
    created = assistant.schedule(USER_ID, "hand in essay 2026-11-30 10:00", now=NOW)
    assistant.db.update_assignment(created["assignment_id"], status="dismissed")

    assert assistant.tick(NOW + timedelta(days=1)) == []


def test_complete_task_cancels_pending_reminders() -> None:
    """``/done`` retires every unsent reminder of that assignment."""

    assistant = make_assistant()
    created = assistant.schedule(USER_ID, "hand in essay 2026-11-30 10:00", now=NOW)
    assert assistant.db.list_reminders(USER_ID)

    result = assistant.complete_task(USER_ID, created["assignment_id"])

    assert result["ok"] is True
    reminders = assistant.db.list_reminders(USER_ID)
    assert reminders
    assert all(row["sent"] == 1 for row in reminders)
    assert assistant.tick(NOW + timedelta(days=1)) == []


def test_cancel_pending_reminders_returns_unsent_count() -> None:
    """The Database helper reports how many rows it retired and is idempotent."""

    database = Database(":memory:")
    try:
        assignment_id = database.add_assignment("Essay", "2026-12-01T10:00:00+00:00")
        database.add_reminder(assignment_id, USER_ID, "2026-12-01T09:00:00+00:00")
        database.add_reminder(assignment_id, USER_ID, "2026-11-30T10:00:00+00:00")

        assert database.cancel_pending_reminders(assignment_id) == 2
        assert database.cancel_pending_reminders(assignment_id) == 0
    finally:
        database.close()


def test_reschedule_cancels_and_recreates_reminder() -> None:
    """Rescheduling retires the old reminder and rebuilds it at the lead time."""

    database = Database(":memory:")
    try:
        settings = make_settings(reminder_lead_minutes=30)
        scheduler = ReminderScheduler(database, settings)
        manager = AssignmentManager(database, settings, scheduler=scheduler)
        assignment_id = database.add_assignment(
            "Quiz", "2026-12-15T10:00:00+00:00", owner_user_id=USER_ID, status="confirmed"
        )
        old_id, _ = scheduler.schedule_reminder(assignment_id, USER_ID)
        assert old_id is not None

        ok, message = manager.reschedule_task(assignment_id, "2026-12-20 12:00")

        assert ok is True
        assert "2026-12-20T12:00:00+00:00" in message
        reminders = database.list_reminders(user_id=USER_ID)
        assert [row["id"] for row in reminders if row["sent"] == 1] == [old_id]
        unsent = [row for row in reminders if row["sent"] == 0]
        assert len(unsent) == 1
        assert unsent[0]["remind_at"] == "2026-12-20T11:30:00+00:00"
    finally:
        database.close()


def test_manager_complete_and_dismiss_cancel_reminders() -> None:
    """Both terminal statuses in the manager retire pending reminders."""

    database = Database(":memory:")
    try:
        settings = make_settings()
        manager = AssignmentManager(database, settings)
        completed = database.add_assignment(
            "Done soon", "2026-12-15T10:00:00+00:00", owner_user_id=USER_ID
        )
        dismissed = database.add_assignment(
            "Not real", "2026-12-16T10:00:00+00:00", owner_user_id=USER_ID
        )
        database.add_reminder(completed, USER_ID, "2026-12-15T09:00:00+00:00")
        database.add_reminder(dismissed, USER_ID, "2026-12-16T09:00:00+00:00")

        assert manager.complete_task(completed)[0] is True
        assert manager.dismiss_task(dismissed)[0] is True

        assert all(row["sent"] == 1 for row in database.list_reminders(USER_ID))
    finally:
        database.close()


def test_tick_without_mark_leaves_reminder_pending() -> None:
    """``tick(mark=False)`` reports the notification but flags nothing."""

    assistant = make_assistant()
    created = assistant.schedule(USER_ID, "hand in essay 2026-11-30 10:00", now=NOW)

    notifications = assistant.tick(NOW + timedelta(days=1), mark=False)

    assert [item["reminder_id"] for item in notifications]
    assert all(row["sent"] == 0 for row in assistant.db.list_reminders(USER_ID))
    assert created["reminders"]

    # The caller can repeat the collection because nothing was consumed.
    assert assistant.tick(NOW + timedelta(days=1), mark=False)


def test_mark_delivered_marks_only_given_ids() -> None:
    """Only the identifiers reported as delivered are flagged sent."""

    assistant = make_assistant()
    first = assistant.db.add_assignment(
        "One", "2026-11-30T10:00:00+00:00", owner_user_id=USER_ID
    )
    second = assistant.db.add_assignment(
        "Two", "2026-11-30T11:00:00+00:00", owner_user_id=USER_ID
    )
    kept = assistant.db.add_reminder(first, USER_ID, "2026-11-30T09:00:00+00:00")
    pending = assistant.db.add_reminder(second, USER_ID, "2026-11-30T10:00:00+00:00")

    marked = assistant.mark_delivered([kept, 999_999])

    assert marked == 1
    sent_by_id = {row["id"]: row["sent"] for row in assistant.db.list_reminders(USER_ID)}
    assert sent_by_id[kept] == 1
    assert sent_by_id[pending] == 0


def test_reminder_tick_retries_after_a_failed_send() -> None:
    """A Telegram failure leaves the reminder due instead of dropping it."""

    services = make_services()
    assistant = PersonalAssistant(
        services.settings,
        services.db,
        services.ingestor,
        services.search,
        services.urgency,
        services.calls,
        now=NOW + timedelta(days=1),
    )
    services.assistant = assistant
    assistant.schedule(USER_ID, "hand in essay 2026-11-30 10:00", now=NOW)

    failing_bot = AsyncMock()
    failing_bot.send_message.side_effect = RuntimeError("telegram is down")
    asyncio.run(
        bot_handlers.reminder_tick(
            SimpleNamespace(bot=failing_bot, bot_data={"services": services}, args=[])
        )
    )

    assert [row["sent"] for row in services.db.list_reminders(USER_ID)] == [0]

    working_bot = AsyncMock()
    asyncio.run(
        bot_handlers.reminder_tick(
            SimpleNamespace(bot=working_bot, bot_data={"services": services}, args=[])
        )
    )

    texts = "".join(
        str(call.kwargs.get("text", ""))
        for call in working_bot.send_message.await_args_list
    )
    assert "Reminder: hand in essay" in texts
    assert all(row["sent"] == 1 for row in services.db.list_reminders(USER_ID))


def test_empty_due_dates_sort_after_real_ones() -> None:
    """``''`` and ``NULL`` deadlines both order last in ``list_tasks``."""

    database = Database(":memory:")
    try:
        empty = database.add_assignment("Empty sentinel", "")
        null = database.add_assignment("Null sentinel", None)
        later = database.add_assignment("Later", "2026-05-10T00:00:00+00:00")
        sooner = database.add_assignment("Sooner", "2026-05-01T00:00:00+00:00")

        tasks = database.list_tasks()
        ordered = [task["id"] for task in tasks]

        assert ordered[:2] == [sooner, later]
        assert set(ordered[2:]) == {empty, null}
    finally:
        database.close()
