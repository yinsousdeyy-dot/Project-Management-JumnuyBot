"""Tests for the process-wide scheduler tick registry (SCRUM-47).

``/health/ready`` can only flag a silent JobQueue when the job functions
publish the time they last ran. These tests pin that contract: the registry
moves forward only, and :func:`src.health.collect_health` turns a reported
tick into an age and a status.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from src import health
from src.config import Database, Settings


@pytest.fixture(autouse=True)
def _reset_tick_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start and end every test with no recorded tick (module-wide state)."""

    monkeypatch.setattr(health, "_last_tick", None, raising=False)
    yield
    monkeypatch.setattr(health, "_last_tick", None, raising=False)


def test_record_tick_then_last_tick_at_returns_it() -> None:
    """A recorded tick is exactly what the readiness probe reads back."""

    moment = datetime.now(timezone.utc) - timedelta(seconds=1)

    health.record_tick(moment)

    assert health.last_tick_at() == moment


def test_record_tick_never_moves_backward() -> None:
    """An out-of-order (older) tick leaves the newest timestamp in place."""

    newest = datetime.now(timezone.utc)
    older = newest - timedelta(minutes=10)

    health.record_tick(newest)
    health.record_tick(older)

    assert health.last_tick_at() == newest


def test_collect_health_without_a_tick_reports_null_age(
    db: Database, settings: Settings
) -> None:
    """Before the first tick the age stays ``None`` and the report stays ok."""

    report = health.collect_health(db, settings, last_tick_at=None)

    assert report["checks"]["last_tick_age_seconds"] is None
    assert report["status"] == "ok"


def test_collect_health_with_a_fresh_tick_is_ok(
    db: Database, settings: Settings
) -> None:
    """A tick from a moment ago yields a small age and an ok status."""

    report = health.collect_health(
        db, settings, last_tick_at=datetime.now(timezone.utc)
    )

    age = report["checks"]["last_tick_age_seconds"]
    assert isinstance(age, int)
    assert age < 5
    assert report["status"] == "ok"


def test_collect_health_with_a_stale_tick_is_not_ok(
    db: Database, settings: Settings
) -> None:
    """An age beyond the staleness window flips the readiness status."""

    stale = datetime.now(timezone.utc) - timedelta(
        seconds=health.TICK_STALE_SECONDS + 60
    )

    report = health.collect_health(db, settings, last_tick_at=stale)

    assert report["checks"]["last_tick_age_seconds"] > health.TICK_STALE_SECONDS
    assert report["status"] != "ok"


# ---------------------------------------------------------------------------
# The job functions must actually publish a tick
# ---------------------------------------------------------------------------


def test_reminder_tick_records_a_tick_with_nothing_due() -> None:
    """A reminder run that sends nothing still proves the scheduler is alive."""

    import asyncio
    from types import SimpleNamespace

    from src import bot_handlers

    assistant = SimpleNamespace(
        tick=lambda now=None, mark=False: [], mark_delivered=lambda ids: None
    )

    async def call(fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    services = SimpleNamespace(assistant=assistant, call=call)
    context = SimpleNamespace(
        bot=SimpleNamespace(), bot_data={"services": services}, args=[]
    )

    assert health.last_tick_at() is None
    asyncio.run(bot_handlers.reminder_tick(context))

    assert health.last_tick_at() is not None


def test_followup_tick_records_a_tick_with_nothing_due(db: Database) -> None:
    """A follow-up run with no due nudges also refreshes the registry."""

    import asyncio
    from types import SimpleNamespace

    from src import follow_up_handlers
    from src.follow_ups import FollowUpManager

    manager = FollowUpManager(db)
    context = SimpleNamespace(
        bot=SimpleNamespace(),
        bot_data={follow_up_handlers.MANAGER_KEY: manager},
        args=[],
    )

    assert health.last_tick_at() is None
    asyncio.run(follow_up_handlers.followup_tick(context))

    assert health.last_tick_at() is not None
