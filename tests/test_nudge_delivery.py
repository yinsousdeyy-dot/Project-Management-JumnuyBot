"""Offline tests for nudge delivery bookkeeping (BUG A).

A nudge is only consumed once Telegram accepted the card. ``tick(mark=False)``
is therefore read-only, :meth:`FollowUpManager.mark_nudged` advances the
counter, and :func:`src.follow_up_handlers.followup_tick` sends before it
marks. A blocked bot leaves the nudge due for the next tick instead of burning
it. The plain ``tick()`` default keeps the historical behaviour of recording
what it returns, which is what the pre-existing suite pins.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from src.bot_services import build_services
from src.config import Database, Settings
from src.follow_up_handlers import followup_tick, manager_for
from src.follow_ups import MAX_NUDGES, FollowUpManager

OWNER = 500
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
PHRASE = "remind me to reply to @dara about the lab report by Friday"

#: 17:00 UTC three days out keeps ``due-24h`` and ``due-2h`` while people are awake.
DAYTIME_DUE = NOW + timedelta(days=3, hours=8)


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings with a UTC clock."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "admin_user_ids": (1,),
        "bot_username": "testbot",
        "default_timezone": "UTC",
        "reminder_lead_minutes": 60,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_manager() -> FollowUpManager:
    """Return a manager over a fresh in-memory database."""

    return FollowUpManager(Database(":memory:"), make_settings())


def make_services() -> Any:
    """Build BotServices over an isolated in-memory database."""

    return build_services(make_settings(), db=Database(":memory:"))


def make_context(services: Any) -> SimpleNamespace:
    """Return a handler context with a mocked bot and real services."""

    bot = AsyncMock()
    bot.id = 999
    return SimpleNamespace(bot=bot, bot_data={"services": services}, args=[], error=None)


def store_with_deadline(
    manager: FollowUpManager, due: datetime, created: datetime = NOW
) -> dict[str, Any]:
    """Store a follow-up and pin its deadline and creation instant."""

    row = manager.create_from_text(OWNER, PHRASE, created)
    manager.db.execute(
        "UPDATE follow_ups SET due_at = ?, created_at = ? WHERE id = ? AND owner_user_id = ?",
        (
            due.isoformat(timespec="seconds"),
            created.isoformat(timespec="seconds"),
            row["id"],
            OWNER,
        ),
    )
    return manager.get_follow_up(OWNER, row["id"])


def store_overdue_for_the_live_clock(manager: FollowUpManager) -> dict[str, Any]:
    """Store a follow-up whose first nudge is due at the real current instant.

    ``followup_tick`` calls ``tick(None)``, so the row has to be due relative to
    the wall clock rather than to the suite's fixed ``NOW``.
    """

    live_now = datetime.now(timezone.utc)
    created = live_now - timedelta(days=3)
    due = live_now - timedelta(hours=1)
    return store_with_deadline(manager, due, created)


# ---------------------------------------------------------------------------
# tick() is read-only unless asked to mark
# ---------------------------------------------------------------------------


def test_tick_without_marking_returns_the_same_nudge_twice() -> None:
    """Two deliveries attempts of one due nudge must not consume it."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    instant = DAYTIME_DUE - timedelta(hours=24) + timedelta(minutes=1)

    first = manager.tick(instant, False)
    second = manager.tick(instant, False)

    assert [item["follow_up_id"] for item in first] == [row["id"]]
    assert [item["follow_up_id"] for item in second] == [row["id"]]
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 0


def test_mark_nudged_advances_the_counter_and_stops_the_repeat() -> None:
    """A recorded delivery moves the follow-up to its next scheduled nudge."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    instant = DAYTIME_DUE - timedelta(hours=24) + timedelta(minutes=1)

    assert manager.tick(instant, False)
    assert manager.mark_nudged(row["id"], OWNER, instant) is True

    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 1
    assert manager.tick(instant, False) == []


def test_mark_nudged_is_owner_scoped_and_capped() -> None:
    """Another user's id cannot bump the counter, and the cap still holds."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)

    assert manager.mark_nudged(row["id"], OWNER + 1, NOW) is False
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 0

    for _ in range(MAX_NUDGES + 2):
        manager.mark_nudged(row["id"], OWNER, NOW)

    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == MAX_NUDGES


def test_tick_default_still_marks_for_direct_callers() -> None:
    """``tick()`` keeps the historical auto-marking behaviour."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    instant = DAYTIME_DUE - timedelta(hours=24) + timedelta(minutes=1)

    assert manager.tick(instant)
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 1
    assert manager.tick(instant) == []


# ---------------------------------------------------------------------------
# followup_tick: send, then mark
# ---------------------------------------------------------------------------


def test_followup_tick_keeps_the_nudge_due_when_the_send_fails() -> None:
    """A blocked bot must not consume the nudge; the next tick retries it."""

    services = make_services()
    context = make_context(services)
    manager = manager_for(context)
    assert manager is not None
    row = store_overdue_for_the_live_clock(manager)
    context.bot.send_message.side_effect = RuntimeError("blocked")

    asyncio.run(followup_tick(context))
    asyncio.run(followup_tick(context))

    assert context.bot.send_message.await_count >= 2
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 0
    assert manager.tick(None, False)


def test_followup_tick_marks_the_nudge_after_a_successful_send() -> None:
    """One accepted card advances the counter exactly once."""

    services = make_services()
    context = make_context(services)
    manager = manager_for(context)
    assert manager is not None
    row = store_overdue_for_the_live_clock(manager)

    asyncio.run(followup_tick(context))

    assert context.bot.send_message.await_count == 1
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 1
