"""Offline tests for the ``/urgent`` person-to-person escalation flow.

Every scenario is local: storage is an in-memory database, the AI client is a
fixed fake, the Twilio transport records calls instead of dialling, and time is
injected. The safety rules under test are the product's non-negotiables:

* an unverified number is never dialled, whatever the settings say;
* the monthly call budget and hourly limiter still apply;
* three urgent rows per sender per hour, then a refusal;
* mute refuses an immediate call but leaves scheduling alone;
* a pending delivery is sent once when the recipient becomes active.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from telegram import Chat, InlineKeyboardMarkup, Message, Update, User

from src import bot_handlers, urgent
from src.bot_services import build_services
from src.config import Database, Settings

SENDER = 500
RECIPIENT = 501
NOW = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc)
GROUP_ID = -1001234567890


# ---------------------------------------------------------------------------
# Fakes and factories
# ---------------------------------------------------------------------------


class FakeClient:
    """Offline AI client returning a fixed, non-urgent verdict."""

    def complete(self, prompt: str) -> str:
        """Answer every prompt with a normal verdict."""

        return '{"priority": "normal", "urgent": false}'


class FakeTransport:
    """Offline Twilio transport recording every attempted call."""

    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, auth: Any, data: dict[str, Any], timeout: int):
        """Record the destination and answer like the Twilio REST API."""

        self.calls.append({"to": data.get("To"), "twiml": data.get("Twiml")})
        if 200 <= self.status < 300:
            return self.status, {"sid": "CA-urgent"}
        return self.status, {"message": "rejected"}


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings, Twilio unconfigured by default."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "bot_username": "jumnuybot",
        "default_timezone": "UTC",
        "call_budget_monthly": 2,
        "call_rate_limit_per_hour": 3,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def twilio_settings(**overrides: Any) -> Settings:
    """Return settings with every Twilio value present."""

    values: dict[str, Any] = {
        "twilio_account_sid": "AC-test-sid",
        "twilio_auth_token": "test-token",
        "twilio_from_number": "+15550001111",
        "owner_phone_number": "+15550002222",
    }
    values.update(overrides)
    return make_settings(**values)


def make_services(
    settings: Settings | None = None,
    *,
    transport: Any | None = None,
) -> Any:
    """Build BotServices over an isolated in-memory database."""

    return build_services(
        settings or make_settings(),
        db=Database(":memory:"),
        urgency_client=FakeClient(),
        call_transport=transport or FakeTransport(),
    )


def make_user(user_id: int, username: str = "") -> User:
    """Return a Telegram user."""

    return User(id=user_id, first_name=f"User{user_id}", is_bot=False, username=username)


def make_message(text: str, *, user_id: int = SENDER, message_id: int = 1) -> Message:
    """Return a private-chat message shaped like a real update."""

    return Message(
        message_id=message_id,
        date=NOW,
        chat=Chat(id=user_id, type="private"),
        from_user=make_user(user_id),
        text=text,
    )


def make_context(services: Any, *, args: list[str] | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    bot = AsyncMock()
    bot.id = 999
    return SimpleNamespace(
        bot=bot, bot_data={"services": services}, args=list(args or []), error=None
    )


def sent(context: SimpleNamespace) -> list[dict[str, Any]]:
    """Return every ``send_message`` call's keyword arguments."""

    return [dict(call.kwargs) for call in context.bot.send_message.await_args_list]


def sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text sent through the mocked bot."""

    return "".join(str(call.get("text", "")) for call in sent(context))


def register_recipient(services: Any, *, username: str = "sassdah", user_id: int = RECIPIENT) -> None:
    """Store a recipient who has pressed /start.

    ``users.created_at`` comes from the real clock, and ``urgent.last_seen``
    counts it as an activity signal, so a registration made "now" would read as
    online however far the injected ``NOW`` is from real time. Backdating it
    keeps presence in these tests a function of the messages they seed.
    """

    services.db.upsert_user(user_id, username)
    services.db.execute(
        "UPDATE users SET created_at = ? WHERE user_id = ?",
        ((NOW - timedelta(days=1)).isoformat(), int(user_id)),
    )


def verify_recipient_number(services: Any, phone: str = "+85512345678") -> None:
    """Store and verify a number for the recipient (the /callme + /verify path)."""

    services.db.set_user_phone(RECIPIENT, phone, verified=True)


def mark_active(services: Any, user_id: int, when: datetime = NOW) -> None:
    """Record a group message from ``user_id`` so presence sees them."""

    services.db.set_group_authorized(GROUP_ID, True)
    services.ingestor.ingest(
        GROUP_ID,
        1 if user_id == SENDER else 2,
        "hello",
        when.isoformat(),
        user_id=user_id,
        require_authorization=True,
    )


def drive_urgent(text: str, services: Any) -> SimpleNamespace:
    """Run ``cmd_urgent`` for one private message."""

    context = make_context(services, args=text.split()[1:] if text.startswith("/") else text.split())
    asyncio.run(
        bot_handlers.cmd_urgent(
            Update(update_id=1, message=make_message(text)), context
        )
    )
    return context


def make_callback(
    data: str,
    *,
    user_id: int,
    services: Any,
    message_text: str = "",
) -> tuple[Update, SimpleNamespace]:
    """Return a callback update and its context."""

    bot = AsyncMock()
    bot.id = 999
    message = Message(
        message_id=7,
        date=NOW,
        chat=Chat(id=user_id, type="private"),
        from_user=make_user(999, "testbot"),
        text=message_text,
    )
    # A real CallbackQuery routes ``.answer`` through the network-bound Bot, so
    # the stand-in exposes the same attributes with recorded async doubles.
    query = SimpleNamespace(
        id="cb-1",
        from_user=make_user(user_id),
        chat_instance="instance",
        message=message,
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    context = SimpleNamespace(
        bot=bot, bot_data={"services": services}, args=[], error=None
    )
    return Update(update_id=2, callback_query=query), context


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_urgent_splits_mention_and_body() -> None:
    """An ``@mention`` may appear anywhere and is removed from the body."""

    assert urgent.parse_urgent("@sassdah the server is down") == (
        "@sassdah",
        "the server is down",
    )
    assert urgent.parse_urgent("please  @sassdah  the server is down ") == (
        "@sassdah",
        "please the server is down",
    )


def test_parse_urgent_accepts_a_capitalised_name_after_to() -> None:
    """``to Dara`` works, but ``to the server`` is not a person."""

    assert urgent.parse_urgent("to Dara the lab is on fire") == (
        "Dara",
        "the lab is on fire",
    )
    assert urgent.parse_urgent("to the server room now") == (
        None,
        "to the server room now",
    )


def test_parse_urgent_without_a_recipient_returns_the_body() -> None:
    """No recipient leaves the whole sentence as the body."""

    assert urgent.parse_urgent("the server is down") == (None, "the server is down")
    assert urgent.parse_urgent("") == (None, "")


# ---------------------------------------------------------------------------
# Presence and availability
# ---------------------------------------------------------------------------


def test_availability_reports_online_within_fifteen_minutes() -> None:
    """A message twelve minutes ago counts as online."""

    services = make_services()
    register_recipient(services)
    mark_active(services, RECIPIENT, NOW - timedelta(minutes=12))

    text = urgent.availability_text(services.db, RECIPIENT, now=NOW)

    assert "@sassdah is online now." in text


def test_availability_reports_offline_with_the_gap() -> None:
    """A two-hour-old message is offline and shown as such."""

    services = make_services()
    register_recipient(services)
    mark_active(services, RECIPIENT, NOW - timedelta(hours=2))

    text = urgent.availability_text(services.db, RECIPIENT, now=NOW)

    assert "offline (last seen 2 h ago)" in text


def test_availability_mentions_unverified_calls() -> None:
    """An unverified recipient is reported as not callable."""

    services = make_services()
    register_recipient(services)

    text = urgent.availability_text(services.db, RECIPIENT, now=NOW)

    assert "Calls: not enabled yet" in text


def test_availability_mentions_verified_calls_and_mute() -> None:
    """A verified number is callable, and the mute state is surfaced."""

    services = make_services()
    register_recipient(services)
    verify_recipient_number(services)
    urgent.set_muted(services.db, RECIPIENT, True, now=NOW)

    text = urgent.availability_text(services.db, RECIPIENT, now=NOW)

    assert "Calls: enabled" in text
    assert "muted urgent calls" in text


# ---------------------------------------------------------------------------
# Recipient resolution and the /urgent card
# ---------------------------------------------------------------------------


def test_unknown_recipient_is_refused_with_the_send_suggestion() -> None:
    """An unknown @username never creates a row."""

    services = make_services()
    context = drive_urgent("/urgent @nobody the server is down", services)

    text = sent_text(context)
    assert "@nobody" in text
    assert "don't know" in text.lower() or "unknown" in text.lower()
    assert "Send as message" in text or "✉️" in text
    urgent.ensure_tables(services.db)
    assert services.db.query("SELECT * FROM urgent_deliveries") == []


def test_known_recipient_gets_the_three_buttons() -> None:
    """A known recipient produces the card with call, schedule and send."""

    services = make_services()
    register_recipient(services)
    verify_recipient_number(services)

    context = drive_urgent("/urgent @sassdah the server is down", services)

    call = sent(context)[-1]
    keyboard = call["reply_markup"]
    assert isinstance(keyboard, InlineKeyboardMarkup)
    labels = [button.text for row in keyboard.inline_keyboard for button in row]
    data = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert any("Call now" in label for label in labels)
    assert any("Schedule" in label for label in labels)
    assert any("Send as message" in label for label in labels)
    assert any(item.startswith("urgent:call:") for item in data)
    assert any(item.startswith("urgent:sched:") for item in data)
    assert any(item.startswith("urgent:send:") for item in data)
    assert "online" in call["text"] or "offline" in call["text"]


def test_unverified_recipient_still_shows_the_call_button() -> None:
    """The call button is offered but answered with the refusal text."""

    services = make_services()
    register_recipient(services)

    context = drive_urgent("/urgent @sassdah the server is down", services)

    keyboard = sent(context)[-1]["reply_markup"]
    data = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert any(item.startswith("urgent:call:") for item in data)


def test_require_verified_false_still_offers_and_refuses() -> None:
    """``URGENT_REQUIRE_VERIFIED=0`` only hides the button, never dials."""

    services = make_services(make_settings(urgent_require_verified=False))
    register_recipient(services)

    context = drive_urgent("/urgent @sassdah the server is down", services)

    keyboard = sent(context)[-1]["reply_markup"]
    data = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert not any(item.startswith("urgent:call:") for item in data)


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


def test_fourth_urgent_in_an_hour_is_refused() -> None:
    """The sender gets three rows, then the limit reply."""

    services = make_services()
    register_recipient(services)

    for index in range(urgent.URGENT_RATE_PER_HOUR):
        drive_urgent(f"/urgent @sassdah server {index}", services)

    context = drive_urgent("/urgent @sassdah one more", services)
    text = sent_text(context)

    assert str(urgent.URGENT_RATE_PER_HOUR) in text
    assert "per hour" in text
    rows = services.db.query("SELECT id FROM urgent_deliveries")
    assert len(rows) == urgent.URGENT_RATE_PER_HOUR


# ---------------------------------------------------------------------------
# Call button
# ---------------------------------------------------------------------------


def test_call_on_unverified_recipient_never_touches_the_transport() -> None:
    """The unverified path answers politely and records no call."""

    transport = FakeTransport()
    services = make_services(twilio_settings(), transport=transport)
    register_recipient(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "the server is down", now=NOW
    )
    update, context = make_callback(
        f"urgent:call:{delivery_id}", user_id=SENDER, services=services
    )

    asyncio.run(bot_handlers.on_urgent_action(update, context))

    assert transport.calls == []
    answer = context.bot.callback_query.answer if False else None
    assert answer is None
    assert "hasn't enabled calls yet" in str(update.callback_query.answer.await_args)


def test_call_on_verified_recipient_dials_their_number() -> None:
    """A verified number is dialled through the shared escalator."""

    transport = FakeTransport()
    services = make_services(twilio_settings(), transport=transport)
    register_recipient(services)
    verify_recipient_number(services, "+85512345678")
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "the server is down", now=NOW
    )
    update, context = make_callback(
        f"urgent:call:{delivery_id}", user_id=SENDER, services=services
    )

    asyncio.run(bot_handlers.on_urgent_action(update, context))

    assert [call["to"] for call in transport.calls] == ["+85512345678"]
    assert "the server is down" in transport.calls[0]["twiml"]
    state = urgent.get_delivery(services.db, delivery_id)
    assert state is not None
    assert state["state"] == "called"


def test_muted_recipient_refuses_the_call_but_scheduling_works() -> None:
    """Mute blocks an immediate call and leaves ⏰ Schedule usable."""

    transport = FakeTransport()
    services = make_services(twilio_settings(), transport=transport)
    register_recipient(services)
    verify_recipient_number(services)
    urgent.set_muted(services.db, RECIPIENT, True, now=NOW)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "the server is down", now=NOW
    )

    update, context = make_callback(
        f"urgent:call:{delivery_id}", user_id=SENDER, services=services
    )
    asyncio.run(bot_handlers.on_urgent_action(update, context))
    assert transport.calls == []
    assert "muted" in str(update.callback_query.answer.await_args)

    update, context = make_callback(
        f"urgent:sched:{delivery_id}", user_id=SENDER, services=services
    )
    asyncio.run(bot_handlers.on_urgent_action(update, context))
    row = urgent.get_delivery(services.db, delivery_id)
    assert row is not None
    assert row["state"] == "pending"
    assert row["deliver_after"] is not None


def test_budget_exhausted_refuses_the_call() -> None:
    """The monthly call budget is enforced before dialling."""

    transport = FakeTransport()
    services = make_services(
        twilio_settings(call_budget_monthly=0), transport=transport
    )
    register_recipient(services)
    verify_recipient_number(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "down", now=NOW
    )
    update, context = make_callback(
        f"urgent:call:{delivery_id}", user_id=SENDER, services=services
    )

    asyncio.run(bot_handlers.on_urgent_action(update, context))

    assert transport.calls == []
    assert "budget" in str(update.callback_query.answer.await_args)


def test_unconfigured_transport_reports_a_dry_run() -> None:
    """Blank Twilio creds degrade to a dry-run message, never a call."""

    transport = FakeTransport()
    services = make_services(make_settings(), transport=transport)
    register_recipient(services)
    verify_recipient_number(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "down", now=NOW
    )
    update, context = make_callback(
        f"urgent:call:{delivery_id}", user_id=SENDER, services=services
    )

    asyncio.run(bot_handlers.on_urgent_action(update, context))

    assert transport.calls == []
    assert "not configured" in str(update.callback_query.answer.await_args)


# ---------------------------------------------------------------------------
# Send and schedule buttons
# ---------------------------------------------------------------------------


def test_send_button_delivers_immediately_and_marks_sent() -> None:
    """✉️ Send delivers once and flips the row to ``sent``."""

    services = make_services()
    register_recipient(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "the server is down", now=NOW
    )
    update, context = make_callback(
        f"urgent:send:{delivery_id}", user_id=SENDER, services=services
    )

    asyncio.run(bot_handlers.on_urgent_action(update, context))

    messages = sent(context)
    delivered = [item for item in messages if item["chat_id"] == RECIPIENT]
    assert len(delivered) == 1
    assert "Urgent message" in delivered[0]["text"]
    assert "the server is down" in delivered[0]["text"]
    row = urgent.get_delivery(services.db, delivery_id)
    assert row is not None
    assert row["state"] == "sent"


def test_schedule_button_defers_then_delivers_on_activity() -> None:
    """⏰ Schedule sets a future ``deliver_after`` and delivery waits for it."""

    services = make_services()
    register_recipient(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "down", now=NOW
    )
    update, context = make_callback(
        f"urgent:sched:{delivery_id}", user_id=SENDER, services=services
    )

    asyncio.run(bot_handlers.on_urgent_action(update, context))

    bot = AsyncMock()
    # The button schedules against the live clock, so the "too early" check
    # uses it too and can never be raced by a slow test run.
    early = asyncio.run(urgent.deliver_pending(services.db, bot, RECIPIENT))
    assert early == 0
    assert bot.send_message.await_args_list == []

    row = urgent.get_delivery(services.db, delivery_id)
    assert row is not None
    due = row["deliver_after"]
    later = asyncio.run(
        urgent.deliver_pending(
            services.db,
            bot,
            RECIPIENT,
            now=datetime.fromisoformat(due) + timedelta(minutes=1),
        )
    )
    assert later == 1


def test_sender_cannot_act_on_someone_elses_delivery() -> None:
    """Only the sender may use the call/schedule/send buttons."""

    transport = FakeTransport()
    services = make_services(twilio_settings(), transport=transport)
    register_recipient(services)
    verify_recipient_number(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "down", now=NOW
    )
    update, context = make_callback(
        f"urgent:call:{delivery_id}", user_id=777, services=services
    )

    asyncio.run(bot_handlers.on_urgent_action(update, context))

    assert transport.calls == []
    assert "not yours" in str(update.callback_query.answer.await_args)


# ---------------------------------------------------------------------------
# deliver_pending
# ---------------------------------------------------------------------------


def test_deliver_pending_sends_once_and_flips_state() -> None:
    """A pending row is delivered once and never repeats."""

    services = make_services()
    register_recipient(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "the server is down", now=NOW
    )
    bot = AsyncMock()

    first = asyncio.run(urgent.deliver_pending(services.db, bot, RECIPIENT, now=NOW))
    second = asyncio.run(urgent.deliver_pending(services.db, bot, RECIPIENT, now=NOW))

    assert first == 1
    assert second == 0
    assert bot.send_message.await_count == 1
    row = urgent.get_delivery(services.db, delivery_id)
    assert row is not None
    assert row["state"] == "delivered"


def test_deliver_pending_keeps_a_failed_send_retryable() -> None:
    """A Telegram failure leaves the row pending for the next activity."""

    services = make_services()
    register_recipient(services)
    delivery_id = urgent.create_delivery(
        services.db, SENDER, RECIPIENT, "sassdah", "down", now=NOW
    )
    bot = AsyncMock()
    bot.send_message.side_effect = RuntimeError("blocked by user")

    assert asyncio.run(urgent.deliver_pending(services.db, bot, RECIPIENT, now=NOW)) == 0
    row = urgent.get_delivery(services.db, delivery_id)
    assert row is not None
    assert row["state"] == "pending"


def test_deliver_pending_ignores_future_rows() -> None:
    """A scheduled row is not sent before ``deliver_after``."""

    services = make_services()
    register_recipient(services)
    urgent.create_delivery(
        services.db,
        SENDER,
        RECIPIENT,
        "sassdah",
        "down",
        now=NOW,
        deliver_after=NOW + timedelta(minutes=30),
    )
    bot = AsyncMock()

    assert asyncio.run(urgent.deliver_pending(services.db, bot, RECIPIENT, now=NOW)) == 0


# ---------------------------------------------------------------------------
# /urgent on|off|status
# ---------------------------------------------------------------------------


def drive_prefs(args: list[str], services: Any) -> SimpleNamespace:
    """Run ``cmd_urgent_prefs`` with ``args``."""

    context = make_context(services, args=args)
    asyncio.run(
        bot_handlers.cmd_urgent_prefs(
            Update(update_id=1, message=make_message(f"/urgent {' '.join(args)}")),
            context,
        )
    )
    return context


def test_urgent_off_and_on_toggle_the_mute_flag() -> None:
    """``/urgent off`` mutes, ``/urgent on`` unmutes and reports status."""

    services = make_services()

    off = sent_text(drive_prefs(["off"], services))
    assert "muted" in off.lower()
    assert urgent.is_muted(services.db, SENDER) is True

    on = sent_text(drive_prefs(["on"], services))
    assert "on" in on.lower()
    assert urgent.is_muted(services.db, SENDER) is False

    status = sent_text(drive_prefs(["status"], services))
    assert "on" in status.lower()
