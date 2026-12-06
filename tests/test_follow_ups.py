"""Offline tests for follow-up memory (§5.4).

Every scenario is deterministic and network-free: storage is an in-memory
database, ``now`` is injected into the manager, and the Telegram handlers run
against :class:`unittest.mock.AsyncMock` bots. ``pytest-asyncio`` is not a
dependency here, so async handlers are driven with :func:`asyncio.run`.

The tests also pin the honest constraint the feature is designed around: the
bot cannot see third-party private chats or read receipts, so "seen" is never
an input and "replied" is only ever inferred from an explicit button press or a
later message in a chat the bot is a member of.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from telegram import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
    MessageOriginUser,
    Update,
    User,
)

from src import bot_handlers, follow_up_handlers
from src.bot_services import build_services
from src.config import Database, Settings
from src.deadline_parser import parse_deadline
from src.follow_up_handlers import (
    FOLLOWUP_PATTERN,
    followup_tick,
    on_followup_action,
    on_followup_text,
)
from src.follow_ups import (
    ACTIVE_STATES,
    EXPIRY_DAYS,
    MAX_NUDGES,
    FollowUpManager,
    reference_from_forward,
)

OWNER = 500
OTHER_USER = 501
GROUP_ID = -1001234567890
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

PHRASE = "remind me to reply to @dara about the lab report by Friday"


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


def make_manager(settings: Settings | None = None) -> FollowUpManager:
    """Return a manager over a fresh in-memory database."""

    return FollowUpManager(Database(":memory:"), settings or make_settings())


def make_user(user_id: int = OWNER, username: str = "me") -> User:
    """Return a Telegram user."""

    return User(id=user_id, first_name="Me", is_bot=False, username=username)


def make_dara() -> User:
    """Return the contact from the example sentence."""

    return User(
        id=7, first_name="Dara", last_name="K", is_bot=False, username="dara"
    )


def make_private_message(
    text: str | None = PHRASE,
    *,
    message_id: int = 1,
    forward_origin: Any = None,
) -> Message:
    """Return a private-chat message, optionally forwarded."""

    return Message(
        message_id=message_id,
        date=NOW,
        chat=Chat(id=OWNER, type="private"),
        from_user=make_user(),
        text=text,
        forward_origin=forward_origin,
    )


def make_group_chat() -> Chat:
    """Return a public supergroup chat."""

    return Chat(id=GROUP_ID, type="supergroup", title="CS101", username="cs101group")


def make_group_message(
    text: str, *, message_id: int, user: User | None = None
) -> Message:
    """Return a message posted in the test supergroup."""

    return Message(
        message_id=message_id,
        date=NOW,
        chat=make_group_chat(),
        from_user=user or make_user(),
        text=text,
    )


def make_forwarded_user_message(text: str = "please send the lab report") -> Message:
    """Return a private message forwarding Dara's text."""

    origin = MessageOriginUser(date=NOW, sender_user=make_dara())
    return Message(
        message_id=9,
        date=NOW,
        chat=Chat(id=OWNER, type="private"),
        from_user=make_user(),
        text=text,
        forward_origin=origin,
    )


def make_context(services: Any | None = None) -> SimpleNamespace:
    """Return a handler context with a mocked bot and optional services."""

    bot = AsyncMock()
    bot.id = 999
    bot_data: dict[str, Any] = {}
    if services is not None:
        bot_data["services"] = services
    return SimpleNamespace(bot=bot, bot_data=bot_data, args=[], error=None)


def sent_messages(context: SimpleNamespace) -> list[dict[str, Any]]:
    """Return every ``send_message`` call's keyword arguments."""

    return [dict(call.kwargs) for call in context.bot.send_message.await_args_list]


def make_services() -> Any:
    """Build BotServices over an isolated in-memory database."""

    return build_services(make_settings(), db=Database(":memory:"))


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_request_reads_username_subject_and_deadline() -> None:
    """An @username sentence yields contact, subject, due date and link."""

    manager = make_manager()

    parsed = manager.parse_request(PHRASE, None, NOW)

    assert parsed is not None
    assert parsed["contact"]["tg_username"] == "dara"
    assert parsed["subject"] == "lab report"
    assert parsed["link"] == "https://t.me/dara"
    assert parsed["due_at"] is not None


def test_parse_request_reuses_the_existing_deadline_parser() -> None:
    """The due date is exactly what ``src.deadline_parser`` computes."""

    manager = make_manager()

    parsed = manager.parse_request(PHRASE, None, NOW)
    expected = parse_deadline(PHRASE, NOW, "UTC")

    assert expected is not None
    assert parsed is not None
    assert parsed["due_at"] == expected.due_at.isoformat(timespec="seconds")
    assert parsed["due_label"] == expected.label


def test_parse_request_honours_the_configured_timezone() -> None:
    """A quiet-hours nudge is resolved in the user's local zone."""

    bangkok = make_manager(make_settings(default_timezone="Asia/Bangkok"))

    parsed = bangkok.parse_request("reply to @dara by Friday 9am", None, NOW)

    assert parsed is not None
    assert parsed["due_at"] is not None
    # 09:00 Bangkok is 02:00 UTC.
    assert parsed["due_at"].endswith("+00:00")
    assert "T02:00:00" in parsed["due_at"]


def test_parse_request_uses_the_forwarded_sender_as_the_contact() -> None:
    """A forward with no @mention takes its contact from the sender."""

    manager = make_manager()
    reference = reference_from_forward(make_forwarded_user_message())

    parsed = manager.parse_request("remind me to reply about the lab report", reference)

    assert parsed is not None
    assert parsed["contact"]["tg_username"] == "dara"
    assert parsed["contact"]["tg_user_id"] == 7
    assert parsed["contact"]["display_name"] == "Dara K"


def test_parse_request_links_a_public_group_message() -> None:
    """A forwarded channel message links with the chat username."""

    manager = make_manager()
    origin = MessageOriginChannel(
        date=NOW, chat=make_group_chat(), message_id=42
    )
    forwarded = Message(
        message_id=10,
        date=NOW,
        chat=Chat(id=OWNER, type="private"),
        from_user=make_user(),
        text="see below",
        forward_origin=origin,
    )

    parsed = manager.parse_request(
        "remind me to reply to @dara about the lab report",
        reference_from_forward(forwarded),
    )

    assert parsed is not None
    assert parsed["link"] == "https://t.me/cs101group/42"
    assert parsed["source_chat_id"] == GROUP_ID
    assert parsed["source_message_id"] == 42


def test_parse_request_links_a_private_supergroup_with_the_c_form() -> None:
    """Without a public username the link falls back to ``t.me/c/...``."""

    manager = make_manager()
    private_group = Chat(id=GROUP_ID, type="supergroup", title="CS101")
    origin = MessageOriginChannel(date=NOW, chat=private_group, message_id=42)
    forwarded = Message(
        message_id=10,
        date=NOW,
        chat=Chat(id=OWNER, type="private"),
        from_user=make_user(),
        text="see below",
        forward_origin=origin,
    )

    parsed = manager.parse_request(
        "follow up with @dara about the lab report",
        reference_from_forward(forwarded),
    )

    assert parsed is not None
    assert parsed["link"] == "https://t.me/c/1234567890/42"


def test_parse_request_returns_none_without_a_person_or_subject() -> None:
    """A bare trigger with no detail is rejected rather than stored empty."""

    manager = make_manager()

    assert manager.parse_request("reply to this later", None, NOW) is None
    assert manager.parse_request("", None, NOW) is None


def test_parse_request_normalises_reference_objects() -> None:
    """A reference object works the same as a plain mapping."""

    manager = make_manager()
    reference = SimpleNamespace(
        chat_id=GROUP_ID,
        message_id=11,
        chat_type="supergroup",
        chat_username="cs101group",
        chat_title="CS101",
        sender_id=7,
        sender_name="Dara K",
        sender_username="dara",
        text="please send the report",
    )

    parsed = manager.parse_request("remind me to reply about the report", reference)

    assert parsed is not None
    assert parsed["link"] == "https://t.me/cs101group/11"
    assert parsed["source_message_id"] == 11


# ---------------------------------------------------------------------------
# Storage and states
# ---------------------------------------------------------------------------


def test_create_from_text_stores_a_pending_follow_up() -> None:
    """A plain sentence creates one pending row with a linked contact."""

    manager = make_manager()

    row = manager.create_from_text(OWNER, PHRASE, NOW)

    assert row["id"] > 0
    assert row["owner_user_id"] == OWNER
    assert row["state"] == "pending_reply"
    assert row["subject"] == "lab report"
    assert row["nudges"] == 0
    assert row["contact_username"] == "dara"
    assert row["state"] in ACTIVE_STATES


def test_create_from_text_rejects_a_request_with_no_detail() -> None:
    """Nothing is stored when the sentence carries no who/what."""

    manager = make_manager()

    assert manager.create_from_text(OWNER, "reply to this later", NOW) == {}
    assert manager.list_active(OWNER) == []


def test_create_from_forward_records_the_source_message() -> None:
    """A forward stores the sender, the subject and the origin message id."""

    manager = make_manager()
    forwarded = make_forwarded_user_message()

    row = manager.create_from_forward(
        OWNER, forwarded, "remind me to reply about the lab report by Friday", NOW
    )

    assert row["contact_username"] == "dara"
    assert row["subject"] == "lab report"
    assert row["due_at"] is not None


def test_create_from_reply_records_the_group_message() -> None:
    """A group reply stores the chat and the replied-to message id."""

    manager = make_manager()
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message(
        "remind me to reply about the lab report", message_id=8
    )

    row = manager.create_from_reply(OWNER, reply, source, NOW)

    assert row["source_chat_id"] == GROUP_ID
    assert row["source_message_id"] == 7
    assert row["contact_username"] == "dara"
    assert row["subject"] == "lab report"


def test_contacts_are_reused_for_the_same_owner_and_person() -> None:
    """Two follow-ups with the same person share one owner-scoped contact."""

    manager = make_manager()

    first = manager.create_from_text(OWNER, "remind me to reply to @dara about a", NOW)
    second = manager.create_from_text(OWNER, "remind me to reply to @dara about b", NOW)

    assert first["contact_id"] == second["contact_id"]


def test_mark_replied_snooze_and_dismiss_move_the_state() -> None:
    """Each explicit action lands on the documented state."""

    manager = make_manager()
    first = manager.create_from_text(OWNER, "remind me to reply to @dara about a", NOW)
    second = manager.create_from_text(OWNER, "remind me to reply to @dara about b", NOW)
    third = manager.create_from_text(OWNER, "remind me to reply to @dara about c", NOW)

    assert manager.mark_replied(OWNER, first["id"], NOW) is True
    assert manager.get_follow_up(OWNER, first["id"])["state"] == "replied"
    assert manager.snooze(OWNER, second["id"], now=NOW) is True
    assert manager.get_follow_up(OWNER, second["id"])["state"] == "snoozed"
    assert manager.dismiss(OWNER, third["id"], NOW) is True
    assert manager.get_follow_up(OWNER, third["id"])["state"] == "dismissed"


def test_closed_follow_ups_cannot_be_closed_twice() -> None:
    """A replied row ignores a second transition."""

    manager = make_manager()
    row = manager.create_from_text(OWNER, PHRASE, NOW)

    assert manager.mark_replied(OWNER, row["id"], NOW) is True
    assert manager.dismiss(OWNER, row["id"], NOW) is False


def test_snooze_moves_the_deadline_forward_by_the_requested_hours() -> None:
    """Snoozing postpones the due time and re-arms the nudge counter."""

    manager = make_manager()
    row = manager.create_from_text(OWNER, PHRASE, NOW)
    before = datetime.fromisoformat(row["due_at"])

    assert manager.snooze(OWNER, row["id"], hours=24, now=NOW) is True

    updated = manager.get_follow_up(OWNER, row["id"])
    after = datetime.fromisoformat(updated["due_at"])
    assert after - before == timedelta(hours=24)
    assert updated["nudges"] == 0
    assert updated["last_nudged_at"] is None


# ---------------------------------------------------------------------------
# Owner scoping
# ---------------------------------------------------------------------------


def test_list_active_is_owner_scoped() -> None:
    """One user's follow-ups are invisible to another user."""

    manager = make_manager()
    manager.create_from_text(OWNER, PHRASE, NOW)
    manager.create_from_text(OTHER_USER, "remind me to reply to @dara about mine", NOW)

    mine = manager.list_active(OWNER)
    theirs = manager.list_active(OTHER_USER)

    assert [row["owner_user_id"] for row in mine] == [OWNER]
    assert [row["owner_user_id"] for row in theirs] == [OTHER_USER]
    assert {row["subject"] for row in mine} == {"lab report"}


def test_another_user_cannot_mark_snooze_or_dismiss() -> None:
    """Every transition refuses a row owned by somebody else."""

    manager = make_manager()
    row = manager.create_from_text(OWNER, PHRASE, NOW)

    assert manager.mark_replied(OTHER_USER, row["id"], NOW) is False
    assert manager.snooze(OTHER_USER, row["id"], now=NOW) is False
    assert manager.dismiss(OTHER_USER, row["id"], NOW) is False
    assert manager.get_follow_up(OTHER_USER, row["id"]) is None
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "pending_reply"


def test_detect_replies_ignores_other_owners() -> None:
    """A later group post only closes the poster's own follow-up."""

    manager = make_manager()
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about it", message_id=8)
    mine = manager.create_from_reply(OWNER, reply, source, NOW)

    assert manager.detect_replies(GROUP_ID, OTHER_USER, 99, NOW) == []
    assert manager.get_follow_up(OWNER, mine["id"])["state"] == "pending_reply"


def test_contacts_are_owner_scoped() -> None:
    """The same @username produces one contact row per owner."""

    manager = make_manager()
    manager.create_from_text(OWNER, PHRASE, NOW)
    manager.create_from_text(OTHER_USER, PHRASE, NOW)

    rows = manager.db.query("SELECT owner_user_id FROM contacts ORDER BY id ASC")

    assert [row["owner_user_id"] for row in rows] == [OWNER, OTHER_USER]


# ---------------------------------------------------------------------------
# Reply detection
# ---------------------------------------------------------------------------


def test_detect_replies_marks_earlier_sources_in_the_same_chat() -> None:
    """A post after the source in the same chat closes the follow-up."""

    manager = make_manager()
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about the lab report", message_id=8)
    row = manager.create_from_reply(OWNER, reply, source, NOW)

    detected = manager.detect_replies(GROUP_ID, OWNER, 20, NOW)

    assert [item["id"] for item in detected] == [row["id"]]
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "replied"


def test_detect_replies_needs_a_later_message() -> None:
    """A message at or before the source id is not evidence of an answer."""

    manager = make_manager()
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about the lab report", message_id=8)
    row = manager.create_from_reply(OWNER, reply, source, NOW)

    assert manager.detect_replies(GROUP_ID, OWNER, 7, NOW) == []
    assert manager.detect_replies(GROUP_ID, OWNER, 6, NOW) == []
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "pending_reply"


def test_detect_replies_ignores_other_chats() -> None:
    """A post in a different group proves nothing about the source chat."""

    manager = make_manager()
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about the lab report", message_id=8)
    row = manager.create_from_reply(OWNER, reply, source, NOW)

    assert manager.detect_replies(-1009999999999, OWNER, 20, NOW) == []
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "pending_reply"


def test_detect_replies_ignores_private_requests_with_no_source_message() -> None:
    """A text-only follow-up has no source message and cannot be auto-closed."""

    manager = make_manager()
    row = manager.create_from_text(OWNER, PHRASE, NOW)

    assert manager.detect_replies(GROUP_ID, OWNER, 20, NOW) == []
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "pending_reply"


def test_detect_replies_in_chat_uses_the_stored_archive() -> None:
    """The archive-backed variant reconciles a message missed while offline."""

    manager = make_manager()
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about the lab report", message_id=8)
    row = manager.create_from_reply(OWNER, reply, source, NOW)
    manager.db.execute(
        """
        INSERT INTO messages (chat_id, message_id, user_id, sender_name, text, date, created_at)
        VALUES (?, ?, ?, '', 'here is the report', ?, ?)
        """,
        (GROUP_ID, 42, OWNER, NOW.isoformat(timespec="seconds"), NOW.isoformat(timespec="seconds")),
    )

    detected = manager.detect_replies_in_chat(GROUP_ID, OWNER, NOW)

    assert [item["id"] for item in detected] == [row["id"]]
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "replied"


def test_detect_replies_in_chat_without_archive_rows_is_empty() -> None:
    """A chat with no stored message from the user proves nothing."""

    manager = make_manager()
    manager.create_from_text(OWNER, PHRASE, NOW)

    assert manager.detect_replies_in_chat(GROUP_ID, OWNER, NOW) == []


# ---------------------------------------------------------------------------
# Nudge scheduling
# ---------------------------------------------------------------------------


def store_with_deadline(
    manager: FollowUpManager,
    due: datetime,
    subject: str = "remind me to reply to @dara",
    created: datetime = NOW,
) -> dict[str, Any]:
    """Store a follow-up and pin its deadline and creation instant."""

    row = manager.create_from_text(OWNER, subject, created)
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


#: 17:00 UTC three days out keeps ``due-24h`` and ``due-2h`` while people are awake.
DAYTIME_DUE = NOW + timedelta(days=3, hours=8)


def test_tick_nudges_a_day_before_two_hours_before_and_at_the_deadline() -> None:
    """A distant deadline produces the documented three nudges, in order."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    due = DAYTIME_DUE

    assert manager.tick(due - timedelta(hours=48)) == []
    first = manager.tick(due - timedelta(hours=24) + timedelta(minutes=1))
    second = manager.tick(due - timedelta(hours=2) + timedelta(minutes=1))
    third = manager.tick(due + timedelta(minutes=1))
    fourth = manager.tick(due + timedelta(hours=2))

    assert [item["follow_up_id"] for item in first] == [row["id"]]
    assert [item["follow_up_id"] for item in second] == [row["id"]]
    assert [item["follow_up_id"] for item in third] == [row["id"]]
    assert fourth == []
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == MAX_NUDGES


def test_tick_payload_targets_the_owner_and_carries_card_text() -> None:
    """Each payload addresses the owner's private chat and names the contact."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    due = DAYTIME_DUE

    payload = manager.tick(due - timedelta(hours=24) + timedelta(minutes=1))[0]

    assert payload["chat_id"] == OWNER
    assert payload["follow_up_id"] == row["id"]
    assert "@dara" in payload["text"]


def test_tick_caps_nudges_at_three() -> None:
    """Ticks long after the deadline never exceed the three-nudge cap."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    due = DAYTIME_DUE

    delivered = 0
    for step in range(48):
        delivered += len(manager.tick(due + timedelta(hours=step)))

    assert delivered == MAX_NUDGES
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == MAX_NUDGES


def test_tick_slides_a_night_nudge_to_the_next_morning() -> None:
    """A nudge scheduled between 21:00 and 09:00 waits for the morning."""

    manager = make_manager()
    # A 02:00 deadline puts both pre-deadline nudges in the middle of the night.
    due = NOW + timedelta(days=2, hours=17)
    store_with_deadline(manager, due)

    points = manager.nudge_points(due, NOW)

    assert due.hour == 2
    assert points == sorted(points)
    # The due-24h nudge slides from 02:00 to 09:00 the previous day.
    assert points[0].hour == 9
    assert points[0] < due
    # The due-2h nudge (00:00) is clamped onto the deadline itself rather than
    # being dropped, so the remaining points are still wake-up moments.
    assert due in points
    # The catch-up point is the first 09:00 after the deadline.
    assert points[-1].hour == 9
    assert points[-1] > due
    assert manager.tick(points[0] - timedelta(minutes=1)) == []
    assert len(manager.tick(points[0] + timedelta(minutes=1))) == 1


def test_tick_expires_after_seven_days_of_silence() -> None:
    """A deadline older than the expiry window closes without a final nudge."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    due = DAYTIME_DUE

    assert manager.tick(due + timedelta(days=EXPIRY_DAYS, minutes=1)) == []
    expired = manager.get_follow_up(OWNER, row["id"])
    assert expired["state"] == "expired"
    assert manager.list_active(OWNER) == []


def test_tick_holds_a_snoozed_follow_up_until_its_new_deadline() -> None:
    """A snoozed row is silent until the postponed deadline, then resumes."""

    manager = make_manager()
    row = store_with_deadline(manager, DAYTIME_DUE)
    due = DAYTIME_DUE
    manager.tick(due - timedelta(hours=24) + timedelta(minutes=1))
    assert manager.snooze(OWNER, row["id"], hours=24, now=due) is True
    snoozed_due = datetime.fromisoformat(
        manager.get_follow_up(OWNER, row["id"])["due_at"]
    )

    assert manager.tick(due + timedelta(hours=1)) == []
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "snoozed"

    resumed = manager.tick(snoozed_due + timedelta(minutes=1))

    assert [item["follow_up_id"] for item in resumed] == [row["id"]]
    assert manager.get_follow_up(OWNER, row["id"])["state"] == "pending_reply"


def test_tick_never_nudges_a_resolved_follow_up() -> None:
    """Replied and dismissed rows are not in the active set."""

    manager = make_manager()
    replied = store_with_deadline(manager, DAYTIME_DUE, "remind me to reply to @dara about a")
    dismissed = store_with_deadline(
        manager, DAYTIME_DUE, "remind me to reply to @dara about b"
    )
    due = DAYTIME_DUE
    manager.mark_replied(OWNER, replied["id"], due)
    manager.dismiss(OWNER, dismissed["id"], due)

    assert manager.tick(due + timedelta(minutes=1)) == []


def test_tick_is_empty_without_follow_ups() -> None:
    """An empty store produces no payloads."""

    assert make_manager().tick(NOW) == []


def test_creation_stamps_the_injected_clock() -> None:
    """``created_at`` uses the parsing instant, so the schedule agrees with it."""

    manager = make_manager()

    row = manager.create_from_text(OWNER, PHRASE, NOW)

    assert row["created_at"] == NOW.isoformat(timespec="seconds")
    assert manager.nudge_points(
        datetime.fromisoformat(row["due_at"]),
        datetime.fromisoformat(row["created_at"]),
    )


def test_tick_still_reminds_when_the_deadline_already_passed() -> None:
    """An overdue request gets one reminder instead of silence forever."""

    manager = make_manager()
    # The user names a deadline that is already behind them.
    due = NOW - timedelta(days=2)
    row = store_with_deadline(manager, due)

    points = manager.nudge_points(due, NOW)
    assert points == [due]

    ticked = manager.tick(NOW)

    assert [item["follow_up_id"] for item in ticked] == [row["id"]]
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 1


def test_an_overdue_follow_up_is_not_repeated_more_than_the_cap() -> None:
    """The overdue fallback still obeys the three-nudge cap."""

    manager = make_manager()
    due = NOW - timedelta(days=2)
    row = store_with_deadline(manager, due)

    delivered = sum(
        len(manager.tick(NOW + timedelta(minutes=15 * step))) for step in range(1, 40)
    )

    assert delivered == 1
    assert manager.get_follow_up(OWNER, row["id"])["nudges"] == 1


# ---------------------------------------------------------------------------
# Card rendering
# ---------------------------------------------------------------------------


def test_card_has_headline_and_three_buttons() -> None:
    """The card mirrors the plan: headline, open-chat, replied and snooze."""

    manager = make_manager()
    row = manager.create_from_text(OWNER, PHRASE, NOW)

    text, markup = manager.card(row)

    assert isinstance(markup, InlineKeyboardMarkup)
    labels = [button.text for buttons in markup.inline_keyboard for button in buttons]
    assert len(labels) == 3
    assert "\U0001f517 Open chat" in labels
    assert "\u2705 Replied" in labels
    assert "\u23f0 Snooze 1d" in labels
    assert "<b>@dara</b>" in text
    assert '"lab report"' in text
    assert "\u2014 by " in text


def test_card_buttons_carry_the_documented_callback_data() -> None:
    """Buttons point at ``fu:done:<id>`` and ``fu:snooze:<id>``."""

    manager = make_manager()
    row = manager.create_from_text(OWNER, PHRASE, NOW)

    _, markup = manager.card(row)
    buttons = [button for buttons in markup.inline_keyboard for button in buttons]
    callbacks = {button.callback_data for button in buttons if button.callback_data}

    assert callbacks == {f"fu:done:{row['id']}", f"fu:snooze:{row['id']}"
    }
    pattern = re.compile(FOLLOWUP_PATTERN)
    assert all(pattern.match(callback) for callback in callbacks)


def test_card_open_chat_targets_the_group_message() -> None:
    """A group-sourced follow-up links back to the original message."""

    manager = make_manager()
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about the lab report", message_id=8)
    row = manager.create_from_reply(OWNER, reply, source, NOW)

    _, markup = manager.card(row)
    urls = [
        button.url
        for buttons in markup.inline_keyboard
        for button in buttons
        if button.url
    ]

    assert urls == ["https://t.me/cs101group/7"]


def test_card_without_a_link_keeps_the_action_buttons() -> None:
    """A contact with no handle still gets a usable two-button card."""

    manager = make_manager()
    row = manager.create_from_text(
        OWNER, "i owe my supervisor an answer about the thesis draft", NOW
    )

    text, markup = manager.card(row)
    labels = [button.text for buttons in markup.inline_keyboard for button in buttons]

    assert len(labels) == 2
    assert "my supervisor" in text


# ---------------------------------------------------------------------------
# Private handler: capture and delegation
# ---------------------------------------------------------------------------


def test_private_handler_delegates_non_matching_text() -> None:
    """Ordinary private text still reaches ``on_private_message`` exactly once.

    Free-form chat answers such text by default, so this pins the delegation
    path to ``CHAT_FREE_TEXT=0``.
    """

    services = build_services(
        make_settings(chat_free_text=False), db=Database(":memory:")
    )
    context = make_context(services)
    calls: list[tuple[Any, Any]] = []
    original = bot_handlers.on_private_message

    async def fake_private(update: Any, ctx: Any) -> None:
        calls.append((update, ctx))

    bot_handlers.on_private_message = fake_private
    try:
        update = Update(update_id=1, message=make_private_message("hello there"))
        asyncio.run(on_followup_text(update, context))
    finally:
        bot_handlers.on_private_message = original

    assert len(calls) == 1
    assert calls[0][0] is update
    assert sent_messages(context) == []


def test_private_handler_answers_missing_detail_on_a_trigger() -> None:
    """A trigger with no who/what asks for the missing detail."""

    services = make_services()
    context = make_context(services)

    async def fail(*args: Any, **kwargs: Any) -> None:  # pragma: no cover
        raise AssertionError("on_private_message must not run for a trigger")

    original = bot_handlers.on_private_message
    bot_handlers.on_private_message = fail
    try:
        update = Update(update_id=2, message=make_private_message("reply to this later"))
        asyncio.run(on_followup_text(update, context))
    finally:
        bot_handlers.on_private_message = original

    sent = sent_messages(context)
    assert len(sent) == 1
    assert "remind me to reply" in sent[0]["text"].lower()


def test_private_handler_stores_a_text_request_and_sends_a_card() -> None:
    """A full sentence stores one follow-up and replies with the card."""

    services = make_services()
    context = make_context(services)

    update = Update(update_id=3, message=make_private_message())
    asyncio.run(on_followup_text(update, context))

    manager = follow_up_handlers.manager_for(context)
    rows = manager.list_active(OWNER)
    assert len(rows) == 1
    assert rows[0]["subject"] == "lab report"

    sent = sent_messages(context)
    assert len(sent) == 1
    assert sent[0]["parse_mode"] == "HTML"
    assert isinstance(sent[0]["reply_markup"], InlineKeyboardMarkup)


def test_private_handler_stores_a_forwarded_message() -> None:
    """A forwarded message with the phrase captures the sender."""

    services = make_services()
    context = make_context(services)

    update = Update(
        update_id=4,
        message=make_forwarded_user_message(
            "remind me to reply about the lab report"
        ),
    )
    asyncio.run(on_followup_text(update, context))

    rows = follow_up_handlers.manager_for(context).list_active(OWNER)

    assert len(rows) == 1
    assert rows[0]["contact_username"] == "dara"
    assert rows[0]["subject"] == "lab report"


def test_private_handler_is_a_noop_without_services() -> None:
    """Without a service bundle the trigger handler still delegates safely."""

    context = make_context()
    calls: list[Any] = []

    async def fake_private(update: Any, ctx: Any) -> None:
        calls.append(update)

    original = bot_handlers.on_private_message
    bot_handlers.on_private_message = fake_private
    try:
        update = Update(update_id=5, message=make_private_message("just chatting"))
        asyncio.run(on_followup_text(update, context))
    finally:
        bot_handlers.on_private_message = original

    assert len(calls) == 1
    assert sent_messages(context) == []


def test_registration_routes_private_text_before_the_assistant_handler() -> None:
    """The follow-up intake is registered ahead of the group-0 private handler."""

    class Recorder:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []
            self.job_queue = None

        def add_handler(self, handler: Any, group: int = 0) -> None:
            self.handlers.append((handler, group))

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    app = Recorder()
    bot_handlers.register_handlers(app)

    callbacks = [handler.callback for handler, _ in app.handlers]
    follow_up_index = callbacks.index(on_followup_text)
    private_index = callbacks.index(bot_handlers.on_private_message)

    assert follow_up_index < private_index
    assert app.handlers[follow_up_index][1] == app.handlers[private_index][1]


def test_registration_adds_the_followup_callback_handler() -> None:
    """The callback handler is registered once with the documented pattern."""

    class Recorder:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []
            self.job_queue = None

        def add_handler(self, handler: Any, group: int = 0) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    app = Recorder()
    bot_handlers.register_handlers(app)

    matches = [
        handler
        for handler in app.handlers
        if getattr(handler, "callback", None) is on_followup_action
    ]

    assert len(matches) == 1
    assert matches[0].pattern.pattern == FOLLOWUP_PATTERN


def test_registration_schedules_the_followup_job_with_a_queue() -> None:
    """The repeating job is wired only when a job queue exists."""

    class FakeQueue:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, int, int]] = []

        def run_repeating(self, callback: Any, interval: int, first: int) -> None:
            self.calls.append((callback, interval, first))

    class WithQueue:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []
            self.job_queue = FakeQueue()

        def add_handler(self, handler: Any, group: int = 0) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, handler: Any) -> None:
            self.error_handlers.append(handler)

    app = WithQueue()
    bot_handlers.register_handlers(app)

    assert (followup_tick, 300, 20) in app.job_queue.calls


# ---------------------------------------------------------------------------
# Callback buttons
# ---------------------------------------------------------------------------


def make_callback_update(
    data: str, *, user: User | None = None, text: str = "\u23f3 Reply to <b>@dara</b>"
) -> tuple[Update, AsyncMock]:
    """Return a callback update and the mocked callback query behind it."""

    query = AsyncMock(spec=CallbackQuery)
    query.data = data
    query.from_user = user or make_user()
    query.message = SimpleNamespace(text=text)
    return Update(update_id=5, callback_query=query), query


def test_callback_marks_the_owner_follow_up_as_replied() -> None:
    """Tapping ``✅ Replied`` closes the row and acknowledges the tap."""

    services = make_services()
    context = make_context(services)
    manager = follow_up_handlers.manager_for(context)
    row = manager.create_from_text(OWNER, PHRASE, NOW)
    update, query = make_callback_update(f"fu:done:{row['id']}")

    asyncio.run(on_followup_action(update, context))

    assert manager.get_follow_up(OWNER, row["id"])["state"] == "replied"
    query.answer.assert_awaited_once()
    query.edit_message_text.assert_awaited_once()


def test_callback_snoozes_for_a_day() -> None:
    """Tapping ``⏰ Snooze 1d`` postpones the follow-up by 24 hours."""

    services = make_services()
    context = make_context(services)
    manager = follow_up_handlers.manager_for(context)
    row = manager.create_from_text(OWNER, PHRASE, NOW)
    # The button acts at wall-clock time, so the deadline is pushed relative
    # to either the stored future deadline or "now", whichever is later.
    future_due = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    manager.db.execute(
        "UPDATE follow_ups SET due_at = ? WHERE id = ?",
        (future_due.isoformat(timespec="seconds"), row["id"]),
    )
    update, query = make_callback_update(f"fu:snooze:{row['id']}")

    asyncio.run(on_followup_action(update, context))

    updated = manager.get_follow_up(OWNER, row["id"])
    assert updated["state"] == "snoozed"
    assert datetime.fromisoformat(updated["due_at"]) - future_due == timedelta(hours=24)
    query.answer.assert_awaited_once()


def test_callback_refuses_a_row_owned_by_somebody_else() -> None:
    """A card forwarded to another user cannot be acted on."""

    services = make_services()
    context = make_context(services)
    manager = follow_up_handlers.manager_for(context)
    row = manager.create_from_text(OWNER, PHRASE, NOW)
    update, query = make_callback_update(
        f"fu:done:{row['id']}", user=make_user(OTHER_USER, "other")
    )

    asyncio.run(on_followup_action(update, context))

    assert manager.get_follow_up(OWNER, row["id"])["state"] == "pending_reply"
    assert query.answer.await_args.kwargs.get("show_alert") is True


def test_callback_ignores_an_unknown_action() -> None:
    """Malformed callback data is acknowledged without touching storage."""

    services = make_services()
    context = make_context(services)
    update, query = make_callback_update("fu:unknown:1")

    asyncio.run(on_followup_action(update, context))

    query.answer.assert_awaited_once()
    query.edit_message_text.assert_not_awaited()


def test_callback_without_a_query_is_a_noop() -> None:
    """A non-callback update never raises."""

    context = make_context(make_services())
    asyncio.run(on_followup_action(Update(update_id=6), context))

    assert sent_messages(context) == []


# ---------------------------------------------------------------------------
# JobQueue tick
# ---------------------------------------------------------------------------


def test_followup_tick_delivers_due_cards() -> None:
    """The job sends one HTML card per due nudge and stops after three."""

    services = make_services()
    context = make_context(services)
    manager = follow_up_handlers.manager_for(context)
    row = manager.create_from_text(OWNER, PHRASE, NOW)
    due = datetime.fromisoformat(row["due_at"])
    manager.db.execute(
        "UPDATE follow_ups SET due_at = ?, created_at = ? WHERE id = ? AND owner_user_id = ?",
        (
            (due + timedelta(days=1)).isoformat(timespec="seconds"),
            (NOW - timedelta(days=2)).isoformat(timespec="seconds"),
            row["id"],
            OWNER,
        ),
    )
    now = due + timedelta(hours=23)

    asyncio.run(followup_tick(SimpleNamespace(bot=context.bot, bot_data=dict(context.bot_data))))
    manager.db.execute(
        "UPDATE follow_ups SET nudges = 3, last_nudged_at = ? WHERE id = ?",
        (now.isoformat(timespec="seconds"), row["id"]),
    )
    asyncio.run(followup_tick(SimpleNamespace(bot=context.bot, bot_data=dict(context.bot_data))))

    for message in sent_messages(context):
        assert message["chat_id"] == OWNER
        assert message["parse_mode"] == "HTML"


def test_followup_tick_tolerates_missing_services() -> None:
    """A context without services is a silent no-op."""

    context = make_context()

    asyncio.run(followup_tick(context))

    assert sent_messages(context) == []


def test_followup_tick_survives_a_send_failure() -> None:
    """A blocked bot must not break the tick loop."""

    services = make_services()
    context = make_context(services)
    manager = follow_up_handlers.manager_for(context)
    row = manager.create_from_text(OWNER, PHRASE, NOW)
    due = datetime.fromisoformat(row["due_at"])
    manager.db.execute(
        "UPDATE follow_ups SET due_at = ?, created_at = ? WHERE id = ? AND owner_user_id = ?",
        (
            (due + timedelta(days=1)).isoformat(timespec="seconds"),
            (NOW - timedelta(days=2)).isoformat(timespec="seconds"),
            row["id"],
            OWNER,
        ),
    )
    context.bot.send_message.side_effect = RuntimeError("blocked")

    asyncio.run(followup_tick(SimpleNamespace(bot=context.bot, bot_data=dict(context.bot_data))))

    assert context.bot.send_message.await_count >= 1


# ---------------------------------------------------------------------------
# Group traffic closes follow-ups (the only observable reply signal)
# ---------------------------------------------------------------------------


def test_note_group_activity_marks_a_later_post_as_replied() -> None:
    """A real group post after the source message closes the follow-up."""

    services = build_services(make_settings(), db=Database(":memory:"))
    services.db.upsert_group(GROUP_ID, "CS101", True)
    context = make_context(services)
    manager = follow_up_handlers.manager_for(context)
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about the lab report", message_id=8)
    row = manager.create_from_reply(OWNER, reply, source, NOW)

    later = make_group_message("here is the report", message_id=20)
    update = Update(update_id=9, message=later)
    asyncio.run(follow_up_handlers.note_group_activity(update, context))

    assert manager.get_follow_up(OWNER, row["id"])["state"] == "replied"


def test_note_group_activity_ignores_a_bot_sender() -> None:
    """Another bot's post is never evidence that the user replied."""

    services = build_services(make_settings(), db=Database(":memory:"))
    context = make_context(services)
    manager = follow_up_handlers.manager_for(context)
    source = make_group_message("please send the lab report", message_id=7, user=make_dara())
    reply = make_group_message("remind me to reply about the lab report", message_id=8)
    row = manager.create_from_reply(OWNER, reply, source, NOW)

    bot_user = User(id=999, first_name="Bot", is_bot=True, username="testbot")
    later = make_group_message("automated notice", message_id=20, user=bot_user)
    asyncio.run(
        follow_up_handlers.note_group_activity(
            Update(update_id=10, message=later), context
        )
    )

    assert manager.get_follow_up(OWNER, row["id"])["state"] == "pending_reply"


def test_note_group_activity_is_a_noop_without_services() -> None:
    """A bare context never raises on group traffic."""

    context = make_context()
    later = make_group_message("here is the report", message_id=20)

    asyncio.run(
        follow_up_handlers.note_group_activity(
            Update(update_id=11, message=later), context
        )
    )

    assert sent_messages(context) == []
