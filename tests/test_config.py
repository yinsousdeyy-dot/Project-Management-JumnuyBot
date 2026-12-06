"""Tests for the SCRUM-38 configuration and storage foundation."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from src.config import (
    INDEXES,
    TABLE_SCHEMA,
    _COLUMN_MIGRATIONS,
    Database,
    Settings,
    load_settings,
)
from src.models import Message, SearchHit, SourceRef

#: Every table ``Database.initialize()`` creates. Per-user call tables joined
#: the five Sprint 3 tables in SCRUM-47; lazily-created tables (``phone_otps``,
#: ``message_edits``, ``group_retention``) are deliberately absent.
EXPECTED_TABLES = {
    "users",
    "groups",
    "messages",
    "assignments",
    "reminders",
    "call_log",
    "user_phones",
}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_load_settings_defaults_when_env_empty() -> None:
    settings = load_settings({})

    assert settings == Settings()
    assert settings.telegram_bot_token == ""
    assert settings.rayu_api_key == ""
    assert settings.rayu_base_url == "https://gateway.rayucode.com/v1"
    assert settings.rayu_model == "deepseek-v4.1-flash-1017-cloud"
    assert settings.database_path == "jumnuybot.db"
    assert settings.cache_ttl_seconds == 300
    assert settings.default_timezone == "UTC"
    assert settings.reminder_lead_minutes == 60
    assert settings.admin_user_ids == ()
    assert settings.bot_username == "jumnuybot"


def test_load_settings_reads_all_env_vars() -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": "token-from-env",
        "RAYU_API_KEY": "key-from-env",
        "RAYU_BASE_URL": "https://rayu.example.invalid/v1",
        "RAYU_MODEL": "model-from-env",
        "DATABASE_PATH": "/tmp/jumnuybot-test.db",
        "CACHE_TTL_SECONDS": "42",
        "DEFAULT_TIMEZONE": "Asia/Bangkok",
        "REMINDER_LEAD_MINUTES": "15",
        "ADMIN_USER_IDS": "1, 2,not-a-number,, 3",
        "BOT_USERNAME": "demo_bot",
    }

    settings = load_settings(env)

    assert settings.telegram_bot_token == "token-from-env"
    assert settings.rayu_api_key == "key-from-env"
    assert settings.rayu_base_url == "https://rayu.example.invalid/v1"
    assert settings.rayu_model == "model-from-env"
    assert settings.database_path == "/tmp/jumnuybot-test.db"
    assert settings.cache_ttl_seconds == 42
    assert settings.default_timezone == "Asia/Bangkok"
    assert settings.reminder_lead_minutes == 15
    assert settings.admin_user_ids == (1, 2, 3)
    assert settings.bot_username == "demo_bot"


@pytest.mark.parametrize(
    ("env", "expected_ttl", "expected_lead"),
    [
        ({"CACHE_TTL_SECONDS": "abc", "REMINDER_LEAD_MINUTES": "oops"}, 300, 60),
        ({"CACHE_TTL_SECONDS": "", "REMINDER_LEAD_MINUTES": "  "}, 300, 60),
        ({"CACHE_TTL_SECONDS": " 7 ", "REMINDER_LEAD_MINUTES": " 90 "}, 7, 90),
    ],
)
def test_load_settings_invalid_integers_fall_back(
    env: dict[str, str], expected_ttl: int, expected_lead: int
) -> None:
    settings = load_settings(env)

    assert settings.cache_ttl_seconds == expected_ttl
    assert settings.reminder_lead_minutes == expected_lead


def test_settings_is_frozen() -> None:
    settings = Settings()

    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.bot_username = "changed"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Personal assistant settings (Phase 1)
# ---------------------------------------------------------------------------


def test_assistant_settings_defaults() -> None:
    settings = Settings()

    assert settings.twilio_account_sid == ""
    assert settings.twilio_auth_token == ""
    assert settings.twilio_from_number == ""
    assert settings.owner_phone_number == ""
    assert settings.call_escalation_enabled is True
    assert settings.call_rate_limit_per_hour == 3
    assert settings.critical_call_window_hours == 24
    assert settings.recap_hours == 24


def test_assistant_settings_read_from_env() -> None:
    env = {
        "TWILIO_ACCOUNT_SID": "AC-test-sid",
        "TWILIO_AUTH_TOKEN": "test-token",
        "TWILIO_FROM_NUMBER": "+15550001111",
        "OWNER_PHONE_NUMBER": "+15550002222",
        "CALL_ESCALATION_ENABLED": "false",
        "CALL_RATE_LIMIT_PER_HOUR": "5",
        "CRITICAL_CALL_WINDOW_HOURS": "12",
        "RECAP_HOURS": "8",
    }

    settings = load_settings(env)

    assert settings.twilio_account_sid == "AC-test-sid"
    assert settings.twilio_auth_token == "test-token"
    assert settings.twilio_from_number == "+15550001111"
    assert settings.owner_phone_number == "+15550002222"
    assert settings.call_escalation_enabled is False
    assert settings.call_rate_limit_per_hour == 5
    assert settings.critical_call_window_hours == 12
    assert settings.recap_hours == 8


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " On "])
def test_call_escalation_enabled_truthy_values(value: str) -> None:
    assert load_settings({"CALL_ESCALATION_ENABLED": value}).call_escalation_enabled


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "no", "off", " Off "])
def test_call_escalation_enabled_falsy_values(value: str) -> None:
    assert load_settings({"CALL_ESCALATION_ENABLED": value}).call_escalation_enabled is False


@pytest.mark.parametrize("value", ["", "maybe", "2"])
def test_call_escalation_enabled_unknown_values_use_default(value: str) -> None:
    assert load_settings({"CALL_ESCALATION_ENABLED": value}).call_escalation_enabled is True
    assert Settings(call_escalation_enabled=False).call_escalation_enabled is False


@pytest.mark.parametrize(
    "env",
    [
        {"CALL_RATE_LIMIT_PER_HOUR": "junk"},
        {"CRITICAL_CALL_WINDOW_HOURS": "junk"},
        {"RECAP_HOURS": "junk"},
        {"CALL_RATE_LIMIT_PER_HOUR": "", "RECAP_HOURS": "  "},
    ],
)
def test_assistant_integer_settings_fall_back(env: dict[str, str]) -> None:
    settings = load_settings(env)

    assert settings.call_rate_limit_per_hour == 3
    assert settings.critical_call_window_hours == 24
    assert settings.recap_hours == 24


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_schema_covers_exactly_five_tables() -> None:
    assert set(TABLE_SCHEMA) == EXPECTED_TABLES
    for name, statement in TABLE_SCHEMA.items():
        assert "CREATE TABLE IF NOT EXISTS" in statement
        assert f"IF NOT EXISTS {name}" in statement


def test_initialize_creates_exactly_five_tables(db: Database) -> None:
    rows = db.query(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )

    assert len(rows) == len(EXPECTED_TABLES)
    assert {row["name"] for row in rows} == EXPECTED_TABLES


def test_initialize_creates_indexes(db: Database) -> None:
    names = {
        row["name"]
        for row in db.query(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        )
    }

    assert len(INDEXES) >= 3
    assert {
        "idx_messages_chat_date",
        "idx_assignments_due_date",
        "idx_reminders_remind_at",
    } <= names


def test_initialize_is_idempotent(db: Database) -> None:
    db.initialize()
    db.initialize()

    rows = db.query(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    assert len(rows) == len(EXPECTED_TABLES)


def test_memory_databases_are_isolated() -> None:
    first = Database(":memory:")
    second = Database(":memory:")
    try:
        first.upsert_user(1, username="only-in-first")
        assert first.get_user(1) is not None
        assert second.get_user(1) is None
    finally:
        first.close()
        second.close()


def test_file_database_persists_between_instances(tmp_path) -> None:
    path = tmp_path / "jumnuybot-test.db"

    first = Database(str(path))
    first.upsert_user(5, username="persisted")
    first.close()

    second = Database(str(path))
    try:
        user = second.get_user(5)
        assert user is not None
        assert user["username"] == "persisted"
    finally:
        second.close()


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


def test_user_upsert_and_get(db: Database) -> None:
    assert db.get_user(7) is None

    db.upsert_user(7, username="ann", timezone="Asia/Bangkok", alert_lead_minutes=30)
    user = db.get_user(7)

    assert user is not None
    assert user["user_id"] == 7
    assert user["username"] == "ann"
    assert user["timezone"] == "Asia/Bangkok"
    assert user["alert_lead_minutes"] == 30
    assert user["created_at"]

    created_at = user["created_at"]
    db.upsert_user(7, username="ann-updated", timezone="UTC", alert_lead_minutes=45)
    updated = db.get_user(7)

    assert updated is not None
    assert updated["username"] == "ann-updated"
    assert updated["timezone"] == "UTC"
    assert updated["alert_lead_minutes"] == 45
    assert updated["created_at"] == created_at


def test_user_defaults(db: Database) -> None:
    db.upsert_user(8)

    user = db.get_user(8)

    assert user is not None
    assert user["username"] == ""
    assert user["timezone"] == "UTC"
    assert user["alert_lead_minutes"] == 60


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------


def test_group_authorization_flow(db: Database) -> None:
    assert db.is_group_authorized(-1001) is False

    db.upsert_group(-1001, title="CS101")
    assert db.is_group_authorized(-1001) is False

    db.set_group_authorized(-1001, True)
    assert db.is_group_authorized(-1001) is True

    db.set_group_authorized(-1001, False)
    assert db.is_group_authorized(-1001) is False


def test_group_upsert_updates_title_and_authorization(db: Database) -> None:
    db.upsert_group(-2002, title="Old title", authorized=False)
    db.upsert_group(-2002, title="New title", authorized=True)

    groups = db.query("SELECT * FROM groups WHERE chat_id = ?", (-2002,))

    assert len(groups) == 1
    assert groups[0]["title"] == "New title"
    assert db.is_group_authorized(-2002) is True


def test_set_group_authorized_creates_missing_group(db: Database) -> None:
    db.set_group_authorized(-3003, True)

    rows = db.query("SELECT * FROM groups WHERE chat_id = ?", (-3003,))
    assert len(rows) == 1
    assert rows[0]["authorized"] == 1


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def test_message_add_get_and_duplicate(db: Database) -> None:
    message = Message(
        chat_id=-1001,
        message_id=10,
        text="Homework due Friday",
        date="2026-01-10T09:00:00+00:00",
        user_id=7,
        sender_name="Ann",
    )

    assert db.add_message(message) is True
    assert db.add_message(message) is False  # duplicate primary key
    assert db.get_message(-1001, 10) == message
    assert db.get_message(-1001, 99) is None


def test_list_messages_filters_and_order(db: Database) -> None:
    first = Message(-1001, 10, "first", "2026-01-10T09:00:00+00:00", 7, "Ann")
    second = Message(-1001, 11, "second", "2026-02-01T09:00:00+00:00", 7, "Ann")
    other = Message(-1002, 1, "other chat", "2026-01-20T09:00:00+00:00", 8, "Bob")
    for message in (second, other, first):
        assert db.add_message(message) is True

    assert [m.message_id for m in db.list_messages(chat_id=-1001)] == [10, 11]
    assert [m.message_id for m in db.list_messages()] == [10, 1, 11]
    assert [
        m.message_id
        for m in db.list_messages(chat_id=-1001, since="2026-01-15T00:00:00+00:00")
    ] == [11]


def test_delete_messages_for_chat(db: Database) -> None:
    db.add_message(Message(-1001, 1, "a", "2026-01-01T00:00:00+00:00"))
    db.add_message(Message(-1001, 2, "b", "2026-01-02T00:00:00+00:00"))
    db.add_message(Message(-1002, 1, "c", "2026-01-03T00:00:00+00:00"))

    assert db.delete_messages_for_chat(-1001) == 2
    assert db.list_messages(chat_id=-1001) == []
    assert len(db.list_messages(chat_id=-1002)) == 1
    assert db.delete_messages_for_chat(-1001) == 0


# ---------------------------------------------------------------------------
# Assignments
# ---------------------------------------------------------------------------


def test_assignment_create_get_and_list(db: Database) -> None:
    assignment_id = db.add_assignment(
        "Essay",
        "2026-03-01T23:59:00+00:00",
        source_chat_id=-1001,
        source_message_id=10,
        owner_user_id=7,
    )
    other_id = db.add_assignment(
        "Lab report",
        "2026-03-02T23:59:00+00:00",
        source_chat_id=-1002,
        status="done",
    )

    assert isinstance(assignment_id, int)
    assert assignment_id > 0

    row = db.get_assignment(assignment_id)
    assert row is not None
    assert row["title"] == "Essay"
    assert row["due_date"] == "2026-03-01T23:59:00+00:00"
    assert row["source_chat_id"] == -1001
    assert row["source_message_id"] == 10
    assert row["owner_user_id"] == 7
    assert row["status"] == "candidate"
    assert row["created_at"]
    assert row["updated_at"]
    assert db.get_assignment(999_999) is None

    candidates = db.list_assignments(status="candidate")
    assert [item["id"] for item in candidates] == [assignment_id]

    in_other_chat = db.list_assignments(chat_id=-1002)
    assert [item["id"] for item in in_other_chat] == [other_id]


def test_assignment_reschedule_via_update(db: Database) -> None:
    assignment_id = db.add_assignment("Quiz", "2026-03-01T23:59:00+00:00")

    assert (
        db.update_assignment(
            assignment_id,
            due_date="2026-03-08T23:59:00+00:00",
            status="confirmed",
        )
        is True
    )

    row = db.get_assignment(assignment_id)
    assert row is not None
    assert row["due_date"] == "2026-03-08T23:59:00+00:00"
    assert row["status"] == "confirmed"
    assert row["updated_at"]


def test_update_assignment_ignores_unknown_fields(db: Database) -> None:
    assignment_id = db.add_assignment("Quiz", "2026-03-01T23:59:00+00:00")

    assert db.update_assignment(assignment_id, title="Quiz 1", evil_column="x") is True

    row = db.get_assignment(assignment_id)
    assert row is not None
    assert row["title"] == "Quiz 1"
    assert "evil_column" not in row


def test_update_and_delete_missing_assignment(db: Database) -> None:
    assert db.update_assignment(999_999, title="nope") is False
    assert db.delete_assignment(999_999) is False


def test_delete_assignment(db: Database) -> None:
    assignment_id = db.add_assignment("Lab", "2026-04-01T00:00:00+00:00")

    assert db.delete_assignment(assignment_id) is True
    assert db.get_assignment(assignment_id) is None
    assert db.delete_assignment(assignment_id) is False


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------


def test_reminder_create_and_list(db: Database) -> None:
    assignment_id = db.add_assignment("Thesis", "2026-05-01T00:00:00+00:00")

    later = db.add_reminder(assignment_id, 7, "2026-04-30T09:00:00+00:00")
    earlier = db.add_reminder(
        assignment_id, 8, "2026-04-29T09:00:00+00:00", sent=1
    )

    assert isinstance(later, int) and later > 0
    assert isinstance(earlier, int) and earlier > 0
    assert later != earlier

    all_reminders = db.list_reminders()
    assert [row["id"] for row in all_reminders] == [earlier, later]
    assert all_reminders[0]["sent"] == 1
    assert all_reminders[1]["sent"] == 0
    assert all_reminders[0]["created_at"]

    user_reminders = db.list_reminders(user_id=7)
    assert len(user_reminders) == 1
    assert user_reminders[0]["id"] == later
    assert user_reminders[0]["assignment_id"] == assignment_id
    assert user_reminders[0]["remind_at"] == "2026-04-30T09:00:00+00:00"
    assert db.list_reminders(user_id=999) == []


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def test_message_row_roundtrip() -> None:
    message = Message(-1001, 10, "hello", "2026-01-10T09:00:00+00:00", 7, "Ann")

    row = message.to_row()
    assert row == {
        "chat_id": -1001,
        "message_id": 10,
        "text": "hello",
        "date": "2026-01-10T09:00:00+00:00",
        "user_id": 7,
        "sender_name": "Ann",
    }
    assert Message.from_row(row) == message
    assert Message.from_row(dict(row)) == message


def test_search_hit_and_source_ref() -> None:
    message = Message(-1001, 10, "hello", "2026-01-10T09:00:00+00:00")
    hit = SearchHit(message=message, score=1.5)

    assert hit.message == message
    assert hit.score == 1.5

    ref = SourceRef(
        chat_id=-1001,
        message_id=10,
        label="Ann: hello",
        url="https://t.me/c/1001/10",
    )
    assert ref.as_dict() == {
        "chat_id": -1001,
        "message_id": 10,
        "label": "Ann: hello",
        "url": "https://t.me/c/1001/10",
    }


# ---------------------------------------------------------------------------
# Column migrations (Phase 1)
# ---------------------------------------------------------------------------


def _columns(db: Database, table: str) -> set[str]:
    """Return the column names of ``table``."""

    return {row["name"] for row in db.query(f"PRAGMA table_info({table})")}


def test_schema_declares_assistant_columns(db: Database) -> None:
    assert {
        "media_type",
        "file_name",
        "file_id",
        "mime_type",
        "file_size",
    } <= _columns(db, "messages")
    assert {
        "priority",
        "urgency",
        "urgent",
        "call_placed",
        "last_call_at",
        "notes",
    } <= _columns(db, "assignments")
    assert "last_recap_at" in _columns(db, "users")


def test_column_migrations_only_name_existing_tables() -> None:
    assert set(_COLUMN_MIGRATIONS) <= set(TABLE_SCHEMA)
    assert set(TABLE_SCHEMA) == EXPECTED_TABLES


def test_migration_adds_columns_to_an_old_database(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE users (
            user_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL DEFAULT '',
            timezone TEXT NOT NULL DEFAULT 'UTC',
            alert_lead_minutes INTEGER NOT NULL DEFAULT 60,
            created_at TEXT NOT NULL
        );
        CREATE TABLE messages (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL DEFAULT 0,
            sender_name TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, message_id)
        );
        CREATE TABLE assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            due_date TEXT,
            source_chat_id INTEGER,
            source_message_id INTEGER,
            owner_user_id INTEGER,
            status TEXT NOT NULL DEFAULT 'candidate',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO messages
            (chat_id, message_id, text, date, created_at)
        VALUES (-1, 1, 'legacy row', '2026-01-01T00:00:00+00:00', 'x');
        """
    )
    connection.commit()
    connection.close()

    database = Database(str(path))
    try:
        assert {"media_type", "file_size"} <= _columns(database, "messages")
        assert {"priority", "notes"} <= _columns(database, "assignments")
        assert "last_recap_at" in _columns(database, "users")

        legacy = database.get_message(-1, 1)
        assert legacy is not None
        assert legacy.text == "legacy row"
        assert legacy.media_type == ""
        assert legacy.file_size == 0
        assert legacy.has_media is False

        # Existing rows receive the declared defaults.
        row = database.query("SELECT priority, urgent FROM assignments")
        assert row == []

        # Migration is idempotent.
        database.initialize()
        assert len(_columns(database, "messages")) >= 12
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Media round trip and listing (Phase 1)
# ---------------------------------------------------------------------------


def test_to_row_keeps_legacy_shape_without_media() -> None:
    message = Message(-1001, 10, "hello", "2026-01-10T09:00:00+00:00", 7, "Ann")

    assert set(message.to_row()) == {
        "chat_id",
        "message_id",
        "text",
        "date",
        "user_id",
        "sender_name",
    }
    assert message.has_media is False


def test_to_row_adds_media_keys_when_present() -> None:
    message = Message(
        -1001,
        10,
        "[photo]",
        "2026-01-10T09:00:00+00:00",
        media_type="photo",
        file_id="file-1",
        mime_type="image/jpeg",
        file_size=2048,
    )

    row = message.to_row()

    assert row["media_type"] == "photo"
    assert row["file_id"] == "file-1"
    assert row["mime_type"] == "image/jpeg"
    assert row["file_size"] == 2048
    assert row["file_name"] == ""
    assert message.has_media is True
    assert Message.from_row(row) == message


def test_from_row_tolerates_missing_and_junk_media_values() -> None:
    row = {
        "chat_id": -1,
        "message_id": 2,
        "text": "[document: a.pdf]",
        "date": "2026-01-01T00:00:00+00:00",
        "file_size": "not-a-number",
        "media_type": None,
    }

    message = Message.from_row(row)

    assert message.media_type == ""
    assert message.file_size == 0
    assert message.has_media is False


def test_add_message_persists_media_columns(db: Database) -> None:
    message = Message(
        -1001,
        30,
        "[document: handout.pdf]",
        "2026-01-10T09:00:00+00:00",
        media_type="document",
        file_name="handout.pdf",
        file_id="doc-1",
        mime_type="application/pdf",
        file_size=4096,
    )

    assert db.add_message(message) is True
    stored = db.get_message(-1001, 30)

    assert stored == message
    assert stored is not None
    assert stored.file_name == "handout.pdf"
    assert stored.file_size == 4096


def test_list_messages_for_chats_filters(db: Database) -> None:
    db.add_message(Message(-1, 1, "a", "2026-01-01T00:00:00+00:00"))
    db.add_message(Message(-1, 2, "[photo]", "2026-01-02T00:00:00+00:00",
                           media_type="photo", file_id="p1"))
    db.add_message(Message(-2, 1, "b", "2026-01-03T00:00:00+00:00"))
    db.add_message(Message(-3, 1, "c", "2026-01-04T00:00:00+00:00"))

    both = db.list_messages_for_chats([-1, -2])
    assert [(m.chat_id, m.message_id) for m in both] == [(-1, 1), (-1, 2), (-2, 1)]

    since = db.list_messages_for_chats([-1, -2], since="2026-01-02T00:00:00+00:00")
    assert [(m.chat_id, m.message_id) for m in since] == [(-1, 2), (-2, 1)]

    media = db.list_messages_for_chats([-1, -2], media_only=True)
    assert [(m.chat_id, m.message_id) for m in media] == [(-1, 2)]

    assert db.list_messages_for_chats([]) == []


# ---------------------------------------------------------------------------
# Reminders, tasks, recaps and calls (Phase 1)
# ---------------------------------------------------------------------------


def test_mark_reminder_sent(db: Database) -> None:
    assignment_id = db.add_assignment("Thesis", "2026-05-01T00:00:00+00:00")
    reminder_id = db.add_reminder(assignment_id, 7, "2026-04-30T09:00:00+00:00")

    assert db.mark_reminder_sent(reminder_id) is True
    assert db.list_reminders(user_id=7)[0]["sent"] == 1
    assert db.mark_reminder_sent(999_999) is False


def test_list_due_reminders_joins_assignment(db: Database) -> None:
    assignment_id = db.add_assignment(
        "Lab report", "2026-04-30T12:00:00+00:00", owner_user_id=7
    )
    db.update_assignment(assignment_id, priority="high", urgent=1, status="confirmed")
    due_id = db.add_reminder(assignment_id, 7, "2026-04-30T08:00:00+00:00")
    db.add_reminder(assignment_id, 7, "2026-05-02T08:00:00+00:00")
    sent_id = db.add_reminder(assignment_id, 7, "2026-04-29T08:00:00+00:00", sent=1)

    rows = db.list_due_reminders("2026-04-30T09:00:00+00:00")

    assert [row["id"] for row in rows] == [due_id]
    assert rows[0]["title"] == "Lab report"
    assert rows[0]["due_date"] == "2026-04-30T12:00:00+00:00"
    assert rows[0]["priority"] == "high"
    assert rows[0]["urgent"] == 1
    assert rows[0]["status"] == "confirmed"

    assert db.list_due_reminders("2026-04-30T09:00:00+00:00", user_id=99) == []
    assert db.list_due_reminders("2026-04-28T00:00:00+00:00") == []
    assert db.list_due_reminders("2026-04-30T09:00:00+00:00", user_id=7)[0]["id"] == due_id
    assert sent_id not in [row["id"] for row in rows]


def test_list_due_reminders_never_raises(db: Database) -> None:
    db.close()

    assert db.list_due_reminders("2026-04-30T09:00:00+00:00") == []


def test_list_tasks_orders_by_urgency_then_due_date(db: Database) -> None:
    no_due = db.add_assignment("No due date", None)  # type: ignore[arg-type]
    late = db.add_assignment("Later", "2026-05-10T00:00:00+00:00")
    soon = db.add_assignment("Sooner", "2026-05-01T00:00:00+00:00")
    urgent_soon = db.add_assignment("Urgent sooner", "2026-05-02T00:00:00+00:00")
    db.update_assignment(urgent_soon, urgent=1)

    tasks = db.list_tasks()

    assert [task["id"] for task in tasks] == [urgent_soon, soon, late, no_due]


def test_list_tasks_filters_owner_status_and_done(db: Database) -> None:
    owned = db.add_assignment("Owned", "2026-05-01T00:00:00+00:00", owner_user_id=7)
    other = db.add_assignment("Other", "2026-05-01T00:00:00+00:00", owner_user_id=8)
    done = db.add_assignment("Done", "2026-05-01T00:00:00+00:00", owner_user_id=7)
    db.update_assignment(done, status="done")

    assert [t["id"] for t in db.list_tasks(user_id=7)] == [owned]
    assert [t["id"] for t in db.list_tasks(user_id=8)] == [other]
    assert [t["id"] for t in db.list_tasks(user_id=7, include_done=True)] == [
        owned,
        done,
    ]
    assert [t["id"] for t in db.list_tasks(status="done")] == [done]


def test_set_user_recap_creates_and_updates(db: Database) -> None:
    db.set_user_recap(7, "2026-11-29T10:00:00+00:00")

    user = db.get_user(7)
    assert user is not None
    assert user["last_recap_at"] == "2026-11-29T10:00:00+00:00"
    assert user["created_at"]

    db.set_user_recap(7, "2026-11-30T10:00:00+00:00")
    updated = db.get_user(7)
    assert updated is not None
    assert updated["last_recap_at"] == "2026-11-30T10:00:00+00:00"
    assert updated["created_at"] == user["created_at"]


def test_set_user_recap_keeps_existing_profile(db: Database) -> None:
    db.upsert_user(9, username="nan", timezone="Asia/Bangkok", alert_lead_minutes=15)

    db.set_user_recap(9, "2026-11-29T10:00:00+00:00")

    user = db.get_user(9)
    assert user is not None
    assert user["username"] == "nan"
    assert user["timezone"] == "Asia/Bangkok"
    assert user["alert_lead_minutes"] == 15
    assert user["last_recap_at"] == "2026-11-29T10:00:00+00:00"


def test_count_recent_calls_and_record_attempt(db: Database) -> None:
    first = db.add_assignment("One", "2026-05-01T00:00:00+00:00", owner_user_id=7)
    second = db.add_assignment("Two", "2026-05-02T00:00:00+00:00", owner_user_id=7)
    db.add_assignment("Other owner", "2026-05-03T00:00:00+00:00", owner_user_id=8)

    assert db.count_recent_calls(7, "2026-11-29T00:00:00+00:00") == 0

    assert db.record_call_attempt(first, "2026-11-29T09:00:00+00:00") is True
    assert db.record_call_attempt(second, "2026-11-20T09:00:00+00:00") is True

    row = db.get_assignment(first)
    assert row is not None
    assert row["call_placed"] == 1
    assert row["last_call_at"] == "2026-11-29T09:00:00+00:00"

    assert db.count_recent_calls(7, "2026-11-29T00:00:00+00:00") == 1
    assert db.count_recent_calls(7, "2026-11-01T00:00:00+00:00") == 2
    assert db.count_recent_calls(8, "2026-11-01T00:00:00+00:00") == 0
    assert db.record_call_attempt(999_999, "2026-11-29T09:00:00+00:00") is False
