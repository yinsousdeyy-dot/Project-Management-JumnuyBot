"""Edit sync and data-retention tests for D-13.

Every test is offline: storage is ``Database(":memory:")``, Telegram objects are
built in memory, and the bot is an :class:`unittest.mock.AsyncMock` recording
the messages it would send. Handlers are async while pytest-asyncio is not a
dependency, so each scenario is driven with :func:`asyncio.run`.

Coverage mirrors the two halves of the fix: an edited message must rewrite the
stored row (keeping the previous body), and stored content must actually be
deletable -- on demand, on the retention window, and after consent is revoked.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.ext import CommandHandler, MessageHandler

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings, load_settings
from src.message_ingestion import MessageIngestor
from src.retention import REVOKE_GRACE_DAYS, RetentionPolicy, retention_tick

ADMIN_ID = 1
NON_ADMIN_ID = 42
STUDENT_ID = 500
CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009876543210

#: Fixed reference instant so retention windows are deterministic.
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    """Render an aware datetime the way ingestion stores it."""

    return moment.isoformat(timespec="seconds")


def _authorize(db: Database, chat_id: int = CHAT_ID) -> None:
    """Grant consent so ingestion is allowed in ``chat_id``."""

    db.set_group_authorized(chat_id, True)


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings with one configured administrator."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "admin_user_ids": (ADMIN_ID,),
        "bot_username": "testbot",
        "cache_ttl_seconds": 60,
    }
    values.update(overrides)
    return Settings(**values)


def make_user(user_id: int = STUDENT_ID, *, username: str = "student") -> User:
    """Return a Telegram user."""

    return User(id=user_id, first_name="Student", is_bot=False, username=username)


def make_message(
    text: str,
    *,
    chat_id: int = CHAT_ID,
    message_id: int = 1,
    user: User | None = None,
    chat_type: str = "supergroup",
    title: str | None = "CS101",
    edit_date: datetime | None = None,
) -> Message:
    """Return a Telegram message shaped like a real update."""

    chat = Chat(id=chat_id, type=chat_type, title=title)
    return Message(
        message_id=message_id,
        date=NOW,
        chat=chat,
        from_user=user if user is not None else make_user(),
        text=text,
        edit_date=edit_date,
    )


def make_edit_update(message: Message, bot: AsyncMock | None = None) -> Update:
    """Return an update carrying ``edited_message`` instead of ``message``."""

    update = Update(update_id=7, edited_message=message)
    if bot is not None:
        update.set_bot(bot)
    return update


def make_bot() -> AsyncMock:
    """Return an AsyncMock bot."""

    bot = AsyncMock()
    bot.id = 999
    return bot


def make_context(services: Any, *, bot: AsyncMock | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=bot or make_bot(),
        bot_data={"services": services},
        args=[],
        error=None,
    )


def make_callback_update(
    actor_id: int,
    data: str,
    bot: AsyncMock,
    *,
    chat_id: int,
    chat_type: str = "private",
) -> Update:
    """Return an update for a purge confirmation button."""

    message = make_message(
        "Purge prompt",
        chat_id=chat_id,
        message_id=10,
        user=make_user(999, username="testbot"),
        chat_type=chat_type,
        title=None if chat_type == "private" else "CS101",
    )
    query = CallbackQuery(
        id="callback-purge",
        from_user=make_user(actor_id),
        chat_instance="chat-instance",
        message=message,
        data=data,
    )
    message.set_bot(bot)
    query.set_bot(bot)
    update = Update(update_id=8, callback_query=query)
    update.set_bot(bot)
    return update


def sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text sent through the mocked bot."""

    return "".join(
        str(call.kwargs.get("text", ""))
        for call in context.bot.send_message.await_args_list
    )


def bot_with_member_status(status: str) -> AsyncMock:
    """Return a mocked bot whose ``get_chat_member`` reports ``status``."""

    bot = make_bot()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=status))
    return bot


def authorize_group(services: Any, chat_id: int = CHAT_ID) -> None:
    """Register and authorize a group through the real GroupConnector."""

    services.groups.on_bot_added(chat_id, "CS101", ADMIN_ID)
    assert services.groups.on_authorize(chat_id, ADMIN_ID)["ok"] is True


class StubCache:
    """Minimal stand-in for ``TTLCache`` recording invalidated prefixes."""

    def __init__(self) -> None:
        self.prefixes: list[str] = []

    def invalidate(self, prefix: str = "") -> int:
        self.prefixes.append(prefix)
        return 1


@pytest.fixture()
def services() -> Any:
    """Provide BotServices on an isolated in-memory database."""

    database = Database(":memory:")
    try:
        yield build_services(make_settings(), db=database)
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_retention_days_defaults_and_env_loader() -> None:
    assert Settings().retention_days == 180
    assert load_settings({"RETENTION_DAYS": "30"}).retention_days == 30
    # Blank or junk values fall back to the documented default.
    assert load_settings({"RETENTION_DAYS": "  "}).retention_days == 180
    assert load_settings({"RETENTION_DAYS": "never"}).retention_days == 180


# ---------------------------------------------------------------------------
# apply_edit: stored rows, history and cache
# ---------------------------------------------------------------------------


def test_apply_edit_updates_text_and_records_old_text(db: Database) -> None:
    _authorize(db)
    ingestor = MessageIngestor(db)
    ingestor.ingest(CHAT_ID, 5, "Homework due Friday", _iso(NOW))

    edited_at = NOW + timedelta(minutes=10)
    result = ingestor.apply_edit(
        {
            "edited_message": {
                "message_id": 5,
                "chat": {"id": CHAT_ID},
                "text": "Homework due Monday",
                "edit_date": edited_at.timestamp(),
            }
        }
    )

    assert result == {"ok": True, "changed": True, "reason": "updated"}
    assert db.get_message(CHAT_ID, 5).text == "Homework due Monday"

    history = db.query("SELECT * FROM message_edits")
    assert len(history) == 1
    assert history[0]["chat_id"] == CHAT_ID
    assert history[0]["message_id"] == 5
    assert history[0]["old_text"] == "Homework due Friday"
    assert history[0]["new_text"] == "Homework due Monday"
    assert history[0]["edited_at"] == _iso(edited_at)


def test_apply_edit_unauthorized_group_is_refused(db: Database) -> None:
    _authorize(db)
    ingestor = MessageIngestor(db)
    ingestor.ingest(CHAT_ID, 6, "Original", _iso(NOW))

    # Consent is withdrawn after the message was stored.
    db.set_group_authorized(CHAT_ID, False)
    result = ingestor.apply_edit(
        {"edited_message": {"message_id": 6, "chat": {"id": CHAT_ID}, "text": "Rewritten"}}
    )

    assert result == {"ok": False, "changed": False, "reason": "unauthorized"}
    assert db.get_message(CHAT_ID, 6).text == "Original"
    assert db.query("SELECT * FROM message_edits") == []


def test_apply_edit_unknown_message_does_not_insert(db: Database) -> None:
    _authorize(db)
    ingestor = MessageIngestor(db)

    result = ingestor.apply_edit(
        {"edited_message": {"message_id": 99, "chat": {"id": CHAT_ID}, "text": "New"}}
    )

    assert result == {"ok": True, "changed": False, "reason": "not_stored"}
    assert db.list_messages(CHAT_ID) == []


def test_apply_edit_same_text_reports_unchanged(db: Database) -> None:
    _authorize(db)
    ingestor = MessageIngestor(db)
    ingestor.ingest(CHAT_ID, 7, "Unchanged", _iso(NOW))

    result = ingestor.apply_edit(
        {"edited_message": {"message_id": 7, "chat": {"id": CHAT_ID}, "text": "Unchanged"}}
    )

    assert result == {"ok": True, "changed": False, "reason": "unchanged"}
    assert db.query("SELECT * FROM message_edits") == []


def test_cache_is_invalidated_on_edit(db: Database) -> None:
    _authorize(db)
    cache = StubCache()
    ingestor = MessageIngestor(db, cache=cache)
    ingestor.ingest(CHAT_ID, 8, "First draft", _iso(NOW))
    cache.prefixes.clear()

    ingestor.apply_edit(
        {"edited_message": {"message_id": 8, "chat": {"id": CHAT_ID}, "text": "Final"}}
    )

    # Both search scopes must be dropped so the old body cannot be served.
    assert cache.prefixes == [f"search:{CHAT_ID}:", "search:all:"]


def test_delete_message_removes_row_and_invalidates_cache(db: Database) -> None:
    _authorize(db)
    cache = StubCache()
    ingestor = MessageIngestor(db, cache=cache)
    ingestor.ingest(CHAT_ID, 9, "Will be deleted", _iso(NOW))
    cache.prefixes.clear()

    assert ingestor.delete_message(CHAT_ID, 9) is True
    assert db.get_message(CHAT_ID, 9) is None
    assert cache.prefixes == [f"search:{CHAT_ID}:", "search:all:"]
    # Deleting again is an idempotent no-op.
    assert ingestor.delete_message(CHAT_ID, 9) is False


# ---------------------------------------------------------------------------
# on_edited_message handler
# ---------------------------------------------------------------------------


def test_on_edited_message_updates_stored_text(services: Any) -> None:
    authorize_group(services)
    services.ingestor.ingest(CHAT_ID, 11, "Draft deadline", _iso(NOW))
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_edited_message(
            make_edit_update(
                make_message("Final deadline", message_id=11, edit_date=NOW),
                context.bot,
            ),
            context,
        )
    )

    assert services.db.get_message(CHAT_ID, 11).text == "Final deadline"
    # An edit is not a question: the handler never replies.
    assert context.bot.send_message.await_args_list == []


def test_on_edited_message_is_noop_for_unauthorized_group(services: Any) -> None:
    # The group was never authorized, so nothing may be stored or rewritten.
    context = make_context(services)

    asyncio.run(
        bot_handlers.on_edited_message(
            make_edit_update(make_message("Leaked text", message_id=12), context.bot),
            context,
        )
    )

    assert services.db.list_messages(CHAT_ID) == []
    assert services.db.query("SELECT * FROM message_edits") == []
    assert context.bot.send_message.await_args_list == []


def test_edited_message_handler_registered_before_private_handler() -> None:
    app = bot_handlers.FakeApplication() if hasattr(bot_handlers, "FakeApplication") else None
    if app is None:  # pragma: no cover - FakeApplication lives in bot handler tests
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

    def index_of(callback: Any) -> int:
        for position, handler in enumerate(app.handlers):
            if getattr(handler, "callback", None) is callback:
                return position
        return -1

    edited = index_of(bot_handlers.on_edited_message)
    private = index_of(bot_handlers.on_private_message)
    assert edited >= 0
    assert 0 <= edited < private
    assert any(
        isinstance(handler, CommandHandler) and "purge" in handler.commands
        for handler in app.handlers
    )
    assert any(isinstance(handler, MessageHandler) for handler in app.handlers)


# ---------------------------------------------------------------------------
# RetentionPolicy: group purge
# ---------------------------------------------------------------------------


def test_purge_group_deletes_old_but_keeps_recent(db: Database) -> None:
    _authorize(db)
    ingestor = MessageIngestor(db)
    old_date = NOW - timedelta(days=200)
    recent_date = NOW - timedelta(days=10)
    ingestor.ingest(CHAT_ID, 1, "Old announcement", _iso(old_date))
    ingestor.ingest(CHAT_ID, 2, "Recent announcement", _iso(recent_date))

    # An old task and its reminder are sourced from this chat.
    assignment_id = db.add_assignment(
        "Old task", None, source_chat_id=CHAT_ID, owner_user_id=STUDENT_ID
    )
    db.execute(
        "UPDATE assignments SET created_at = ? WHERE id = ?",
        (_iso(old_date), assignment_id),
    )
    db.add_reminder(assignment_id, STUDENT_ID, _iso(old_date))

    policy = RetentionPolicy(db, make_settings())
    result = policy.purge_group(CHAT_ID, keep_days=180, now=NOW)

    assert result["messages"] == 1
    assert result["assignments"] == 1
    assert result["reminders"] == 1
    remaining = [message.message_id for message in db.list_messages(CHAT_ID)]
    assert remaining == [2]
    assert db.list_assignments(chat_id=CHAT_ID) == []
    assert db.list_reminders(STUDENT_ID) == []
    # The group row itself survives so the chat keeps its consent.
    assert db.is_group_authorized(CHAT_ID) is True


def test_purge_group_defaults_to_settings_window(db: Database) -> None:
    _authorize(db)
    ingestor = MessageIngestor(db)
    ingestor.ingest(CHAT_ID, 1, "Ancient", _iso(NOW - timedelta(days=400)))
    ingestor.ingest(CHAT_ID, 2, "Recent", _iso(NOW - timedelta(days=5)))

    policy = RetentionPolicy(db, make_settings(retention_days=90))
    result = policy.purge_group(CHAT_ID, now=NOW)

    assert policy.retention_days() == 90
    assert result["messages"] == 1
    assert [m.message_id for m in db.list_messages(CHAT_ID)] == [2]


def test_purge_group_keep_days_zero_deletes_everything(db: Database) -> None:
    """``keep_days=0`` removes even a message dated at the reference instant."""

    _authorize(db)
    MessageIngestor(db).ingest(CHAT_ID, 1, "stored right now", _iso(NOW))

    result = RetentionPolicy(db, make_settings()).purge_group(
        CHAT_ID, keep_days=0, now=NOW
    )

    assert result["messages"] == 1
    assert db.list_messages(CHAT_ID) == []
    # The group row is always preserved.
    assert db.is_group_authorized(CHAT_ID) is True


def test_purge_user_archive_removes_messages_tasks_and_reminders(db: Database) -> None:
    ingestor = MessageIngestor(db)
    # The private archive lives under the user's own chat id.
    ingestor.ingest(
        STUDENT_ID, 1, "pay tuition tomorrow", _iso(NOW), require_authorization=False
    )
    ingestor.ingest(
        STUDENT_ID, 2, "submit essay friday", _iso(NOW), require_authorization=False
    )
    assignment_id = db.add_assignment(
        "pay tuition", _iso(NOW + timedelta(days=1)), owner_user_id=STUDENT_ID
    )
    db.add_reminder(assignment_id, STUDENT_ID, _iso(NOW))

    policy = RetentionPolicy(db, make_settings())
    result = policy.purge_user_archive(STUDENT_ID)

    assert result["messages"] == 2
    assert result["assignments"] == 1
    assert result["reminders"] == 1
    assert db.list_messages(STUDENT_ID) == []
    assert db.list_tasks(STUDENT_ID, include_done=True) == []
    assert db.list_reminders(STUDENT_ID) == []


def test_purge_user_archive_leaves_other_users_alone(db: Database) -> None:
    ingestor = MessageIngestor(db)
    ingestor.ingest(STUDENT_ID, 1, "mine", _iso(NOW), require_authorization=False)
    ingestor.ingest(ADMIN_ID, 1, "theirs", _iso(NOW), require_authorization=False)

    RetentionPolicy(db, make_settings()).purge_user_archive(STUDENT_ID)

    assert db.list_messages(STUDENT_ID) == []
    assert [m.text for m in db.list_messages(ADMIN_ID)] == ["theirs"]


# ---------------------------------------------------------------------------
# RetentionPolicy: scheduled windows
# ---------------------------------------------------------------------------


def test_purge_expired_respects_180_days(db: Database) -> None:
    _authorize(db)
    _authorize(db, OTHER_CHAT_ID)
    ingestor = MessageIngestor(db)
    ingestor.ingest(CHAT_ID, 1, "too old", _iso(NOW - timedelta(days=181)))
    ingestor.ingest(CHAT_ID, 2, "just inside", _iso(NOW - timedelta(days=179)))
    ingestor.ingest(OTHER_CHAT_ID, 1, "too old too", _iso(NOW - timedelta(days=200)))

    policy = RetentionPolicy(db, make_settings())
    result = policy.purge_expired(now=NOW)

    assert policy.retention_days() == 180
    assert result["messages"] == 2
    assert [m.message_id for m in db.list_messages(CHAT_ID)] == [2]
    assert db.list_messages(OTHER_CHAT_ID) == []


def test_revoked_group_content_is_deleted_only_after_30_days(db: Database) -> None:
    _authorize(db)
    ingestor = MessageIngestor(db)
    ingestor.ingest(CHAT_ID, 1, "consent withdrawn later", _iso(NOW))

    policy = RetentionPolicy(db, make_settings())
    policy.mark_revoked(CHAT_ID, NOW)
    db.set_group_authorized(CHAT_ID, False)

    # Immediately after the revoke the rows are still there (documented behaviour).
    assert len(db.list_messages(CHAT_ID)) == 1

    before_due = policy.purge_expired(now=NOW + timedelta(days=REVOKE_GRACE_DAYS - 1))
    assert before_due["revoked"] == []
    assert len(db.list_messages(CHAT_ID)) == 1

    after_due = policy.purge_expired(now=NOW + timedelta(days=REVOKE_GRACE_DAYS + 1))
    assert len(after_due["revoked"]) == 1
    assert db.list_messages(CHAT_ID) == []
    # The schedule is cleared so the group is not purged again forever.
    assert policy.pending_purges(NOW + timedelta(days=60)) == []


def test_purge_expired_ignores_reauthorized_group(db: Database) -> None:
    """Re-authorizing cancels the pending purge horizon."""

    _authorize(db)
    ingestor = MessageIngestor(db)
    ingestor.ingest(CHAT_ID, 1, "kept after re-authorizing", _iso(NOW))
    policy = RetentionPolicy(db, make_settings())
    policy.mark_revoked(CHAT_ID, NOW)
    assert policy.clear_revoked(CHAT_ID) is True

    result = policy.purge_expired(now=NOW + timedelta(days=60))

    assert result["revoked"] == []
    assert len(db.list_messages(CHAT_ID)) == 1


def test_retention_tick_is_safe_without_services() -> None:
    asyncio.run(retention_tick(SimpleNamespace(bot_data={}, bot=make_bot(), args=[])))


# ---------------------------------------------------------------------------
# /purge command and confirmation
# ---------------------------------------------------------------------------


def test_cmd_purge_in_group_is_admin_gated(services: Any) -> None:
    authorize_group(services)
    # ``/purge`` uses the real clock, so the fixture dates are relative to it.
    real_now = datetime.now(timezone.utc)
    services.ingestor.ingest(
        CHAT_ID, 1, "old news", _iso(real_now - timedelta(days=400))
    )
    services.ingestor.ingest(CHAT_ID, 2, "new news", _iso(real_now))

    # A plain member is refused and nothing is deleted.
    member_context = make_context(services, bot=bot_with_member_status("member"))
    asyncio.run(
        bot_handlers.cmd_purge(
            Update(
                update_id=1,
                message=make_message("/purge", user=make_user(NON_ADMIN_ID)),
            ),
            member_context,
        )
    )
    assert bot_handlers.PURGE_GROUP_ADMIN_ONLY in sent_text(member_context)
    assert len(services.db.list_messages(CHAT_ID)) == 2

    # A Telegram group administrator may purge.
    admin_context = make_context(services, bot=bot_with_member_status("creator"))
    asyncio.run(
        bot_handlers.cmd_purge(
            Update(
                update_id=2,
                message=make_message("/purge", user=make_user(NON_ADMIN_ID, username="owner")),
            ),
            admin_context,
        )
    )
    remaining = [m.message_id for m in services.db.list_messages(CHAT_ID)]
    assert remaining == [2]
    assert "Purged" in sent_text(admin_context)


def test_cmd_purge_private_requires_confirmation(services: Any) -> None:
    services.ingestor.ingest(
        STUDENT_ID, 1, "pay tuition tomorrow", _iso(NOW), require_authorization=False
    )
    services.db.add_assignment(
        "pay tuition", _iso(NOW + timedelta(days=1)), owner_user_id=STUDENT_ID
    )
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_purge(
            Update(
                update_id=1,
                message=make_message(
                    "/purge",
                    chat_id=STUDENT_ID,
                    chat_type="private",
                    title=None,
                    user=make_user(STUDENT_ID),
                ),
            ),
            context,
        )
    )

    # The prompt is shown, but nothing is deleted until the button is pressed.
    assert bot_handlers.PURGE_CONFIRM_PRIVATE in sent_text(context)
    keyboard = context.bot.send_message.await_args_list[-1].kwargs["reply_markup"]
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert callbacks == ["purge:me", "purge:cancel"]
    assert len(services.db.list_messages(STUDENT_ID)) == 1
    assert len(services.db.list_tasks(STUDENT_ID, include_done=True)) == 1

    # Pressing "Delete everything" performs the purge.
    bot = make_bot()
    callback_context = make_context(services, bot=bot)
    asyncio.run(
        bot_handlers.on_purge_action(
            make_callback_update(STUDENT_ID, "purge:me", bot, chat_id=STUDENT_ID),
            callback_context,
        )
    )

    assert services.db.list_messages(STUDENT_ID) == []
    assert services.db.list_tasks(STUDENT_ID, include_done=True) == []
    assert bot.answer_callback_query.await_args.kwargs["text"] == bot_handlers.PURGE_DONE


def test_purge_callback_cancel_deletes_nothing(services: Any) -> None:
    services.ingestor.ingest(
        STUDENT_ID, 1, "keep me", _iso(NOW), require_authorization=False
    )
    bot = make_bot()
    context = make_context(services, bot=bot)

    asyncio.run(
        bot_handlers.on_purge_action(
            make_callback_update(STUDENT_ID, "purge:cancel", bot, chat_id=STUDENT_ID),
            context,
        )
    )

    assert len(services.db.list_messages(STUDENT_ID)) == 1
    assert bot.answer_callback_query.await_args.kwargs["text"] == bot_handlers.PURGE_CANCELLED


def test_purge_callback_refuses_another_users_archive(services: Any) -> None:
    services.ingestor.ingest(
        STUDENT_ID, 1, "not yours", _iso(NOW), require_authorization=False
    )
    bot = make_bot()
    context = make_context(services, bot=bot)

    asyncio.run(
        bot_handlers.on_purge_action(
            make_callback_update(NON_ADMIN_ID, "purge:me", bot, chat_id=STUDENT_ID),
            context,
        )
    )

    assert len(services.db.list_messages(STUDENT_ID)) == 1
    assert bot.answer_callback_query.await_args.kwargs["text"] == bot_handlers.PURGE_NOT_YOURS


def test_cmd_revoke_schedules_purge_and_keeps_rows(services: Any) -> None:
    authorize_group(services)
    services.ingestor.ingest(CHAT_ID, 1, "kept for now", _iso(NOW))
    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_revoke(
            Update(update_id=1, message=make_message("/revoke", user=make_user(ADMIN_ID))),
            context,
        )
    )

    assert services.db.is_group_authorized(CHAT_ID) is False
    # Rows survive the revoke itself...
    assert len(services.db.list_messages(CHAT_ID)) == 1
    # ...but a purge horizon is recorded for 30 days later.
    rows = services.db.query("SELECT * FROM group_retention WHERE chat_id = ?", (CHAT_ID,))
    assert len(rows) == 1
    revoked_at = datetime.fromisoformat(rows[0]["revoked_at"])
    purge_after = datetime.fromisoformat(rows[0]["purge_after"])
    assert purge_after - revoked_at == timedelta(days=REVOKE_GRACE_DAYS)
