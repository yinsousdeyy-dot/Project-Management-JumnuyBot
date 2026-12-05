"""Regression tests for link resolution and consent callback binding (D-16).

Two defects are covered:

* **Unresolvable source links** -- public groups were always rendered with the
  best-effort ``t.me/c/<id>/<message>`` form, which Telegram cannot resolve.
  The group's public username is now remembered and used for real deep links.
* **Forged approve callbacks** -- ``on_approve`` used to authorize whatever
  ``chat_id`` the (client-controlled) callback data named. It is now bound to
  the chat the button actually lives in.

Every test is offline: storage is ``Database(":memory:")`` (or a temporary
legacy file), Telegram objects are built in memory and handlers run through
:func:`asyncio.run`.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import (
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    Message,
    Update,
    User,
)

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings
from src.models import Message as StoredMessage
from src.source_references import message_link_scoped

BOT_ID = 999
BOT_USERNAME = "testbot"
ADMIN_ID = 1
NON_ADMIN_ID = 42
STUDENT_ID = 500
GROUP_CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009876543210


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings() -> Settings:
    """Return deterministic settings with one configured admin."""

    return Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(ADMIN_ID,),
        bot_username=BOT_USERNAME,
        cache_ttl_seconds=60,
    )


def make_bot() -> AsyncMock:
    """Return an AsyncMock bot that knows its own id."""

    bot = AsyncMock()
    bot.id = BOT_ID
    return bot


def make_user(
    user_id: int = STUDENT_ID,
    *,
    username: str = "student",
    is_bot: bool = False,
) -> User:
    """Return a Telegram user."""

    return User(id=user_id, first_name="Student", is_bot=is_bot, username=username)


def make_message(
    text: str,
    *,
    chat_id: int = GROUP_CHAT_ID,
    message_id: int = 1,
    username: str | None = "cs101group",
    chat_type: str = "supergroup",
) -> Message:
    """Return a group message whose chat may carry a public username."""

    chat = Chat(id=chat_id, type=chat_type, title="CS101", username=username)
    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=make_user(),
        text=text,
    )


def make_update(message: Message | None = None, **kwargs: Any) -> Update:
    """Return an update carrying ``message`` or the supplied update kind."""

    if message is not None:
        return Update(update_id=1, message=message)
    return Update(update_id=1, **kwargs)


def make_context(
    services: Any, *, bot: AsyncMock | None = None, args: list[str] | None = None
) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=bot or make_bot(),
        bot_data={"services": services},
        args=list(args or []),
        error=None,
    )


def make_callback_update(
    actor_id: int, data: str, bot: AsyncMock, *, chat_id: int = GROUP_CHAT_ID
) -> Update:
    """Return an update for an inline-keyboard callback in ``chat_id``."""

    message = Message(
        message_id=10,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="supergroup", title="CS101"),
        from_user=make_user(BOT_ID, username=BOT_USERNAME, is_bot=True),
        text="Consent prompt",
    )
    query = CallbackQuery(
        id="callback-1",
        from_user=make_user(actor_id),
        chat_instance="chat-instance",
        message=message,
        data=data,
    )
    message.set_bot(bot)
    query.set_bot(bot)
    update = Update(update_id=2, callback_query=query)
    update.set_bot(bot)
    return update


def bot_with_member_status(status: str) -> AsyncMock:
    """Return a bot whose ``get_chat_member`` reports ``status``."""

    bot = make_bot()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=status))
    return bot


def sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text the mocked bot sent."""

    return "".join(
        str(call.kwargs.get("text", ""))
        for call in context.bot.send_message.await_args_list
    )


@pytest.fixture()
def services() -> Any:
    """Provide BotServices on an isolated in-memory database."""

    database = Database(":memory:")
    built = build_services(make_settings(), db=database)
    try:
        yield built
    finally:
        database.close()


def columns(db: Database, table: str) -> set[str]:
    """Return the column names of ``table``."""

    return {row["name"] for row in db.query(f"PRAGMA table_info({table})")}


def register_group(services: Any, chat_id: int = GROUP_CHAT_ID) -> None:
    """Register a group and authorize it through the real connector."""

    services.groups.on_bot_added(chat_id, "CS101", ADMIN_ID)
    assert services.groups.on_authorize(chat_id, ADMIN_ID)["ok"] is True


# ---------------------------------------------------------------------------
# Group username storage
# ---------------------------------------------------------------------------


def test_group_username_roundtrip_strips_at_sign(db: Database) -> None:
    """``set_group_username`` stores a bare handle and reads it back."""

    assert db.get_group_username(GROUP_CHAT_ID) == ""

    db.set_group_username(GROUP_CHAT_ID, "@cs101group")

    assert db.get_group_username(GROUP_CHAT_ID) == "cs101group"


def test_group_username_update_keeps_consent_and_title(db: Database) -> None:
    """Recording a username never disturbs authorization or the stored title."""

    db.upsert_group(GROUP_CHAT_ID, "CS101", authorized=True)

    db.set_group_username(GROUP_CHAT_ID, "cs101group")

    rows = db.query("SELECT * FROM groups WHERE chat_id = ?", (GROUP_CHAT_ID,))
    assert len(rows) == 1
    assert rows[0]["title"] == "CS101"
    assert rows[0]["authorized"] == 1
    assert rows[0]["username"] == "cs101group"
    assert db.is_group_authorized(GROUP_CHAT_ID) is True


def test_group_username_creates_a_row_for_an_unknown_chat(db: Database) -> None:
    """A username for a chat with no row inserts an unauthorized record."""

    db.set_group_username(OTHER_CHAT_ID, "cs102group")

    assert db.get_group_username(OTHER_CHAT_ID) == "cs102group"
    assert db.is_group_authorized(OTHER_CHAT_ID) is False


def test_migration_adds_username_column_to_an_old_groups_table(tmp_path: Any) -> None:
    """Opening a pre-username database adds the column and keeps old rows."""

    path = tmp_path / "legacy-groups.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            authorized INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO groups (chat_id, title, authorized, created_at, updated_at)
        VALUES (-1001234567890, 'Legacy group', 1, 'x', 'x');
        """
    )
    connection.commit()
    connection.close()

    database = Database(str(path))
    try:
        assert "username" in columns(database, "groups")
        assert database.get_group_username(GROUP_CHAT_ID) == ""
        assert database.is_group_authorized(GROUP_CHAT_ID) is True

        database.set_group_username(GROUP_CHAT_ID, "legacygroup")
        assert database.get_group_username(GROUP_CHAT_ID) == "legacygroup"
        assert database.is_group_authorized(GROUP_CHAT_ID) is True
    finally:
        database.close()


# ---------------------------------------------------------------------------
# message_link_scoped
# ---------------------------------------------------------------------------


def test_message_link_scoped_uses_the_public_username_when_known(
    db: Database,
) -> None:
    """A public group yields a resolvable ``t.me/<username>/<id>`` link."""

    db.set_group_username(GROUP_CHAT_ID, "cs101group")

    assert (
        message_link_scoped(db, GROUP_CHAT_ID, 42)
        == "https://t.me/cs101group/42"
    )


def test_message_link_scoped_falls_back_to_c_links_for_private_groups(
    db: Database,
) -> None:
    """Without a username the historical best-effort ``/c/`` link is kept."""

    assert (
        message_link_scoped(db, GROUP_CHAT_ID, 42)
        == "https://t.me/c/1234567890/42"
    )
    assert message_link_scoped(db, GROUP_CHAT_ID, 0) == ""


def test_message_link_scoped_survives_a_broken_lookup() -> None:
    """A storage that cannot answer yields the fallback link, never a crash."""

    class BrokenLookup:
        def get_group_username(self, chat_id: int) -> str:
            raise RuntimeError("database is gone")

    assert (
        message_link_scoped(BrokenLookup(), GROUP_CHAT_ID, 7)
        == "https://t.me/c/1234567890/7"
    )


# ---------------------------------------------------------------------------
# Handlers remember the username
# ---------------------------------------------------------------------------


def test_start_in_public_group_records_the_username(services: Any) -> None:
    """``/start`` in a public group stores the chat username for later links."""

    context = make_context(services)

    asyncio.run(
        bot_handlers.cmd_start(
            make_update(make_message("/start", username="@cs101group")), context
        )
    )

    assert services.db.get_group_username(GROUP_CHAT_ID) == "cs101group"


def test_bot_added_records_the_group_username(services: Any) -> None:
    """The membership update also stores the username of the group."""

    context = make_context(services)
    bot_user = make_user(BOT_ID, username=BOT_USERNAME, is_bot=True)
    member_update = ChatMemberUpdated(
        chat=Chat(id=GROUP_CHAT_ID, type="supergroup", title="CS101", username="cs101group"),
        from_user=make_user(ADMIN_ID, username="admin"),
        date=datetime.now(timezone.utc),
        old_chat_member=ChatMemberLeft(bot_user),
        new_chat_member=ChatMemberMember(bot_user),
    )

    asyncio.run(
        bot_handlers.on_my_chat_member(make_update(my_chat_member=member_update), context)
    )

    assert services.db.get_group_username(GROUP_CHAT_ID) == "cs101group"


def test_private_start_does_not_store_a_group_username(services: Any) -> None:
    """A private chat never creates a groups row through ``/start``."""

    context = make_context(services)
    message = make_message(
        "/start", chat_id=STUDENT_ID, username="student", chat_type="private"
    )

    asyncio.run(bot_handlers.cmd_start(make_update(message), context))

    assert services.db.query("SELECT * FROM groups") == []


# ---------------------------------------------------------------------------
# Search output uses the stored username
# ---------------------------------------------------------------------------


def test_format_hits_uses_a_username_lookup(services: Any) -> None:
    """``_format_hits`` renders public links when a lookup is supplied."""

    services.db.set_group_username(GROUP_CHAT_ID, "cs101group")
    hit = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=GROUP_CHAT_ID,
            message_id=5,
            text="lab report deadline",
            date="2026-12-01T00:00:00+00:00",
        )
    )

    text = bot_handlers._format_hits([hit], services.db.get_group_username)

    assert "https://t.me/cs101group/5" in text
    assert "/c/1234567890/5" not in text


def test_format_hits_without_a_lookup_keeps_the_old_output(services: Any) -> None:
    """The default signature stays backwards compatible."""

    services.db.set_group_username(GROUP_CHAT_ID, "cs101group")
    hit = SimpleNamespace(
        message=SimpleNamespace(
            chat_id=GROUP_CHAT_ID,
            message_id=5,
            text="lab report deadline",
            date="",
        )
    )

    text = bot_handlers._format_hits([hit])

    assert "https://t.me/c/1234567890/5" in text


def test_ask_answers_with_public_links(services: Any) -> None:
    """``/ask`` end to end links public groups by username."""

    register_group(services)
    services.db.set_group_username(GROUP_CHAT_ID, "cs101group")
    services.ingestor.ingest(
        GROUP_CHAT_ID,
        1,
        "The submission deadline for the lab report is 2026-12-01.",
        datetime.now(timezone.utc).isoformat(),
        user_id=STUDENT_ID,
    )
    context = make_context(services, args=["deadline"])

    asyncio.run(
        bot_handlers.cmd_ask(
            make_update(make_message("/ask deadline", message_id=2)), context
        )
    )

    text = sent_text(context)
    assert "https://t.me/cs101group/1" in text
    assert "/c/1234567890/1" not in text


def test_personal_assistant_renders_public_links(services: Any) -> None:
    """``_render_hit`` resolves the username stored for the message's chat."""

    services.db.set_group_username(GROUP_CHAT_ID, "cs101group")
    assistant = services.assistant
    stored = StoredMessage(
        chat_id=GROUP_CHAT_ID,
        message_id=9,
        text="lab report deadline",
        date="2026-12-01T00:00:00+00:00",
        user_id=STUDENT_ID,
    )

    entry = assistant._render_hit(1, stored)

    assert "https://t.me/cs101group/9" in entry


def test_personal_assistant_accepts_an_explicit_username(services: Any) -> None:
    """An explicit username wins over the stored one."""

    services.db.set_group_username(GROUP_CHAT_ID, "storedgroup")
    stored = StoredMessage(
        chat_id=GROUP_CHAT_ID,
        message_id=9,
        text="lab report deadline",
        date="2026-12-01T00:00:00+00:00",
        user_id=STUDENT_ID,
    )

    entry = services.assistant._render_hit(1, stored, username="explicitgroup")

    assert "https://t.me/explicitgroup/9" in entry


def test_personal_assistant_search_uses_the_stored_username(services: Any) -> None:
    """Private-chat search output links a public group by username."""

    register_group(services)
    services.db.set_group_username(GROUP_CHAT_ID, "cs101group")
    services.ingestor.ingest(
        GROUP_CHAT_ID,
        3,
        "The lab report deadline is 2026-12-01.",
        datetime.now(timezone.utc).isoformat(),
        user_id=STUDENT_ID,
    )

    result = services.assistant.handle_search(STUDENT_ID, "lab report deadline")

    assert result["ok"] is True
    assert "https://t.me/cs101group/3" in result["reply"]


# ---------------------------------------------------------------------------
# Approve callback is bound to the effective chat
# ---------------------------------------------------------------------------


def test_approve_ignores_a_mismatched_callback_chat_id(services: Any) -> None:
    """A forged ``approve:<other-chat>`` authorizes only the button's own chat."""

    services.groups.on_bot_added(GROUP_CHAT_ID, "CS101", ADMIN_ID)
    services.groups.on_bot_added(OTHER_CHAT_ID, "CS102", ADMIN_ID)
    bot = bot_with_member_status("administrator")
    context = make_context(services, bot=bot)
    update = make_callback_update(
        NON_ADMIN_ID, f"approve:{OTHER_CHAT_ID}", bot, chat_id=GROUP_CHAT_ID
    )

    asyncio.run(bot_handlers.on_approve(update, context))

    assert services.db.is_group_authorized(GROUP_CHAT_ID) is True
    assert services.db.is_group_authorized(OTHER_CHAT_ID) is False


def test_approve_with_matching_ids_still_works(services: Any) -> None:
    """The normal consent keyboard path is unchanged."""

    services.groups.on_bot_added(GROUP_CHAT_ID, "CS101", ADMIN_ID)
    bot = make_bot()
    context = make_context(services, bot=bot)
    update = make_callback_update(ADMIN_ID, f"approve:{GROUP_CHAT_ID}", bot)

    asyncio.run(bot_handlers.on_approve(update, context))

    assert services.db.is_group_authorized(GROUP_CHAT_ID) is True
    assert bot.answer_callback_query.await_args.kwargs["show_alert"] is False


def test_approve_pattern_still_matches_the_consent_keyboard() -> None:
    """``_APPROVE_PATTERN`` accepts exactly the callback data it emits."""

    import re

    assert re.fullmatch(bot_handlers._APPROVE_PATTERN, f"approve:{GROUP_CHAT_ID}")
    assert re.fullmatch(bot_handlers._APPROVE_PATTERN, "approve:123")
    assert re.fullmatch(bot_handlers._APPROVE_PATTERN, "approve:abc") is None
