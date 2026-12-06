"""Per-user opt-in phone calls: verification, budget and the durable call log.

Every scenario is offline: storage is an in-memory database, the Twilio
transport is a local fake, and the assistant clock is injected so the monthly
budget window is deterministic.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Message, Update, User

from src import bot_handlers
from src.bot_services import build_services
from src.call_me import (
    handle_callme,
    handle_stopcalls,
    handle_verify,
    normalize_phone,
)
from src.config import Database, Settings
from src.personal_assistant import PersonalAssistant

USER_ID = 700
OTHER_USER_ID = 701
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
USER_PHONE = "+85512345678"


# ---------------------------------------------------------------------------
# Fakes and factories
# ---------------------------------------------------------------------------


class FakeTransport:
    """Offline Twilio transport recording every attempted call."""

    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, auth: Any, data: dict[str, Any], timeout: int):
        """Record the call and answer like the Twilio REST API."""

        self.calls.append({"url": url, "to": data.get("To"), "twiml": data.get("Twiml")})
        if 200 <= self.status < 300:
            return self.status, {"sid": "CA-per-user"}
        return self.status, {"message": "rejected"}


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings, unconfigured for calls by default."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "admin_user_ids": (1,),
        "bot_username": "testbot",
        "default_timezone": "UTC",
        "reminder_lead_minutes": 60,
        "recap_hours": 24,
        "call_escalation_enabled": True,
        "call_rate_limit_per_hour": 3,
        "call_budget_monthly": 2,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def twilio_ready(**overrides: Any) -> Settings:
    """Return settings with every Twilio credential except an owner number."""

    values: dict[str, Any] = {
        "twilio_account_sid": "AC-test-sid",
        "twilio_auth_token": "test-token",
        "twilio_from_number": "+15550001111",
    }
    values.update(overrides)
    return make_settings(**values)


def assistant_for(
    settings: Settings,
    *,
    db: Database | None = None,
    transport: Any | None = None,
) -> PersonalAssistant:
    """Build a PersonalAssistant over ``db`` with a fixed clock."""

    database = db if db is not None else Database(":memory:")
    services = build_services(
        settings, db=database, call_transport=transport if transport is not None else FakeTransport()
    )
    return PersonalAssistant(
        settings,
        database,
        services.ingestor,
        services.search,
        services.urgency,
        services.calls,
        now=NOW,
    )


def make_task(assignment_id: int, user_id: int = USER_ID) -> dict[str, Any]:
    """Return an assignment-shaped mapping for :meth:`_escalate`."""

    return {
        "id": assignment_id,
        "title": "submit lab report",
        "due_date": "2026-12-07T09:00:00+00:00",
        "owner_user_id": user_id,
        "urgent": 1,
        "call_placed": 0,
    }


# ---------------------------------------------------------------------------
# E.164 validation and normalisation
# ---------------------------------------------------------------------------


def test_phone_numbers_are_normalised_to_e164() -> None:
    """Spaces, dashes, dots and parentheses are accepted and stripped."""

    assert normalize_phone("+855 12 345 678") == "+85512345678"
    assert normalize_phone("+855-12-345-678") == "+85512345678"
    assert normalize_phone("( +1 ) 555.000.2222") == "+15550002222"
    assert normalize_phone("0085512345678") == "+85512345678"


def test_invalid_or_foreign_numbers_are_rejected() -> None:
    """Bare national numbers, bad lengths and unserved countries are refused."""

    assert normalize_phone("") == ""
    assert normalize_phone("12345") == ""
    assert normalize_phone("012345678") == ""
    assert normalize_phone("+855123") == ""
    assert normalize_phone("+4401234567890") == ""


def test_callme_stores_the_number_unverified_and_issues_a_code() -> None:
    """``/callme`` persists the number but does not enable calls yet."""

    database = Database(":memory:")
    database.initialize()
    try:
        result = handle_callme(USER_ID, "+855 12 345 678", database, make_settings())

        assert result["ok"] is True
        assert result["phone"] == USER_PHONE
        assert len(result["code"]) == 6 and result["code"].isdigit()
        assert result["reply"] == f"Reply /verify {result['code']} to confirm."

        stored = database.get_user_phone(USER_ID)
        assert stored is not None
        assert stored["phone_e164"] == USER_PHONE
        assert stored["verified_at"] == ""
    finally:
        database.close()


def test_invalid_callme_does_not_store_anything() -> None:
    """A malformed number explains the E.164 format and stores no row."""

    database = Database(":memory:")
    database.initialize()
    try:
        result = handle_callme(USER_ID, "call me maybe", database, make_settings())

        assert result["ok"] is False
        assert "E.164" in result["reply"]
        assert database.get_user_phone(USER_ID) is None
    finally:
        database.close()


# ---------------------------------------------------------------------------
# One-time-code verification
# ---------------------------------------------------------------------------


def test_verify_marks_the_number_verified_with_the_right_code() -> None:
    """The issued code confirms the number; a wrong code changes nothing."""

    database = Database(":memory:")
    database.initialize()
    try:
        issued = handle_callme(USER_ID, USER_PHONE, database, make_settings())

        wrong = handle_verify(USER_ID, "not-a-code", database)
        assert wrong["ok"] is False
        assert database.get_user_phone(USER_ID)["verified_at"] == ""

        confirmed = handle_verify(USER_ID, issued["code"], database)
        assert confirmed["ok"] is True
        assert "verified" in confirmed["reply"].lower()
        assert database.get_user_phone(USER_ID)["verified_at"]

        # The code is single use.
        assert handle_verify(USER_ID, issued["code"], database)["ok"] is True
    finally:
        database.close()


def test_expired_code_is_refused(monkeypatch) -> None:
    """A code older than the ten-minute window never verifies a number.

    Issue and verify both run on the fake clock so the test cannot expire in
    real time.
    """

    database = Database(":memory:")
    database.initialize()
    try:
        monkeypatch.setattr("src.call_me._utc_now", lambda: NOW)
        issued = handle_callme(USER_ID, USER_PHONE, database, make_settings())
        later = NOW + timedelta(minutes=11)
        monkeypatch.setattr("src.call_me._utc_now", lambda: later)

        result = handle_verify(USER_ID, issued["code"], database)

        assert result["ok"] is False
        assert "wrong or expired" in result["reply"]
        assert database.get_user_phone(USER_ID)["verified_at"] == ""
    finally:
        database.close()


def test_verify_without_a_stored_number_asks_for_callme() -> None:
    """``/verify`` before ``/callme`` explains the order of operations."""

    database = Database(":memory:")
    database.initialize()
    try:
        result = handle_verify(USER_ID, "123456", database)

        assert result["ok"] is False
        assert "/callme" in result["reply"]
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Escalation uses the per-user number
# ---------------------------------------------------------------------------


def test_no_stored_number_skips_the_call_and_hints_callme() -> None:
    """Without a verified number nothing is dialled and the reply says why."""

    transport = FakeTransport()
    assistant = assistant_for(twilio_ready(), transport=transport)

    call, state = assistant._escalate(make_task(101), None, USER_ID, NOW)

    assert call is None
    assert state == "no-phone"
    assert transport.calls == []
    logged = assistant.db.get_call(101)
    assert logged is not None
    assert logged["status"] == "no_phone"
    assert logged["user_id"] == USER_ID


def test_unverified_number_is_not_dialled() -> None:
    """A number stored with ``/callme`` but not yet verified stays silent."""

    transport = FakeTransport()
    assistant = assistant_for(twilio_ready(), transport=transport)
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=False)

    call, state = assistant._escalate(make_task(102), None, USER_ID, NOW)

    assert call is None
    assert state == "no-phone"
    assert transport.calls == []


def test_verified_number_is_dialled_instead_of_the_global_one() -> None:
    """The call goes to the owner's verified number, not the legacy global one."""

    transport = FakeTransport()
    settings = twilio_ready(owner_phone_number="+15550002222")
    assistant = assistant_for(settings, transport=transport)
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=True)

    call, state = assistant._escalate(make_task(103), None, USER_ID, NOW)

    assert state == "placed"
    assert call is not None and call.placed is True
    assert [attempt["to"] for attempt in transport.calls] == [USER_PHONE]

    logged = assistant.db.get_call(103)
    assert logged is not None
    assert logged["status"] == "placed"
    assert logged["provider"] == "twilio"
    assert logged["call_sid"] == "CA-per-user"


def test_one_users_number_is_never_used_for_another_user() -> None:
    """Two owners keep separate destinations and separate log rows."""

    transport = FakeTransport()
    assistant = assistant_for(twilio_ready(), transport=transport)
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=True)
    assistant.db.set_user_phone(OTHER_USER_ID, "+15550003333", verified=True)

    assistant._escalate(make_task(104, USER_ID), None, USER_ID, NOW)
    assistant._escalate(make_task(105, OTHER_USER_ID), None, OTHER_USER_ID, NOW)

    assert [attempt["to"] for attempt in transport.calls] == [
        USER_PHONE,
        "+15550003333",
    ]
    assert assistant.db.get_call(104)["user_id"] == USER_ID
    assert assistant.db.get_call(105)["user_id"] == OTHER_USER_ID


def test_reply_names_the_legacy_number_when_no_own_number_exists() -> None:
    """The legacy global number still works but the reply labels it as legacy."""

    transport = FakeTransport()
    settings = twilio_ready(owner_phone_number="+15550002222")
    assistant = assistant_for(settings, transport=transport)

    result = assistant.handle_urgent(USER_ID, "emergency submit now 2026-12-07 18:00")

    assert result["call_state"] == "placed"
    assert [attempt["to"] for attempt in transport.calls] == ["+15550002222"]
    assert "Call placed to +15550002222" in result["reply"]
    assert "legacy global OWNER_PHONE_NUMBER" in result["reply"]


def test_urgent_reply_hints_callme_when_no_number_is_available() -> None:
    """An urgent task without any number explains how to opt in."""

    transport = FakeTransport()
    assistant = assistant_for(twilio_ready(), transport=transport)

    result = assistant.handle_urgent(USER_ID, "emergency submit now 2026-12-07 18:00")

    assert result["call_state"] == "no-phone"
    assert result["call"] is None
    assert transport.calls == []
    assert "Add & verify a number with /callme <phone> to get calls." in result["reply"]


# ---------------------------------------------------------------------------
# Monthly budget
# ---------------------------------------------------------------------------


def test_monthly_budget_blocks_the_third_call_without_network() -> None:
    """Two calls a month are allowed; the third is logged and skipped."""

    transport = FakeTransport()
    assistant = assistant_for(
        twilio_ready(call_budget_monthly=2, call_rate_limit_per_hour=10),
        transport=transport,
    )
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=True)

    states = [
        assistant._escalate(make_task(201 + index), None, USER_ID, NOW)[1]
        for index in range(3)
    ]

    assert states == ["placed", "placed", "budget-exceeded"]
    assert len(transport.calls) == 2

    blocked = assistant.db.get_call(203)
    assert blocked is not None
    assert blocked["status"] == "budget_exceeded"
    assert blocked["provider"] == ""

    assert assistant.db.count_calls_month(USER_ID, "2026-12") == 2


def test_budget_resets_in_a_new_month() -> None:
    """A recorded call in November does not consume December's allowance."""

    transport = FakeTransport()
    assistant = assistant_for(twilio_ready(call_budget_monthly=1), transport=transport)
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=True)
    assistant.db.record_call(
        301,
        USER_ID,
        "twilio",
        "CA-old",
        "placed",
        created_at="2026-11-15T09:00:00+00:00",
    )

    call, state = assistant._escalate(make_task(302), None, USER_ID, NOW)

    assert state == "placed"
    assert call is not None
    assert len(transport.calls) == 1


# ---------------------------------------------------------------------------
# Durable call log
# ---------------------------------------------------------------------------


def test_call_log_ignores_a_second_row_for_the_same_assignment() -> None:
    """The unique index enforces at most one logged call per task."""

    database = Database(":memory:")
    database.initialize()
    try:
        first = database.record_call(401, USER_ID, "twilio", "CA-1", "placed")
        second = database.record_call(401, USER_ID, "twilio", "CA-2", "failed")

        assert first > 0
        assert second == 0
        rows = database.query(
            "SELECT status, call_sid FROM call_log WHERE assignment_id = ?", (401,)
        )
        assert rows == [{"status": "placed", "call_sid": "CA-1"}]
    finally:
        database.close()


def test_dry_run_records_a_row_without_touching_the_network() -> None:
    """Unconfigured Twilio keeps dry-run behaviour and still logs the attempt."""

    transport = FakeTransport()
    assistant = assistant_for(make_settings(), transport=transport)
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=True)

    call, state = assistant._escalate(make_task(501), None, USER_ID, NOW)

    assert state == "disabled"
    assert call is None
    assert transport.calls == []
    logged = assistant.db.get_call(501)
    assert logged is not None
    assert logged["status"] == "dry_run"
    assert logged["provider"] == "dry-run"


def test_second_escalation_for_the_same_task_is_not_logged_twice() -> None:
    """Once a task has a call-log row the duplicate insert is ignored."""

    transport = FakeTransport()
    assistant = assistant_for(twilio_ready(), transport=transport)
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=True)

    assistant._escalate(make_task(601), None, USER_ID, NOW)
    assistant._escalate(make_task(601), None, USER_ID, NOW)

    rows = assistant.db.query(
        "SELECT COUNT(*) AS total FROM call_log WHERE assignment_id = ?", (601,)
    )
    assert rows[0]["total"] == 1


# ---------------------------------------------------------------------------
# Opting out
# ---------------------------------------------------------------------------


def test_stopcalls_removes_the_number_and_disables_calls() -> None:
    """``/stopcalls`` deletes the row, so the next escalation has no number."""

    transport = FakeTransport()
    assistant = assistant_for(twilio_ready(), transport=transport)
    assistant.db.set_user_phone(USER_ID, USER_PHONE, verified=True)

    result = handle_stopcalls(USER_ID, assistant.db)

    assert result["ok"] is True
    assert result["removed"] is True
    assert assistant.db.get_user_phone(USER_ID) is None

    call, state = assistant._escalate(make_task(701), None, USER_ID, NOW)
    assert call is None
    assert state == "no-phone"
    assert transport.calls == []


def test_stopcalls_without_a_number_is_a_no_op() -> None:
    """Repeating ``/stopcalls`` is harmless and explains nothing was stored."""

    database = Database(":memory:")
    database.initialize()
    try:
        result = handle_stopcalls(USER_ID, database)

        assert result["ok"] is True
        assert result["removed"] is False
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Telegram wiring
# ---------------------------------------------------------------------------


def _make_update(text: str) -> Update:
    """Return a private command update from ``USER_ID``."""

    return Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=NOW,
            chat=Chat(id=USER_ID, type="private"),
            from_user=User(id=USER_ID, first_name="Student", is_bot=False),
            text=text,
        ),
    )


def test_callme_and_verify_handlers_wire_the_flow_end_to_end() -> None:
    """``/callme`` then ``/verify`` through the handlers enables calls."""

    database = Database(":memory:")
    services = build_services(make_settings(), db=database)
    sent: list[str] = []

    async def _run() -> None:
        bot = AsyncMock()
        bot.id = 999
        context = SimpleNamespace(bot=bot, bot_data={"services": services}, args=[])

        context.args = ["+855", "12", "345", "678"]
        await bot_handlers.cmd_callme(_make_update("/callme +855 12 345 678"), context)
        code = database.query("SELECT code FROM phone_otps WHERE user_id = ?", (USER_ID,))[0][
            "code"
        ]

        context.args = [code]
        await bot_handlers.cmd_verify(_make_update(f"/verify {code}"), context)
        context.args = []
        await bot_handlers.cmd_stopcalls(_make_update("/stopcalls"), context)

        sent.extend(
            str(call.kwargs.get("text", "")) for call in bot.send_message.await_args_list
        )

    try:
        asyncio.run(_run())
        assert "Reply /verify" in sent[0]
        assert "verified" in sent[1].lower()
        assert "removed" in sent[2].lower()
        assert database.get_user_phone(USER_ID) is None
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Shared-lock safety (BotServices.call)
# ---------------------------------------------------------------------------


def test_call_runs_under_the_lock_and_releases_it() -> None:
    """A normal call holds the lock only while it runs."""

    database = Database(":memory:")
    services = build_services(make_settings(), db=database)
    calls: list[int] = []

    def work() -> str:
        assert services.lock.locked(), "fn must run while the lock is held"
        calls.append(1)
        return "ok"

    try:
        result = asyncio.run(services.call(work))
    finally:
        database.close()

    assert result == "ok"
    assert calls == [1]
    assert not services.lock.locked()


def test_cancelled_call_does_not_strand_the_lock() -> None:
    """Cancelling the awaiting task must not leave the lock held forever."""

    database = Database(":memory:")
    services = build_services(make_settings(), db=database)
    started = threading.Event()
    release = threading.Event()

    async def settle() -> None:
        """Wait (bounded) for an abandoned worker thread to release."""

        for _ in range(200):
            if not services.lock.locked():
                return
            await asyncio.sleep(0.01)

    def slow() -> str:
        started.set()
        release.wait(timeout=5)
        return "done"

    async def scenario() -> None:
        task = asyncio.ensure_future(services.call(slow))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        # Give the abandoned worker thread time to finish and release.
        await settle()

    try:
        asyncio.run(scenario())

        assert not services.lock.locked(), "the lock was stranded by cancellation"

        # The service must still be usable afterwards.
        assert asyncio.run(services.call(lambda: "after")) == "after"
    finally:
        database.close()


def test_cancelled_call_waiting_for_the_lock_does_not_strand_it() -> None:
    """The original bug: a cancel while the acquire is still pending.

    ``BotServices.call`` used to await ``lock.acquire`` in one worker thread
    and only enter its ``try`` afterwards. Cancelling in that gap left the
    lock taken with no owner left to release it, so every later call blocked
    forever -- and a scheduled reminder_tick that never returned was what
    stalled SIGTERM shutdown. Acquire and release now share one worker thread.
    """

    database = Database(":memory:")
    services = build_services(make_settings(), db=database)

    async def scenario() -> None:
        # Stand in for a long call already holding the lock.
        services.lock.acquire()
        task = asyncio.ensure_future(services.call(lambda: "never runs"))
        # The call's worker thread is now blocked inside ``lock.acquire``.
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Unblock the orphaned acquire so the held lock can be handed over.
        await asyncio.to_thread(services.lock.release)
        for _ in range(200):
            if not services.lock.locked():
                return
            await asyncio.sleep(0.01)

    try:
        asyncio.run(scenario())

        assert not services.lock.locked(), "the lock was stranded by cancellation"
        assert asyncio.run(services.call(lambda: "after")) == "after"
    finally:
        database.close()
