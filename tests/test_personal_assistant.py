"""Offline tests for the private-chat personal assistant (reply keyboard).

Every scenario runs without network access: storage is an in-memory database,
the AI client and the call transport are local fakes, and ``now`` is injected so
deadline maths is deterministic. Handlers are driven with :func:`asyncio.run`
because ``pytest-asyncio`` is not a dependency of this project.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from telegram import (
    Chat,
    Document,
    Message,
    PhotoSize,
    ReplyKeyboardMarkup,
    Update,
    User,
)

from src import automation_handlers, bot_handlers, follow_up_handlers, urgent
from src.bot_services import build_services
from src.config import Database, Settings
from src.personal_assistant import (
    BTN_IMPORTANT,
    BTN_SCHEDULE,
    BTN_SEARCH,
    BTN_SUMMARY,
    BTN_URGENT,
    MENU_BUTTONS,
    PENDING_URGENT,
    PersonalAssistant,
    is_menu_button,
    peek_pending,
    pop_pending,
    set_pending,
)

BTN_MYTASKS = urgent.BTN_MYTASKS

USER_ID = 500
BOT_ID = 999
NOW = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fakes and factories
# ---------------------------------------------------------------------------


class FakeClient:
    """Offline AI client returning a fixed JSON verdict."""

    def __init__(self, result: str = '{"priority": "normal", "urgent": false}') -> None:
        self.result = result
        self.calls = 0

    def complete(self, prompt: str) -> str:
        """Record the prompt and return the canned verdict."""

        self.calls += 1
        return self.result


class FakeTransport:
    """Offline Twilio transport recording every attempted call."""

    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, auth: Any, data: dict[str, Any], timeout: int):
        """Record the call and answer like the Twilio REST API."""

        self.calls.append({"url": url, "to": data.get("To"), "twiml": data.get("Twiml")})
        if 200 <= self.status < 300:
            return self.status, {"sid": "CA1234567890"}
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
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def configured_calls(**overrides: Any) -> Settings:
    """Return settings with every Twilio value present."""

    values: dict[str, Any] = {
        "twilio_account_sid": "AC-test-sid",
        "twilio_auth_token": "test-token",
        "twilio_from_number": "+15550001111",
        "owner_phone_number": "+15550002222",
    }
    values.update(overrides)
    return make_settings(**values)


def make_services(settings: Settings | None = None, **kwargs: Any) -> Any:
    """Build BotServices on an isolated in-memory database."""

    database = Database(":memory:")
    return build_services(
        settings or make_settings(), db=database, **kwargs
    )


def make_user(user_id: int = USER_ID) -> User:
    """Return a Telegram user."""

    return User(id=user_id, first_name="Student", is_bot=False, username="student")


def make_message(
    text: str | None = None,
    *,
    chat_type: str = "private",
    message_id: int = 1,
    photo: list[PhotoSize] | None = None,
    document: Document | None = None,
) -> Message:
    """Return a Telegram message shaped like a real private update."""

    chat = Chat(id=USER_ID, type=chat_type, title=None if chat_type == "private" else "CS101")
    return Message(
        message_id=message_id,
        date=NOW,
        chat=chat,
        from_user=make_user(),
        text=text,
        photo=photo,
        document=document,
    )


def make_context(services: Any, *, args: list[str] | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    bot = AsyncMock()
    bot.id = BOT_ID
    return SimpleNamespace(
        bot=bot,
        bot_data={"services": services},
        args=list(args or []),
        error=None,
    )


def sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text sent through the mocked bot."""

    return "".join(
        str(call.kwargs.get("text", ""))
        for call in context.bot.send_message.await_args_list
    )


def assistant_for(
    settings: Settings | None = None,
    *,
    client: Any | None = None,
    transport: Any | None = None,
    now: datetime = NOW,
) -> PersonalAssistant:
    """Build a PersonalAssistant with fakes and a fixed clock."""

    resolved = settings or make_settings()
    database = Database(":memory:")
    services = build_services(
        resolved,
        db=database,
        urgency_client=client,
        call_transport=transport,
    )
    return PersonalAssistant(
        resolved,
        database,
        services.ingestor,
        services.search,
        services.urgency,
        services.calls,
        now=now,
    )


# ---------------------------------------------------------------------------
# Keyboard contract
# ---------------------------------------------------------------------------


def test_keyboard_has_all_six_labels_and_is_persistent() -> None:
    """The reply keyboard shows the five assistant actions plus My Tasks."""

    keyboard = bot_handlers.main_menu_keyboard()

    assert isinstance(keyboard, ReplyKeyboardMarkup)
    labels = [button.text for row in keyboard.keyboard for button in row]
    assert labels == [
        BTN_URGENT,
        BTN_IMPORTANT,
        BTN_SEARCH,
        BTN_SUMMARY,
        BTN_SCHEDULE,
        BTN_MYTASKS,
    ]
    assert labels[:5] == list(MENU_BUTTONS)
    assert keyboard.is_persistent is True
    assert keyboard.resize_keyboard is True


def test_is_menu_button_matches_only_exact_labels() -> None:
    """Button detection requires an exact label, ignoring surrounding spaces."""

    assert is_menu_button(BTN_URGENT) is True
    assert is_menu_button(f"  {BTN_SEARCH}  ") is True
    assert is_menu_button("Urgent") is False
    assert is_menu_button("") is False
    assert is_menu_button(None) is False


def test_pending_actions_round_trip() -> None:
    """A pending action is stored, peeked and then consumed once."""

    bot_data: dict[str, Any] = {}
    set_pending(bot_data, USER_ID, PENDING_URGENT)

    assert peek_pending(bot_data, USER_ID) == PENDING_URGENT
    assert pop_pending(bot_data, USER_ID) == PENDING_URGENT
    assert pop_pending(bot_data, USER_ID) == ""


def test_pending_helpers_tolerate_broken_context() -> None:
    """Bookkeeping never raises on a context that cannot store state."""

    class Broken:
        def setdefault(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no storage")

        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no storage")

    broken = Broken()
    set_pending(broken, USER_ID, PENDING_URGENT)
    assert pop_pending(broken, USER_ID) == ""
    assert peek_pending(broken, USER_ID) == ""


# ---------------------------------------------------------------------------
# /start keyboard
# ---------------------------------------------------------------------------


def test_private_start_sends_the_keyboard() -> None:
    """A private /start shows the assistant keyboard."""

    services = make_services()
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_start(
            Update(update_id=1, message=make_message("/start")), context
        )
    )

    call = context.bot.send_message.await_args
    assert isinstance(call.kwargs["reply_markup"], ReplyKeyboardMarkup)
    labels = [
        button.text for row in call.kwargs["reply_markup"].keyboard for button in row
    ]
    assert labels[:5] == list(MENU_BUTTONS)
    assert labels[-1] == BTN_MYTASKS
    assert "/ask" in call.kwargs["text"]


def test_group_start_keeps_no_keyboard() -> None:
    """Group onboarding never shows the private assistant keyboard."""

    services = make_services()
    context = make_context(services)
    message = make_message("/start", chat_type="supergroup", message_id=2)

    asyncio.run(bot_handlers.cmd_start(Update(update_id=1, message=message), context))

    for call in context.bot.send_message.await_args_list:
        assert call.kwargs.get("reply_markup") is None or not isinstance(
            call.kwargs["reply_markup"], ReplyKeyboardMarkup
        )


# ---------------------------------------------------------------------------
# Urgent and important flows
# ---------------------------------------------------------------------------


def test_urgent_creates_task_with_priority_and_reminder() -> None:
    """Urgent text stores a critical task with a scheduled reminder."""

    assistant = assistant_for()
    result = assistant.handle_urgent(USER_ID, "submit lab report tomorrow 5pm")

    assert result["ok"] is True
    task = result["task"]
    assert task["owner_user_id"] == USER_ID
    assert task["urgent"] == 1
    assert task["priority"] in {"critical", "high"}
    assert result["reminders"], "a future deadline must schedule a reminder"
    assert "Urgent task saved" in result["reply"]
    assert "Deadline:" in result["reply"]


def test_important_task_is_not_escalated() -> None:
    """An important task is stored without any call attempt."""

    transport = FakeTransport()
    assistant = assistant_for(configured_calls(), transport=transport)

    result = assistant.handle_important(USER_ID, "prepare slides for Friday 9am")

    assert result["ok"] is True
    assert result["task"]["priority"] in {"normal", "high"}
    assert result["call"] is None
    assert transport.calls == []
    assert "Important task saved" in result["reply"]


def test_urgent_without_text_asks_for_details() -> None:
    """An empty urgent request explains what to send instead of storing junk."""

    assistant = assistant_for()
    result = assistant.handle_urgent(USER_ID, "   ")

    assert result["ok"] is False
    assert "send the task text" in result["reply"].lower()


def test_critical_urgent_places_one_call_when_configured() -> None:
    """A critical task places exactly one call and records the attempt."""

    transport = FakeTransport()
    assistant = assistant_for(configured_calls(), transport=transport)

    result = assistant.handle_urgent(USER_ID, "emergency submit now 2026-11-29 18:00")

    assert result["call"] is not None
    assert result["call_state"] == "placed"
    assert len(transport.calls) == 1
    assert transport.calls[0]["to"] == "+15550002222"
    assert "JumnuyBot" in transport.calls[0]["twiml"]
    assert "Call placed" in result["reply"]

    stored = assistant.db.get_assignment(result["assignment_id"])
    assert stored is not None
    assert stored["call_placed"] == 1
    assert stored["last_call_at"]


def test_rate_limit_blocks_the_second_call() -> None:
    """The hourly limit stops a second escalation within the window."""

    transport = FakeTransport()
    assistant = assistant_for(
        configured_calls(call_rate_limit_per_hour=1), transport=transport
    )

    first = assistant.handle_urgent(USER_ID, "emergency submit now 2026-11-29 18:00")
    second = assistant.handle_urgent(USER_ID, "another emergency now 2026-11-29 19:00")

    assert first["call_state"] == "placed"
    assert second["call_state"] == "rate-limited"
    assert len(transport.calls) == 1
    assert "hourly call limit" in second["reply"]


def test_unconfigured_calls_dry_run_without_transport() -> None:
    """Without Twilio credentials no transport call is made and the reply says so."""

    transport = FakeTransport()
    assistant = assistant_for(make_settings(), transport=transport)

    result = assistant.handle_urgent(USER_ID, "emergency submit now 2026-11-29 18:00")

    assert transport.calls == []
    assert result["call"] is None
    assert "not configured" in result["reply"]


def test_failed_call_is_reported_without_secrets() -> None:
    """A rejected provider call is surfaced as a failure, never a crash."""

    transport = FakeTransport(status=500)
    assistant = assistant_for(configured_calls(), transport=transport)

    result = assistant.handle_urgent(USER_ID, "emergency submit now 2026-11-29 18:00")

    assert result["call_state"] == "failed"
    assert "Call failed" in result["reply"]
    assert "test-token" not in result["reply"]


def test_ai_verdict_is_used_when_available() -> None:
    """An AI verdict contributes to the decision when it parses."""

    client = FakeClient('{"priority": "high", "urgent": true, "reason": "exam soon"}')
    assistant = assistant_for(client=client)

    result = assistant.handle_important(USER_ID, "exam review session 2026-11-30 09:00")

    assert client.calls == 1
    assert result["verdict"].used_ai is True
    assert result["verdict"].priority in {"high", "critical"}


# ---------------------------------------------------------------------------
# Search and media
# ---------------------------------------------------------------------------


def test_search_finds_text_and_media_with_links() -> None:
    """Search returns numbered hits with t.me links and file markers."""

    assistant = assistant_for()
    assistant.db.set_group_authorized(USER_ID, True)
    assistant.ingestor.ingest(
        USER_ID,
        1,
        "lab report submission instructions",
        NOW.isoformat(),
        require_authorization=False,
    )
    assistant.ingestor.ingest(
        USER_ID,
        2,
        "",
        NOW.isoformat(),
        media={"media_type": "document", "file_name": "lab-report.pdf", "file_id": "F1"},
        require_authorization=False,
    )

    text_hits = assistant.handle_search(USER_ID, "lab report")
    assert "Matches for" in text_hits["reply"]
    assert "https://t.me/c/500/1" in text_hits["reply"]

    media_hits = assistant.handle_search(USER_ID, "lab-report.pdf")
    assert media_hits["lines"]
    assert any("[file: lab-report.pdf]" in line for line in media_hits["lines"])


def test_search_without_matches_says_so() -> None:
    """An empty archive produces an explicit no-match reply."""

    assistant = assistant_for()
    result = assistant.handle_search(USER_ID, "zebra volleyball")

    assert result["ok"] is True
    assert result["lines"] == []
    assert "No stored message or file matches" in result["reply"]


def test_search_without_query_asks_for_keywords() -> None:
    """A blank query asks what to look for."""

    assistant = assistant_for()
    result = assistant.handle_search(USER_ID, "  ")

    assert result["ok"] is False
    assert "looking for" in result["reply"].lower()


# ---------------------------------------------------------------------------
# Recap and scheduling
# ---------------------------------------------------------------------------


def test_recap_counts_messages_lists_tasks_and_stamps_user() -> None:
    """Recap summarizes the window, lists tasks and records the timestamp."""

    assistant = assistant_for()
    assistant.ingestor.ingest(
        USER_ID, 1, "lecture moved to Thursday", NOW.isoformat(), require_authorization=False
    )
    assistant.schedule(USER_ID, "pay tuition 2026-12-10 09:00")

    result = assistant.recap(USER_ID)

    assert "Messages: 1" in result["reply"]
    assert "pay tuition" in result["reply"]
    assert "lecture moved" in result["reply"]
    user = assistant.db.get_user(USER_ID)
    assert user is not None
    assert user["last_recap_at"]


def test_recap_nudges_when_nothing_is_scheduled() -> None:
    """An empty archive nudges the user toward the schedule button."""

    assistant = assistant_for()
    result = assistant.recap(USER_ID)

    assert "Open tasks: none" in result["reply"]
    assert "Nothing is scheduled" in result["reply"]


def test_schedule_parses_deadline_and_sets_reminders() -> None:
    """Scheduling stores the task with its parsed deadline and reminders."""

    assistant = assistant_for()
    result = assistant.schedule(USER_ID, "final project 2026-12-04 17:00")

    assert result["ok"] is True
    assert result["deadline"] is not None
    assert result["reminders"]
    assert "Scheduled #" in result["reply"]
    stored = assistant.db.get_assignment(result["assignment_id"])
    assert stored is not None
    assert stored["due_date"].startswith("2026-12-04")


def test_schedule_rejects_text_without_a_deadline() -> None:
    """Text with no recognizable date is refused with the accepted formats."""

    assistant = assistant_for()
    result = assistant.schedule(USER_ID, "do the thing soonish")

    assert result["ok"] is False
    assert "could not find a date" in result["reply"]


def test_list_schedule_and_complete_task() -> None:
    """Tasks are listed by urgency and can be marked done."""

    assistant = assistant_for()
    created = assistant.schedule(USER_ID, "essay 2026-12-20 23:59")

    listed = assistant.list_schedule(USER_ID)
    assert f"#{created['assignment_id']}" in listed["reply"]

    done = assistant.complete_task(USER_ID, created["assignment_id"])
    assert done["ok"] is True
    assert assistant.list_schedule(USER_ID)["reply"].startswith("No tasks scheduled")

    other = assistant.complete_task(USER_ID + 1, created["assignment_id"])
    assert other["ok"] is False


# ---------------------------------------------------------------------------
# Reminder tick
# ---------------------------------------------------------------------------


def test_tick_marks_reminders_sent_and_notifies_once() -> None:
    """A due reminder is delivered once and then never repeats."""

    assistant = assistant_for()
    assistant.schedule(USER_ID, "hand in essay 2026-11-30 10:00")

    later = NOW + timedelta(days=1)
    first = assistant.tick(later)
    second = assistant.tick(later)

    assert first, "the reminder must come due"
    assert second == []
    assert all(item["chat_id"] == USER_ID for item in first)
    assert "Reminder: hand in essay" in first[0]["text"]


def test_tick_escalates_at_most_once_per_task() -> None:
    """A due urgent task triggers a single call even across repeated ticks."""

    transport = FakeTransport()
    assistant = assistant_for(configured_calls(), transport=transport)
    result = assistant.handle_urgent(USER_ID, "emergency submit 2026-11-29 18:00")

    # The immediate triage already called once, so reset the record to prove the
    # tick path also calls at most once.
    assistant.db.update_assignment(result["assignment_id"], call_placed=0, last_call_at="")
    transport.calls.clear()

    assistant.tick(NOW + timedelta(days=2))
    assistant.tick(NOW + timedelta(days=2))

    assert len(transport.calls) == 1


def test_tick_without_due_reminders_is_empty() -> None:
    """Nothing due means no notifications and no calls."""

    transport = FakeTransport()
    assistant = assistant_for(configured_calls(), transport=transport)

    assert assistant.tick(NOW) == []
    assert transport.calls == []


# ---------------------------------------------------------------------------
# Handler routing
# ---------------------------------------------------------------------------


def test_pressing_urgent_then_sending_text_runs_triage() -> None:
    """The two-step button flow stores the task on the second message."""

    services = make_services()
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_private_message(
            Update(update_id=1, message=make_message(BTN_URGENT, message_id=1)), context
        )
    )
    prompt = sent_text(context)
    assert "Send the urgent task" in prompt
    assert peek_pending(context.bot_data, USER_ID) == PENDING_URGENT

    asyncio.run(
        bot_handlers.on_private_message(
            Update(
                update_id=2,
                message=make_message("submit lab report tomorrow 5pm", message_id=2),
            ),
            context,
        )
    )

    text = sent_text(context)
    assert "Urgent task saved" in text
    assert pop_pending(context.bot_data, USER_ID) == ""
    assert len(services.db.list_tasks(user_id=USER_ID)) == 1


def test_pressing_button_with_inline_argument_acts_immediately() -> None:
    """A label followed by text skips the pending step."""

    services = make_services()
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_private_message(
            Update(
                update_id=1,
                message=make_message(f"{BTN_SCHEDULE} essay 2026-12-20 23:59"),
            ),
            context,
        )
    )

    assert "Scheduled #" in sent_text(context)
    assert len(services.db.list_tasks(user_id=USER_ID)) == 1


def test_every_assistant_reply_keeps_the_keyboard() -> None:
    """Assistant replies always re-attach the reply keyboard."""

    services = make_services()
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_private_message(
            Update(update_id=1, message=make_message(BTN_SUMMARY)), context
        )
    )

    for call in context.bot.send_message.await_args_list:
        assert isinstance(call.kwargs.get("reply_markup"), ReplyKeyboardMarkup)


def test_question_message_searches_the_archive() -> None:
    """A plain question is routed to search, not to the scheduler."""

    services = make_services()
    services.ingestor.ingest(
        USER_ID,
        1,
        "the exam is in room 204",
        NOW.isoformat(),
        require_authorization=False,
    )
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_private_message(
            Update(update_id=1, message=make_message("when is the exam?")), context
        )
    )

    assert "Matches for" in sent_text(context)


def test_message_with_deadline_is_scheduled_automatically() -> None:
    """Text containing a date is scheduled without pressing a button."""

    services = make_services()
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_private_message(
            Update(update_id=1, message=make_message("group meeting 2026-12-02 14:00")),
            context,
        )
    )

    assert "Scheduled #" in sent_text(context)


def test_plain_text_without_deadline_gets_the_hint() -> None:
    """Unrecognized text replies with the button hint instead of guessing.

    Free-form chat answers such text by default; this pins the old menu-hint
    behaviour to ``CHAT_FREE_TEXT=0`` so both routes stay covered.
    """

    services = make_services(make_settings(chat_free_text=False))
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_private_message(
            Update(update_id=1, message=make_message("hello there")), context
        )
    )

    text = sent_text(context)
    for label in MENU_BUTTONS:
        assert label in text


def test_media_only_message_is_ingested_and_acknowledged() -> None:
    """A photo without a caption is stored and can be found by search."""

    services = make_services()
    context = make_context(services)
    photo = [
        PhotoSize(file_id="small", file_unique_id="u1", width=90, height=90, file_size=900),
        PhotoSize(file_id="large", file_unique_id="u2", width=800, height=800, file_size=9000),
    ]

    asyncio.run(
        bot_handlers.on_private_message(
            Update(update_id=1, message=make_message(None, photo=photo)), context
        )
    )

    assert "Saved this photo" in sent_text(context)
    stored = services.db.list_messages(USER_ID)
    assert len(stored) == 1
    assert stored[0].media_type == "photo"
    assert stored[0].file_id == "large"
    assert "[photo]" in stored[0].text


def test_document_message_carries_its_file_name() -> None:
    """A document keeps its file name so search can match it."""

    services = make_services()
    context = make_context(services)
    document = Document(
        file_id="doc-1",
        file_unique_id="du-1",
        file_name="syllabus.pdf",
        mime_type="application/pdf",
        file_size=2048,
    )

    asyncio.run(
        bot_handlers.on_private_message(
            Update(update_id=1, message=make_message(None, document=document)), context
        )
    )

    stored = services.db.list_messages(USER_ID)
    assert stored[0].file_name == "syllabus.pdf"
    assert "syllabus.pdf" in stored[0].text


# ---------------------------------------------------------------------------
# Commands and reminder delivery
# ---------------------------------------------------------------------------


def test_command_aliases_forward_arguments() -> None:
    """Command aliases reach the same assistant actions."""

    services = make_services()
    context = make_context(services, args=["essay", "2026-12-20", "23:59"])

    asyncio.run(
        bot_handlers.cmd_schedule(
            Update(update_id=1, message=make_message("/schedule essay")), context
        )
    )

    assert "Scheduled #" in sent_text(context)
    assert len(services.db.list_tasks(user_id=USER_ID)) == 1


def test_command_without_arguments_shows_the_prompt() -> None:
    """A bare command explains what to send next."""

    services = make_services()
    context = make_context(services, args=[])

    asyncio.run(
        bot_handlers.cmd_urgent(
            Update(update_id=1, message=make_message("/urgent")), context
        )
    )

    assert "Send the urgent task" in sent_text(context)


def test_done_command_requires_a_numeric_id() -> None:
    """``/done`` refuses non-numeric arguments with a usage line."""

    services = make_services()
    context = make_context(services, args=["abc"])

    asyncio.run(
        bot_handlers.cmd_done(Update(update_id=1, message=make_message("/done abc")), context)
    )

    assert "Usage: /done" in sent_text(context)


def test_reminder_tick_delivers_notifications() -> None:
    """The tick handler sends every due reminder to its owner."""

    services = make_services()
    services.assistant = PersonalAssistant(
        services.settings,
        services.db,
        services.ingestor,
        services.search,
        services.urgency,
        services.calls,
        now=NOW + timedelta(days=1),
    )
    services.assistant.schedule(USER_ID, "hand in essay 2026-11-30 10:00", now=NOW)
    context = make_context(services)

    asyncio.run(
        bot_handlers.reminder_tick(
            SimpleNamespace(bot=context.bot, bot_data={"services": services}, args=[])
        )
    )

    assert "Reminder: hand in essay" in sent_text(context)


def test_reminder_tick_tolerates_missing_services() -> None:
    """A context without services is a silent no-op."""

    bot = AsyncMock()
    asyncio.run(
        bot_handlers.reminder_tick(SimpleNamespace(bot=bot, bot_data={}, args=[]))
    )

    assert bot.send_message.await_args_list == []


def test_register_handlers_schedules_job_only_with_a_queue() -> None:
    """The reminder job is registered only when a job queue exists."""

    class FakeQueue:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, int, int]] = []

        def run_repeating(self, callback: Any, interval: int, first: int) -> None:
            self.calls.append((callback, interval, first))

    class WithQueue(bot_handlers.FakeApplication if hasattr(bot_handlers, "FakeApplication") else object):
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []
            self.job_queue = FakeQueue()

        def add_handler(self, handler: Any) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    with_queue = WithQueue()
    bot_handlers.register_handlers(with_queue)
    assert with_queue.job_queue.calls == [
        (bot_handlers.reminder_tick, 60, 10),
        (follow_up_handlers.followup_tick, 300, 20),
        (automation_handlers.automation_tick, 300, 30),
        (bot_handlers.retention_tick, 86400, 600),
    ]

    class WithoutQueue:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []

        def add_handler(self, handler: Any) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    without_queue = WithoutQueue()
    bot_handlers.register_handlers(without_queue)
    assert not hasattr(without_queue, "job_queue")


def test_private_handler_is_registered_before_the_group_handler() -> None:
    """Private messages must be matched before group chatter."""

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

    message_handlers = [
        handler
        for handler in app.handlers
        if isinstance(handler, bot_handlers.MessageHandler)
    ]
    callbacks = [handler.callback for handler in message_handlers]
    assert callbacks.index(bot_handlers.on_private_message) < callbacks.index(
        bot_handlers.on_group_text
    )
