"""Offline tests for user-defined automations (§5.1).

Every scenario is deterministic and network-free: storage is an in-memory
database, ``now`` is injected into the engine, and async handlers are driven
with :func:`asyncio.run` because ``pytest-asyncio`` is not a dependency of this
project.

Two behaviours are pinned deliberately:

* the ``automations`` table is created lazily by
  :class:`~src.automations.AutomationEngine` and never by
  :meth:`~src.config.Database.initialize`, so the schema snapshot is unchanged;
* the group handler in handler group ``0`` always delegates to
  ``on_group_text``/``on_document``, because python-telegram-bot handles a
  maximum of one handler per group and this handler replaced them in that slot.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from src import automation_handlers, bot_handlers
from src.automations import (
    MAX_AUTOMATIONS_PER_OWNER,
    PARSE_HINT,
    AutomationEngine,
    parse_rule,
)
from src.config import Database, Settings
from src.models import Message

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)  # a Monday
HOUR = 3600
DAY = 24 * 3600


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def make_settings(**overrides: Any) -> Settings:
    """Return offline settings; tests default to the Bangkok zone."""

    base: dict[str, Any] = {
        "telegram_bot_token": "",
        "rayu_api_key": "",
        "rayu_base_url": "http://offline.invalid",
        "rayu_model": "offline-model",
        "database_path": ":memory:",
        "cache_ttl_seconds": 60,
        "default_timezone": "Asia/Bangkok",
        "reminder_lead_minutes": 30,
        "admin_user_ids": (1,),
        "bot_username": "testbot",
    }
    base.update(overrides)
    return Settings(**base)


def make_engine(**overrides: Any) -> tuple[AutomationEngine, Database]:
    """Return an engine over a fresh in-memory database."""

    db = Database(":memory:")
    db.initialize()
    return AutomationEngine(db, make_settings(**overrides)), db


def store_deadline(
    db: Database,
    owner: int,
    title: str,
    due: datetime,
    *,
    status: str = "confirmed",
) -> None:
    """Insert one assignment row directly, as the manager would."""

    stamp = NOW.isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO assignments (title, due_date, source_chat_id, "
        "source_message_id, owner_user_id, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (title, due.isoformat(timespec="seconds"), -100, 1, owner, status, stamp, stamp),
    )


def make_context(services: Any) -> SimpleNamespace:
    """Return a context stub carrying ``bot_data`` and a recording bot."""

    bot = SimpleNamespace(send_message=AsyncMock(return_value=True))
    return SimpleNamespace(bot=bot, bot_data={"services": services}, args=[])


def make_services(db: Database, engine: AutomationEngine) -> SimpleNamespace:
    """Return a service bundle stub with synchronous ``call`` semantics."""

    async def call(fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    return SimpleNamespace(db=db, settings=make_settings(), automations=engine, call=call)


def make_user_message(*, chat_id: int, user_id: int, text: str) -> SimpleNamespace:
    """Return a minimal text message stub (not a real Telegram object)."""

    chat = SimpleNamespace(id=chat_id, type="private")
    return SimpleNamespace(
        chat_id=chat_id,
        chat=chat,
        text=text,
        caption=None,
        document=None,
        from_user=SimpleNamespace(id=user_id, is_bot=False),
    )


def make_update(*, chat_id: int, user_id: int, text: str, chat_type: str = "private") -> Any:
    """Return an ``Update``-shaped stub understood by the handlers."""

    message = make_user_message(chat_id=chat_id, user_id=user_id, text=text)
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id, is_bot=False),
        effective_message=message,
        callback_query=None,
    )


# ---------------------------------------------------------------------------
# Grammar
# ---------------------------------------------------------------------------


def test_parse_rule_understands_a_weekly_deadline_digest() -> None:
    """The headline example resolves to Monday 08:00 and a 7-day window."""

    parsed = parse_rule(
        "every monday 8am send me this week's deadlines", NOW, tz="Asia/Bangkok"
    )

    assert parsed is not None
    assert parsed["trigger_kind"] == "cron"
    assert parsed["trigger_spec"] == {"kind": "weekly", "weekday": 0, "hour": 8, "minute": 0}
    assert parsed["action_kind"] == "send_deadlines_week"
    assert parsed["action_spec"] == {"window_hours": 168}


def test_parse_rule_understands_a_daily_digest_with_minutes() -> None:
    """``at 9:30`` keeps the minute component."""

    parsed = parse_rule("every day at 9:30 digest", NOW, tz="Asia/Bangkok")

    assert parsed is not None
    assert parsed["trigger_spec"] == {"kind": "daily", "hour": 9, "minute": 30}
    assert parsed["action_kind"] == "send_digest"


def test_parse_rule_understands_an_interval_in_hours() -> None:
    """``every 12 hours`` becomes a repeating 43 200-second interval."""

    parsed = parse_rule("every 12 hours send me this week's deadlines", NOW, tz="UTC")

    assert parsed is not None
    assert parsed["trigger_kind"] == "interval"
    assert parsed["trigger_spec"] == {"kind": "interval", "seconds": 12 * HOUR}


def test_parse_rule_understands_a_one_shot_reminder() -> None:
    """``in 2 hours remind me to ...`` is a one-shot custom text rule."""

    parsed = parse_rule("in 2 hours remind me to check the portal", NOW, tz="UTC")

    assert parsed is not None
    assert parsed["trigger_kind"] == "interval"
    assert parsed["trigger_spec"] == {"kind": "once", "at": "2026-12-07T11:00:00+00:00"}
    assert parsed["action_kind"] == "custom_text"
    assert parsed["action_spec"] == {"text": "check the portal"}


def test_parse_rule_understands_a_pdf_event_with_a_group_hint() -> None:
    """The PDF example keeps the ``in this group`` hint for scope resolution."""

    parsed = parse_rule(
        "when a lecturer posts a PDF in this group tell me", NOW, tz="UTC"
    )

    assert parsed is not None
    assert parsed["trigger_kind"] == "event"
    assert parsed["trigger_spec"] == {
        "kind": "document",
        "file_type": "pdf",
        "group": "this group",
    }
    assert parsed["action_kind"] == "notify_new_document"


def test_parse_rule_understands_a_keyword_event() -> None:
    """A keyword event keeps only the word, not the trailing action phrase."""

    parsed = parse_rule("when someone mentions exam tell me", NOW, tz="UTC")

    assert parsed is not None
    assert parsed["trigger_kind"] == "event"
    assert parsed["trigger_spec"] == {"kind": "keyword", "keyword": "exam"}
    assert parsed["action_kind"] == "notify_keyword"


def test_parse_rule_understands_a_deadline_lead_reminder() -> None:
    """``remind me 1 day before every confirmed deadline`` scans once a day."""

    parsed = parse_rule("remind me 1 day before every confirmed deadline", NOW, tz="UTC")

    assert parsed is not None
    assert parsed["trigger_spec"]["kind"] == "daily"
    assert parsed["trigger_spec"]["deadline_scan"] is True
    assert parsed["action_spec"] == {"window_hours": 24}


def test_parse_rule_reads_a_trailing_until_bound() -> None:
    """``until <date>`` is parsed by the shared deadline parser, not re-implemented."""

    parsed = parse_rule(
        "every day at 9am digest until 2027-01-01", NOW, tz="Asia/Bangkok"
    )

    assert parsed is not None
    assert parsed["trigger_spec"]["until"] == "2027-01-01T16:59:00+00:00"


def test_parse_rule_returns_none_for_unrelated_chatter() -> None:
    """Free text without a schedule is rejected instead of guessed at."""

    assert parse_rule("totally unrelated chatter", NOW, tz="UTC") is None
    assert parse_rule("", NOW, tz="UTC") is None
    assert parse_rule("   ", NOW, tz="UTC") is None


def test_parse_rule_never_raises_on_hostile_input() -> None:
    """Parsing is best effort: junk types are rejected, not raised."""

    assert parse_rule(None, NOW, tz="UTC") is None  # type: ignore[arg-type]
    assert parse_rule(12345, NOW, tz="UTC") is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


def test_compute_next_resolves_a_weekly_rule_in_the_configured_zone() -> None:
    """Monday 08:00 Bangkok is 01:00 UTC, and a past occurrence rolls a week."""

    spec = {"kind": "weekly", "weekday": 0, "hour": 8, "minute": 0}

    assert AutomationEngine.compute_next(spec, "Asia/Bangkok", NOW) == (
        "2026-12-14T01:00:00+00:00"
    )
    assert AutomationEngine.compute_next(
        spec, "Asia/Bangkok", datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)
    ) == ("2026-12-14T01:00:00+00:00")


def test_compute_next_keeps_wall_clock_time_across_a_spring_forward() -> None:
    """A weekly 08:00 rule stays at 08:00 local when the US jumps to DST."""

    spec = {"kind": "weekly", "weekday": 0, "hour": 8, "minute": 0}

    # 2026-03-08 is the US spring-forward Sunday; Monday 03-09 08:00 is EDT.
    assert AutomationEngine.compute_next(
        spec, "America/New_York", datetime(2026, 3, 2, 13, 0, tzinfo=timezone.utc)
    ) == ("2026-03-09T12:00:00+00:00")
    assert AutomationEngine.compute_next(
        spec, "America/New_York", datetime(2026, 3, 9, 13, 0, tzinfo=timezone.utc)
    ) == ("2026-03-16T12:00:00+00:00")


def test_compute_next_shifts_a_skipped_local_time_instead_of_dropping_the_day() -> None:
    """02:30 does not exist on a spring-forward day; the rule still fires."""

    spec = {"kind": "daily", "hour": 2, "minute": 30}

    assert AutomationEngine.compute_next(
        spec, "America/New_York", datetime(2026, 3, 7, 20, 0, tzinfo=timezone.utc)
    ) == ("2026-03-08T07:30:00+00:00")


def test_compute_next_is_deterministic_for_an_ambiguous_local_time() -> None:
    """A fall-back hour resolves to its first occurrence (``fold=0``)."""

    spec = {"kind": "daily", "hour": 1, "minute": 30}

    assert AutomationEngine.compute_next(
        spec, "America/New_York", datetime(2026, 10, 31, 20, 0, tzinfo=timezone.utc)
    ) == ("2026-11-01T05:30:00+00:00")


def test_compute_next_returns_none_for_events_and_exhausted_rules() -> None:
    """Event rules have no instant, and a spent one-shot has no next run."""

    engine, _ = make_engine()

    assert engine.compute_next({"kind": "event"}, "UTC", NOW) is None
    assert (
        engine.compute_next({"kind": "once", "at": "2026-01-01T00:00:00+00:00"}, "UTC", NOW)
        is None
    )
    assert engine.compute_next({"kind": "unknown"}, "UTC", NOW) is None


def test_compute_next_respects_an_until_bound() -> None:
    """A rule whose next run is past ``until`` never fires again."""

    spec = {
        "kind": "daily",
        "hour": 9,
        "minute": 0,
        "until": "2026-12-07T10:00:00+00:00",
    }

    assert AutomationEngine.compute_next(spec, "UTC", NOW) is None


# ---------------------------------------------------------------------------
# Storage: create, dedupe, limits, lifecycle
# ---------------------------------------------------------------------------


def test_the_engine_creates_its_table_without_touching_the_shared_schema() -> None:
    """The ``automations`` table appears only when the engine is constructed."""

    db = Database(":memory:")
    db.initialize()
    before = {
        row["name"]
        for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "automations" not in before

    AutomationEngine(db, make_settings())

    after = {
        row["name"]
        for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "automations" in after
    assert before <= after


def test_create_stores_the_rule_with_the_configured_timezone() -> None:
    """A new rule records the settings zone and computes its first run."""

    engine, _ = make_engine()

    result = engine.create(7, "every monday 8am send me this week's deadlines", now=NOW)

    assert result["ok"] is True
    assert result["deduped"] is False
    rule = result["automation"]
    assert rule["owner_user_id"] == 7
    assert rule["tz"] == "Asia/Bangkok"
    assert rule["state"] == "active"
    assert rule["next_run_at"] == "2026-12-14T01:00:00+00:00"
    assert rule["scope_chat_id"] is None


def test_create_is_idempotent_for_an_identical_rule() -> None:
    """Repeating a rule returns the existing row instead of duplicating it."""

    engine, db = make_engine()
    first = engine.create(7, "every day at 9am digest", now=NOW)
    second = engine.create(7, "every day at 9am digest", now=NOW)

    assert second["ok"] is True
    assert second["deduped"] is True
    assert second["automation"]["id"] == first["automation"]["id"]
    total = db.query("SELECT COUNT(*) AS n FROM automations")[0]["n"]
    assert total == 1


def test_create_rejects_unreadable_text_with_guidance() -> None:
    """An unparsable rule fails with the usage hint, not a traceback."""

    engine, _ = make_engine()

    result = engine.create(7, "hello there", now=NOW)

    assert result["ok"] is False
    assert result["reason"] == "unparsed"
    assert result["message"] == PARSE_HINT


def test_create_rejects_an_invalid_owner() -> None:
    """An owner id is mandatory; ``None`` and booleans are refused."""

    engine, _ = make_engine()

    assert engine.create(None, "every day at 9am digest", now=NOW)["reason"] == "invalid_owner"
    assert engine.create(True, "every day at 9am digest", now=NOW)["reason"] == "invalid_owner"


def test_create_enforces_the_per_owner_cap() -> None:
    """The 21st distinct rule is refused with the limit message."""

    engine, _ = make_engine()
    for hour in range(MAX_AUTOMATIONS_PER_OWNER):
        result = engine.create(
            7, f"every day at {hour:02d}:00 digest", now=NOW
        )
        assert result["ok"] is True, result

    refused = engine.create(7, "every day at 23:00 digest", now=NOW)

    assert refused["ok"] is False
    assert refused["reason"] == "limit"


def test_the_cap_is_per_owner() -> None:
    """A second user still has room after the first user fills their quota."""

    engine, _ = make_engine()
    for hour in range(MAX_AUTOMATIONS_PER_OWNER):
        engine.create(7, f"every day at {hour:02d}:00 digest", now=NOW)

    assert engine.create(8, "every day at 09:00 digest", now=NOW)["ok"] is True


def test_list_hides_paused_rules_unless_asked() -> None:
    """Paused rules are opt-in, but failed rules stay visible."""

    engine, _ = make_engine()
    active = engine.create(7, "every day at 9am digest", now=NOW)["automation"]
    paused = engine.create(7, "every day at 10am digest", now=NOW)["automation"]
    engine.pause(paused["id"])

    visible = [rule["id"] for rule in engine.list(7)]
    everything = [rule["id"] for rule in engine.list(7, include_paused=True)]

    assert visible == [active["id"]]
    assert sorted(everything) == sorted([active["id"], paused["id"]])


def test_pause_resume_and_delete_only_accept_the_owner() -> None:
    """Another user cannot pause, resume or delete someone else's rule."""

    engine, _ = make_engine()
    rule_id = engine.create(7, "every day at 9am digest", now=NOW)["automation"]["id"]

    assert engine.pause(rule_id, owner_user_id=8)["reason"] == "not_found"
    assert engine.resume(rule_id, owner_user_id=8)["reason"] == "not_found"
    assert engine.delete(rule_id, owner_user_id=8)["reason"] == "not_found"
    assert engine.get(rule_id)["state"] == "active"

    assert engine.pause(rule_id, owner_user_id=7)["ok"] is True
    assert engine.get(rule_id)["state"] == "paused"
    assert engine.resume(rule_id, owner_user_id=7)["ok"] is True
    assert engine.get(rule_id)["state"] == "active"
    assert engine.delete(rule_id, owner_user_id=7)["ok"] is True
    assert engine.get(rule_id) is None


def test_resume_recomputes_the_next_run_from_now() -> None:
    """A rule paused past its slot fires at the next slot, not immediately."""

    engine, _ = make_engine()
    rule_id = engine.create(7, "every day at 9am digest", now=NOW)["automation"]["id"]
    engine.pause(rule_id)

    later = NOW + timedelta(days=3)
    engine.resume(rule_id, now=later)

    rule = engine.get(rule_id)
    assert rule["next_run_at"] > later.isoformat(timespec="seconds")


def test_resume_refuses_a_completed_rule() -> None:
    """A completed one-shot is finished; it must not be resurrected."""

    engine, db = make_engine()
    rule_id = engine.create(7, "in 1 hour remind me to submit", now=NOW)["automation"]["id"]
    engine.mark_run(rule_id, True, now=NOW + timedelta(hours=1))
    assert engine.get(rule_id)["state"] == "completed"

    assert engine.resume(rule_id)["reason"] == "not_allowed"


# ---------------------------------------------------------------------------
# Running: tick, mark_run, failures, expiry
# ---------------------------------------------------------------------------


def test_tick_returns_a_private_payload_for_a_due_deadline_rule() -> None:
    """A due deadline rule yields one payload addressed to the owner."""

    engine, db = make_engine()
    due = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
    store_deadline(db, 7, "Submit report", due + timedelta(days=2))
    engine.create(7, "every monday 8am send me this week's deadlines", now=NOW)

    payloads = engine.tick(due)

    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["chat_id"] == 7
    assert payload["action_kind"] == "send_deadlines_week"
    assert "Submit report" in payload["text"]


def test_tick_is_empty_before_the_rule_is_due() -> None:
    """Nothing is delivered a second before the computed instant."""

    engine, _ = make_engine()
    engine.create(7, "every monday 8am send me this week's deadlines", now=NOW)

    assert engine.tick(NOW) == []


def test_tick_skips_unconfirmed_and_distant_deadlines() -> None:
    """Only confirmed deadlines inside the window are reported."""

    engine, db = make_engine()
    due = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
    store_deadline(db, 7, "Confirmed soon", due + timedelta(days=1))
    store_deadline(db, 7, "Candidate soon", due + timedelta(days=1), status="candidate")
    store_deadline(db, 7, "Confirmed later", due + timedelta(days=30))
    store_deadline(db, 8, "Other user", due + timedelta(days=1))
    engine.create(7, "every monday 8am send me this week's deadlines", now=NOW)

    payloads = engine.tick(due)

    text = payloads[0]["text"]
    assert "Confirmed soon" in text
    assert "Candidate soon" not in text
    assert "Confirmed later" not in text
    assert "Other user" not in text


def test_tick_reports_an_empty_window_honestly() -> None:
    """With no matching deadline the message says so rather than inventing one."""

    engine, _ = make_engine()
    engine.create(7, "every monday 8am send me this week's deadlines", now=NOW)

    payloads = engine.tick(datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc))

    assert payloads[0]["text"].endswith("none")


def test_tick_returns_a_digest_with_only_the_first_sentence() -> None:
    """The digest is deterministic and carries no generated prose."""

    engine, db = make_engine()
    db.upsert_group(-100, "Class", authorized=True)
    db.add_message(
        Message(
            chat_id=-100,
            message_id=1,
            text="Exam moved to Friday. Bring a calculator and your student card.",
            date=NOW.isoformat(timespec="seconds"),
            user_id=5,
            sender_name="Lecturer",
        )
    )
    engine.create(
        -100, "every day at 9am digest", scope_chat_id=-100, now=NOW
    )

    payloads = engine.tick(datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc))

    assert len(payloads) == 1
    text = payloads[0]["text"]
    assert "Exam moved to Friday." in text
    assert "calculator" not in text
    assert "Lecturer" in text


def test_mark_run_advances_the_schedule_and_counts_the_run() -> None:
    """A successful run moves ``next_run_at`` and resets the failure streak."""

    engine, _ = make_engine()
    rule_id = engine.create(7, "every day at 9am digest", now=NOW)["automation"]["id"]

    result = engine.mark_run(rule_id, True, now=NOW + timedelta(minutes=5))

    rule = result["automation"]
    assert rule["run_count"] == 1
    assert rule["consecutive_failures"] == 0
    assert rule["last_run_at"] == "2026-12-07T09:05:00+00:00"
    assert rule["next_run_at"] == "2026-12-08T02:00:00+00:00"


def test_mark_run_completes_a_one_shot_rule() -> None:
    """A one-shot that has fired never becomes due again."""

    engine, _ = make_engine()
    rule_id = engine.create(7, "in 1 hour remind me to submit", now=NOW)["automation"]["id"]

    rule = engine.mark_run(rule_id, True, now=NOW + timedelta(hours=1))["automation"]

    assert rule["state"] == "completed"
    assert rule["next_run_at"] == ""


def test_three_consecutive_failures_park_the_rule_in_error() -> None:
    """Failures are counted, and the third one stops further attempts."""

    engine, _ = make_engine()
    rule_id = engine.create(7, "every day at 9am digest", now=NOW)["automation"]["id"]

    first = engine.mark_run(rule_id, False, "boom", now=NOW)["automation"]
    second = engine.mark_run(rule_id, False, "boom", now=NOW)["automation"]
    third = engine.mark_run(rule_id, False, "boom", now=NOW)["automation"]

    assert first["state"] == "active"
    assert first["consecutive_failures"] == 1
    assert second["consecutive_failures"] == 2
    assert third["state"] == "error"
    assert third["consecutive_failures"] == 3
    assert engine.due(NOW + timedelta(days=1)) == []


def test_a_success_resets_the_failure_streak() -> None:
    """Two failures followed by a success leave the rule healthy."""

    engine, _ = make_engine()
    rule_id = engine.create(7, "every day at 9am digest", now=NOW)["automation"]["id"]
    engine.mark_run(rule_id, False, "boom", now=NOW)
    engine.mark_run(rule_id, False, "boom", now=NOW)

    rule = engine.mark_run(rule_id, True, now=NOW)["automation"]

    assert rule["state"] == "active"
    assert rule["consecutive_failures"] == 0


def test_expire_stale_retires_a_rule_past_its_until_bound() -> None:
    """``expire_stale`` retires bounded rules and leaves open ones alone."""

    engine, _ = make_engine()
    bounded = engine.create(
        7, "every day at 9am digest until 2026-12-10", now=NOW
    )["automation"]["id"]
    open_ended = engine.create(7, "every day at 10am digest", now=NOW)["automation"]["id"]

    changed = engine.expire_stale(datetime(2026, 12, 20, tzinfo=timezone.utc))

    assert changed == 1
    assert engine.get(bounded)["state"] == "expired"
    assert engine.get(open_ended)["state"] == "active"


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def event_message(
    *,
    chat_id: int = -100,
    text: str = "",
    file_name: str | None = None,
    mime_type: str = "",
    is_bot: bool = False,
) -> SimpleNamespace:
    """Return a group message stub, optionally carrying a document."""

    document = (
        None
        if file_name is None
        else SimpleNamespace(file_name=file_name, mime_type=mime_type)
    )
    return SimpleNamespace(
        chat_id=chat_id,
        chat=SimpleNamespace(id=chat_id, type="supergroup"),
        text=text,
        caption=None,
        document=document,
        from_user=SimpleNamespace(id=5, is_bot=is_bot),
    )


def test_a_pdf_event_fires_for_a_pdf_and_ignores_chatter() -> None:
    """Only a matching document produces a payload; plain text does not."""

    engine, _ = make_engine()
    engine.create(
        7,
        "when a lecturer posts a PDF in this group tell me",
        scope_chat_id=-100,
        now=NOW,
    )

    assert engine.on_message(event_message(text="hello everyone")) == []
    assert engine.on_message(event_message(file_name="notes.txt")) == []

    payloads = engine.on_message(
        event_message(file_name="lecture.pdf", mime_type="application/pdf")
    )
    assert len(payloads) == 1
    assert payloads[0]["chat_id"] == 7
    assert payloads[0]["action_kind"] == "notify_new_document"
    assert "lecture.pdf" in payloads[0]["text"]


def test_a_pdf_event_is_scoped_to_its_group() -> None:
    """A rule created for one group ignores documents posted elsewhere."""

    engine, _ = make_engine()
    engine.create(
        7,
        "when a lecturer posts a PDF in this group tell me",
        scope_chat_id=-100,
        now=NOW,
    )

    assert engine.on_message(event_message(chat_id=-200, file_name="notes.pdf")) == []


def test_a_keyword_event_matches_case_insensitively() -> None:
    """The keyword is matched anywhere in the text, ignoring case."""

    engine, _ = make_engine()
    engine.create(7, "when someone mentions Exam tell me", scope_chat_id=-100, now=NOW)

    payloads = engine.on_message(event_message(text="the EXAM is on friday"))

    assert len(payloads) == 1
    assert "exam" in payloads[0]["text"].lower()
    assert engine.on_message(event_message(text="nothing relevant")) == []


def test_bot_authored_messages_never_trigger_automations() -> None:
    """Automations cannot chain: the bot's own messages are ignored."""

    engine, _ = make_engine()
    engine.create(7, "when someone mentions exam tell me", now=NOW)

    assert engine.on_message(event_message(text="exam", is_bot=True)) == []


def test_creating_a_rule_during_a_run_is_refused() -> None:
    """The engine refuses to create rules while it is assembling payloads."""

    engine, db = make_engine()
    store_deadline(db, 7, "Report", NOW + timedelta(days=1))
    engine.create(7, "every monday 8am send me this week's deadlines", now=NOW)

    with engine._executing():
        refused = engine.create(7, "every day at 9am digest", now=NOW)

    assert refused["ok"] is False
    assert refused["reason"] == "no_chaining"


def test_paused_event_rules_do_not_fire() -> None:
    """Pausing an event rule stops matching without deleting it."""

    engine, _ = make_engine()
    rule_id = engine.create(
        7, "when someone mentions exam tell me", now=NOW
    )["automation"]["id"]
    engine.pause(rule_id)

    assert engine.on_message(event_message(text="exam")) == []


# ---------------------------------------------------------------------------
# Handlers: commands, callbacks, job
# ---------------------------------------------------------------------------


def test_cmd_automation_creates_a_rule_and_confirms_it() -> None:
    """``/automation`` reports the new id and a readable summary."""

    engine, db = make_engine()
    services = make_services(db, engine)
    context = make_context(services)
    context.args = ["every", "monday", "8am", "send", "me", "this", "week's", "deadlines"]
    update = make_update(chat_id=7, user_id=7, text="/automation ...")

    asyncio.run(automation_handlers.cmd_automation(update, context))

    text = context.bot.send_message.await_args.kwargs["text"]
    assert "created" in text.lower()
    assert "every Monday at 08:00" in text
    assert len(engine.list(7)) == 1


def test_cmd_automation_without_arguments_explains_the_grammar() -> None:
    """An empty command shows examples instead of failing."""

    engine, db = make_engine()
    context = make_context(make_services(db, engine))
    context.args = []
    update = make_update(chat_id=7, user_id=7, text="/automation")

    asyncio.run(automation_handlers.cmd_automation(update, context))

    text = context.bot.send_message.await_args.kwargs["text"]
    assert "every monday 8am" in text


def test_cmd_automations_renders_pause_and_delete_buttons() -> None:
    """The listing carries one keyboard row per rule."""

    engine, db = make_engine()
    engine.create(7, "every day at 9am digest", now=NOW)
    context = make_context(make_services(db, engine))
    update = make_update(chat_id=7, user_id=7, text="/automations")

    asyncio.run(automation_handlers.cmd_automations(update, context))

    markup = context.bot.send_message.await_args.kwargs["reply_markup"]
    data = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert any(value.startswith("auto:pause:") for value in data)
    assert any(value.startswith("auto:delete:") for value in data)


def test_cmd_automations_explains_an_empty_list() -> None:
    """A user with no rules gets the create hint."""

    engine, db = make_engine()
    context = make_context(make_services(db, engine))
    update = make_update(chat_id=7, user_id=7, text="/automations")

    asyncio.run(automation_handlers.cmd_automations(update, context))

    assert "no automations" in context.bot.send_message.await_args.kwargs["text"].lower()


def make_callback_update(data: str, *, user_id: int = 7) -> SimpleNamespace:
    """Return a callback-query update stub whose message can be edited."""

    query = SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id, is_bot=False),
        answer=AsyncMock(return_value=True),
        edit_message_text=AsyncMock(return_value=True),
        message=SimpleNamespace(),
    )
    return SimpleNamespace(callback_query=query, effective_user=query.from_user)


def test_pause_resume_and_delete_callbacks_drive_the_engine() -> None:
    """Each button maps to the matching lifecycle transition."""

    engine, db = make_engine()
    context = make_context(make_services(db, engine))
    rule_id = engine.create(7, "every day at 9am digest", now=NOW)["automation"]["id"]

    asyncio.run(
        automation_handlers.on_automation_action(
            make_callback_update(f"auto:pause:{rule_id}"), context
        )
    )
    assert engine.get(rule_id)["state"] == "paused"

    asyncio.run(
        automation_handlers.on_automation_action(
            make_callback_update(f"auto:resume:{rule_id}"), context
        )
    )
    assert engine.get(rule_id)["state"] == "active"

    asyncio.run(
        automation_handlers.on_automation_action(
            make_callback_update(f"auto:delete:{rule_id}"), context
        )
    )
    assert engine.get(rule_id) is None


def test_a_callback_from_another_user_cannot_touch_the_rule() -> None:
    """Ownership is enforced in the handler, not only in the engine."""

    engine, db = make_engine()
    context = make_context(make_services(db, engine))
    rule_id = engine.create(7, "every day at 9am digest", now=NOW)["automation"]["id"]
    update = make_callback_update(f"auto:delete:{rule_id}", user_id=8)

    asyncio.run(automation_handlers.on_automation_action(update, context))

    assert engine.get(rule_id)["state"] == "active"
    assert "automation" in update.callback_query.answer.await_args.args[0].lower()


def test_the_callback_pattern_matches_only_automation_actions() -> None:
    """The regex must not swallow unrelated callback payloads."""

    import re

    pattern = re.compile(automation_handlers.AUTOMATION_CALLBACK_PATTERN)

    assert pattern.match("auto:pause:12")
    assert pattern.match("auto:delete:-3")
    assert pattern.match("auto:resume:0")
    assert not pattern.match("task:confirm:12")
    assert not pattern.match("auto:explode:12")
    assert not pattern.match("auto:pause:abc")


def test_automation_tick_delivers_and_marks_the_rule_ok() -> None:
    """One due rule produces one private message and one success record."""

    engine, db = make_engine()
    due = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
    store_deadline(db, 7, "Submit report", due + timedelta(days=1))
    rule_id = engine.create(
        7, "every monday 8am send me this week's deadlines", now=NOW
    )["automation"]["id"]
    context = make_context(make_services(db, engine))

    original = engine.tick
    engine.tick = lambda now=None: original(due)  # freeze the clock for the job

    asyncio.run(automation_handlers.automation_tick(context))
    engine.tick = original

    assert context.bot.send_message.await_args.kwargs["chat_id"] == 7
    assert "Submit report" in context.bot.send_message.await_args.kwargs["text"]
    assert engine.get(rule_id)["run_count"] == 1


def test_automation_tick_counts_a_delivery_failure() -> None:
    """A refused send is recorded as a failure, so it retries and counts."""

    engine, db = make_engine()
    due = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
    store_deadline(db, 7, "Submit report", due + timedelta(days=1))
    rule_id = engine.create(
        7, "every monday 8am send me this week's deadlines", now=NOW
    )["automation"]["id"]
    context = make_context(make_services(db, engine))
    context.bot.send_message = AsyncMock(side_effect=RuntimeError("blocked"))

    original = engine.tick
    engine.tick = lambda now=None: original(due)

    asyncio.run(automation_handlers.automation_tick(context))
    engine.tick = original

    rule = engine.get(rule_id)
    assert rule["consecutive_failures"] == 1
    assert rule["run_count"] == 1


def test_automation_tick_is_a_no_op_without_services() -> None:
    """A dependency-light deployment has no services and no crash."""

    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), bot_data={})

    asyncio.run(automation_handlers.automation_tick(context))

    assert context.bot.send_message.await_args_list == []


# ---------------------------------------------------------------------------
# Group routing: the delegating handler
# ---------------------------------------------------------------------------


def test_the_group_handler_delegates_text_to_on_group_text() -> None:
    """Event inspection must never swallow a normal group message."""

    engine, db = make_engine()
    context = make_context(make_services(db, engine))
    update = make_update(chat_id=-100, user_id=5, text="hello class", chat_type="group")
    calls: list[str] = []

    async def fake_group_text(update_arg: Any, context_arg: Any) -> None:
        calls.append("on_group_text")

    async def fake_document(update_arg: Any, context_arg: Any) -> None:
        calls.append("on_document")

    original_text = bot_handlers.on_group_text
    original_document = bot_handlers.on_document
    bot_handlers.on_group_text = fake_group_text
    bot_handlers.on_document = fake_document
    try:
        asyncio.run(automation_handlers.on_automation_group_message(update, context))
    finally:
        bot_handlers.on_group_text = original_text
        bot_handlers.on_document = original_document

    assert calls == ["on_group_text"]


def test_the_group_handler_delegates_documents_to_on_document() -> None:
    """A group upload reaches the study-document handler exactly once."""

    engine, db = make_engine()
    context = make_context(make_services(db, engine))
    message = SimpleNamespace(
        chat_id=-100,
        chat=SimpleNamespace(id=-100, type="supergroup"),
        text=None,
        caption="Lecture 3",
        document=SimpleNamespace(file_name="lecture.pdf", mime_type="application/pdf"),
        from_user=SimpleNamespace(id=5, is_bot=False),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        effective_user=SimpleNamespace(id=5, is_bot=False),
        effective_message=message,
    )
    calls: list[str] = []

    async def fake_group_text(update_arg: Any, context_arg: Any) -> None:
        calls.append("on_group_text")

    async def fake_document(update_arg: Any, context_arg: Any) -> None:
        calls.append("on_document")

    original_text = bot_handlers.on_group_text
    original_document = bot_handlers.on_document
    bot_handlers.on_group_text = fake_group_text
    bot_handlers.on_document = fake_document
    try:
        asyncio.run(automation_handlers.on_automation_group_message(update, context))
    finally:
        bot_handlers.on_group_text = original_text
        bot_handlers.on_document = original_document

    assert calls == ["on_document"]


def test_the_group_handler_notifies_the_owner_privately_and_still_delegates() -> None:
    """A matching document sends a private notice and the upload is still stored."""

    engine, db = make_engine()
    engine.create(
        7, "when a lecturer posts a PDF in this group tell me", scope_chat_id=-100, now=NOW
    )
    context = make_context(make_services(db, engine))
    message = SimpleNamespace(
        chat_id=-100,
        chat=SimpleNamespace(id=-100, type="supergroup"),
        text=None,
        caption="Lecture 3",
        document=SimpleNamespace(file_name="lecture.pdf", mime_type="application/pdf"),
        from_user=SimpleNamespace(id=5, is_bot=False),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        effective_user=SimpleNamespace(id=5, is_bot=False),
        effective_message=message,
    )
    calls: list[str] = []

    async def fake_document(update_arg: Any, context_arg: Any) -> None:
        calls.append("on_document")

    original_document = bot_handlers.on_document
    bot_handlers.on_document = fake_document
    try:
        asyncio.run(automation_handlers.on_automation_group_message(update, context))
    finally:
        bot_handlers.on_document = original_document

    assert context.bot.send_message.await_args.kwargs["chat_id"] == 7
    assert calls == ["on_document"]


def test_the_group_handler_delegates_even_when_the_engine_fails() -> None:
    """A broken rule must never drop a group message."""

    class Exploding:
        def on_message(self, message: Any) -> list[dict[str, Any]]:
            raise RuntimeError("boom")

    async def call(fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    services = SimpleNamespace(automations=Exploding(), call=call, db=Database(":memory:"))
    context = make_context(services)
    update = make_update(chat_id=-100, user_id=5, text="hello", chat_type="group")
    calls: list[str] = []

    async def fake_group_text(update_arg: Any, context_arg: Any) -> None:
        calls.append("on_group_text")

    original_text = bot_handlers.on_group_text
    bot_handlers.on_group_text = fake_group_text
    try:
        asyncio.run(automation_handlers.on_automation_group_message(update, context))
    finally:
        bot_handlers.on_group_text = original_text

    assert calls == ["on_group_text"]


def test_the_group_handler_is_registered_inside_the_group_slot() -> None:
    """Registration must keep the delegating handler in handler group ``0``."""

    class Recorder:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []
            self.groups: list[Any] = []

        def add_handler(self, handler: Any, group: Any = 0) -> None:
            self.handlers.append(handler)
            self.groups.append(group)

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    app = Recorder()
    bot_handlers.register_handlers(app)

    positions = [
        index
        for index, handler in enumerate(app.handlers)
        if getattr(handler, "callback", None) is automation_handlers.on_automation_group_message
    ]
    assert len(positions) == 1
    assert app.groups[positions[0]] == 0

    callbacks = [getattr(handler, "callback", None) for handler in app.handlers]
    group_index = positions[0]
    assert group_index < callbacks.index(bot_handlers.on_group_text)


def test_automation_commands_and_callback_are_registered() -> None:
    """The two commands and the callback handler reach the application."""

    from telegram.ext import CallbackQueryHandler, CommandHandler

    class Recorder:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []

        def add_handler(self, handler: Any) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    app = Recorder()
    bot_handlers.register_handlers(app)

    commands: set[str] = set()
    for handler in app.handlers:
        if isinstance(handler, CommandHandler):
            commands.update(handler.commands)
    assert {"automation", "automations"} <= commands

    assert any(
        isinstance(handler, CallbackQueryHandler)
        and handler.callback is automation_handlers.on_automation_action
        for handler in app.handlers
    )
