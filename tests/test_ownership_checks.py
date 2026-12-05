"""Ownership/IDOR checks for task actions (D-06).

Every scenario is offline: an in-memory database, a hand-built settings object
and Telegram objects constructed in memory. Handlers are async without
pytest-asyncio, so they are driven with :func:`asyncio.run`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Message, Update, User

from src import bot_handlers
from src.assignment_manager import AssignmentManager, can_manage_task
from src.bot_services import build_services
from src.config import Database, Settings
from src.study_assistant import StudyAssistant

ADMIN_ID = 1
OWNER_ID = 77
INTRUDER_ID = 99
GROUP_CHAT = -1001234567890
OTHER_GROUP_CHAT = -1009876543210
DUE = "2026-12-15T10:00:00+00:00"
DENIED = "You don't have access to task #"


def _make_settings() -> Settings:
    """Return deterministic settings whose only admin is ``ADMIN_ID``."""

    return Settings(
        telegram_bot_token="test-telegram-token",
        database_path=":memory:",
        default_timezone="Asia/Phnom_Penh",
        reminder_lead_minutes=30,
        admin_user_ids=(ADMIN_ID,),
        bot_username="testbot",
        cache_ttl_seconds=60,
    )


def _make_manager() -> tuple[Database, AssignmentManager]:
    """Return an in-memory database and a manager wired to it."""

    db = Database(":memory:")
    return db, AssignmentManager(db, _make_settings())


def _group_task(
    db: Database,
    *,
    owner_user_id: int | None = OWNER_ID,
    source_chat_id: int | None = GROUP_CHAT,
    status: str = "candidate",
) -> int:
    """Insert one assignment and return its id."""

    return db.add_assignment(
        "Group lab report deadline",
        DUE,
        source_chat_id=source_chat_id,
        owner_user_id=owner_user_id,
        status=status,
    )


def _make_update(
    text: str, *, user_id: int, chat_id: int, chat_type: str = "private"
) -> Update:
    """Return an update for ``text`` sent by ``user_id`` in ``chat_id``."""

    chat = Chat(id=chat_id, type=chat_type, title=None)
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=User(id=user_id, first_name="User", is_bot=False, username="user"),
        text=text,
    )
    return Update(update_id=1, message=message)


def _make_context(
    services: Any, *, args: list[str] | None = None
) -> SimpleNamespace:
    """Return a handler context backed by ``services`` and a mock bot."""

    return SimpleNamespace(
        bot=AsyncMock(),
        bot_data={"services": services},
        args=list(args or []),
        error=None,
    )


def _sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text sent through the mocked bot."""

    return "".join(
        str(call.kwargs.get("text", ""))
        for call in context.bot.send_message.await_args_list
    )


@pytest.fixture()
def services() -> Any:
    """Provide BotServices on an isolated in-memory database."""

    database = Database(":memory:")
    built = build_services(_make_settings(), db=database)
    try:
        yield built
    finally:
        database.close()


# ---------------------------------------------------------------------------
# AssignmentManager: confirm / complete / dismiss / reschedule
# ---------------------------------------------------------------------------


def test_non_owner_cannot_confirm_dismiss_or_reschedule_group_task() -> None:
    """A stranger guessing an id changes nothing on another user's group task."""

    db, manager = _make_manager()
    try:
        aid = _group_task(db)

        ok, message = manager.confirm_task(aid, INTRUDER_ID, GROUP_CHAT)
        assert ok is False
        assert message == f"{DENIED}{aid}."
        assert db.get_assignment(aid)["status"] == "candidate"

        ok, message = manager.dismiss_task(aid, INTRUDER_ID, GROUP_CHAT)
        assert ok is False
        assert message == f"{DENIED}{aid}."
        assert db.get_assignment(aid)["status"] == "candidate"

        ok, message = manager.reschedule_task(
            aid, "2026-12-30 12:00", INTRUDER_ID, GROUP_CHAT
        )
        assert ok is False
        assert message == f"{DENIED}{aid}."
        assert db.get_assignment(aid)["due_date"] == DUE

        ok, message = manager.complete_task(aid, INTRUDER_ID, GROUP_CHAT)
        assert ok is False
        assert message == f"{DENIED}{aid}."
        assert db.get_assignment(aid)["status"] == "candidate"
        assert db.list_reminders(user_id=INTRUDER_ID) == []
    finally:
        db.close()


def test_non_owner_in_another_group_cannot_touch_task() -> None:
    """Being in a different group does not grant access to the task's group."""

    db, manager = _make_manager()
    try:
        aid = _group_task(db)
        ok, _ = manager.confirm_task(aid, INTRUDER_ID, OTHER_GROUP_CHAT)
        assert ok is False
        assert db.get_assignment(aid)["status"] == "candidate"
    finally:
        db.close()


def test_owner_can_confirm_reschedule_complete_and_dismiss() -> None:
    """The recorded owner keeps full control of their own task."""

    db, manager = _make_manager()
    try:
        aid = _group_task(db)

        ok, message = manager.confirm_task(aid, OWNER_ID, GROUP_CHAT)
        assert ok is True
        assert "Confirmed assignment" in message
        assert db.get_assignment(aid)["status"] == "confirmed"

        ok, _ = manager.reschedule_task(aid, "2026-12-20 12:00", OWNER_ID, GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(aid)["due_date"] == "2026-12-20T05:00:00+00:00"

        ok, _ = manager.complete_task(aid, OWNER_ID, GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(aid)["status"] == "done"

        second = _group_task(db)
        ok, _ = manager.dismiss_task(second, OWNER_ID, GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(second)["status"] == "dismissed"
    finally:
        db.close()


def test_admin_can_manage_any_task() -> None:
    """A configured admin may act on a task owned by somebody else."""

    db, manager = _make_manager()
    try:
        aid = _group_task(db)
        ok, _ = manager.confirm_task(aid, ADMIN_ID, OTHER_GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(aid)["status"] == "confirmed"

        ok, _ = manager.complete_task(aid, ADMIN_ID, OTHER_GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(aid)["status"] == "done"
    finally:
        db.close()


def test_none_actor_keeps_legacy_behaviour() -> None:
    """Omitting ``actor_id`` preserves the pre-D-06 permissive path."""

    db, manager = _make_manager()
    try:
        aid = _group_task(db)
        assert manager.confirm_task(aid)[0] is True
        assert manager.reschedule_task(aid, "2026-12-20 12:00")[0] is True
        assert manager.complete_task(aid)[0] is True

        second = _group_task(db)
        assert manager.dismiss_task(second)[0] is True

        unscheduled = _group_task(db)
        reminder_id, _ = manager.scheduler.schedule_reminder(unscheduled, INTRUDER_ID)
        assert reminder_id is not None
    finally:
        db.close()


def test_unscoped_private_task_is_manageable_by_anyone() -> None:
    """Tasks with no ``source_chat_id`` stay shared, matching the spec."""

    db, manager = _make_manager()
    try:
        aid = _group_task(db, owner_user_id=None, source_chat_id=None)
        ok, _ = manager.complete_task(aid, INTRUDER_ID, GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(aid)["status"] == "done"
    finally:
        db.close()


def test_can_manage_task_helper_matrix() -> None:
    """The module helper and the manager method agree on the access matrix."""

    row = {
        "id": 5,
        "owner_user_id": OWNER_ID,
        "source_chat_id": GROUP_CHAT,
    }
    admins = (ADMIN_ID,)

    assert can_manage_task(row, None, GROUP_CHAT) is True
    assert can_manage_task(row, OWNER_ID, OTHER_GROUP_CHAT) is True
    assert can_manage_task(row, INTRUDER_ID, GROUP_CHAT) is False
    assert can_manage_task(row, ADMIN_ID, GROUP_CHAT, admin_user_ids=admins) is True
    assert can_manage_task({**row, "source_chat_id": None}, INTRUDER_ID, GROUP_CHAT) is True
    assert can_manage_task(None, INTRUDER_ID, GROUP_CHAT) is False

    db, manager = _make_manager()
    try:
        assert manager.can_manage_task(row, ADMIN_ID, GROUP_CHAT) is True
        assert manager.can_manage_task(row, INTRUDER_ID, GROUP_CHAT) is False
        assert manager.can_manage_task(row, None, GROUP_CHAT) is True
    finally:
        db.close()


# ---------------------------------------------------------------------------
# StudyAssistant.assign_owner
# ---------------------------------------------------------------------------


def test_assign_owner_blocks_non_owner_and_allows_owner_and_admin() -> None:
    """Reassignment requires ownership, admin rights, or the same chat."""

    db = Database(":memory:")
    try:
        assistant = StudyAssistant(db, _make_settings())
        aid = _group_task(db)

        ok, message = assistant.assign_owner(aid, INTRUDER_ID, INTRUDER_ID, INTRUDER_ID)
        assert ok is False
        assert message == f"{DENIED}{aid}."
        assert db.get_assignment(aid)["owner_user_id"] == OWNER_ID

        ok, message = assistant.assign_owner(aid, OWNER_ID, OWNER_ID, GROUP_CHAT)
        assert ok is True
        assert "Assigned" in message
        assert db.get_assignment(aid)["owner_user_id"] == OWNER_ID

        ok, _ = assistant.assign_owner(aid, INTRUDER_ID, ADMIN_ID, GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(aid)["owner_user_id"] == INTRUDER_ID

        # A member of the task's own group may reassign it.
        ok, _ = assistant.assign_owner(aid, OWNER_ID, INTRUDER_ID, GROUP_CHAT)
        assert ok is True
        assert db.get_assignment(aid)["owner_user_id"] == OWNER_ID

        # Omitting the actor keeps the historical permissive behaviour.
        ok, _ = assistant.assign_owner(aid, INTRUDER_ID)
        assert ok is True
        assert db.get_assignment(aid)["owner_user_id"] == INTRUDER_ID
    finally:
        db.close()


def test_cmd_assign_denies_private_chat_stranger(services: Any) -> None:
    """``/assign`` from a private chat cannot reassign another group's task."""

    aid = _group_task(services.db)
    context = _make_context(services, args=[str(aid), str(INTRUDER_ID)])
    update = _make_update(
        f"/assign {aid} {INTRUDER_ID}", user_id=INTRUDER_ID, chat_id=INTRUDER_ID
    )

    asyncio.run(bot_handlers.cmd_assign(update, context))

    text = _sent_text(context)
    assert f"{DENIED}{aid}." in text
    assert services.db.get_assignment(aid)["owner_user_id"] == OWNER_ID


def test_cmd_remind_denies_stranger_from_private_chat(services: Any) -> None:
    """``/remind`` cannot schedule a reminder on another group's task."""

    aid = _group_task(services.db)
    context = _make_context(services, args=[str(aid)])
    update = _make_update(f"/remind {aid}", user_id=INTRUDER_ID, chat_id=INTRUDER_ID)

    asyncio.run(bot_handlers.cmd_remind(update, context))

    text = _sent_text(context)
    assert f"{DENIED}{aid}." in text
    assert services.db.list_reminders(user_id=INTRUDER_ID) == []


def test_cmd_confirm_denies_stranger_from_private_chat(services: Any) -> None:
    """``/confirm`` from a private chat no longer confirms a guessed id."""

    aid = _group_task(services.db)
    context = _make_context(services, args=[str(aid)])
    update = _make_update(f"/confirm {aid}", user_id=INTRUDER_ID, chat_id=INTRUDER_ID)

    asyncio.run(bot_handlers.cmd_confirm(update, context))

    assert f"{DENIED}{aid}." in _sent_text(context)
    assert services.db.get_assignment(aid)["status"] == "candidate"


# ---------------------------------------------------------------------------
# Private /assignments scoping
# ---------------------------------------------------------------------------


def test_private_assignments_only_lists_own_and_unscoped_tasks(services: Any) -> None:
    """A private ``/assignments`` must not leak other groups' tasks."""

    owned = _group_task(services.db, owner_user_id=OWNER_ID, source_chat_id=GROUP_CHAT)
    services.db.update_assignment(owned, title="Owned group task")

    foreign = _group_task(
        services.db, owner_user_id=INTRUDER_ID, source_chat_id=OTHER_GROUP_CHAT
    )
    services.db.update_assignment(foreign, title="Foreign group task")

    unscoped = _group_task(services.db, owner_user_id=None, source_chat_id=None)
    services.db.update_assignment(unscoped, title="Unscoped personal task")

    context = _make_context(services)
    update = _make_update("/assignments", user_id=OWNER_ID, chat_id=OWNER_ID)

    asyncio.run(bot_handlers.cmd_assignments(update, context))

    text = _sent_text(context)
    assert f"#{owned}" in text
    assert f"#{unscoped}" in text
    assert f"#{foreign}" not in text
    assert "Foreign group task" not in text


def test_private_assignments_says_none_when_only_foreign_tasks(services: Any) -> None:
    """With nothing visible to the caller the handler reports no assignments."""

    _group_task(
        services.db, owner_user_id=INTRUDER_ID, source_chat_id=OTHER_GROUP_CHAT
    )
    context = _make_context(services)
    update = _make_update("/assignments", user_id=OWNER_ID, chat_id=OWNER_ID)

    asyncio.run(bot_handlers.cmd_assignments(update, context))

    assert "No tracked assignments found." in _sent_text(context)


def test_group_assignments_still_scoped_to_that_chat(services: Any) -> None:
    """In a group, ``/assignments`` keeps listing that chat's tasks only."""

    here = _group_task(services.db, owner_user_id=OWNER_ID, source_chat_id=GROUP_CHAT)
    services.db.update_assignment(here, title="This group task")
    elsewhere = _group_task(
        services.db, owner_user_id=INTRUDER_ID, source_chat_id=OTHER_GROUP_CHAT
    )
    services.db.update_assignment(elsewhere, title="Other group task")

    added = services.groups.on_bot_added(GROUP_CHAT, "CS101", ADMIN_ID)
    assert added["status"] == "consent_required"
    assert services.groups.on_authorize(GROUP_CHAT, ADMIN_ID)["ok"] is True

    context = _make_context(services)
    update = _make_update(
        "/assignments", user_id=OWNER_ID, chat_id=GROUP_CHAT, chat_type="supergroup"
    )

    asyncio.run(bot_handlers.cmd_assignments(update, context))

    text = _sent_text(context)
    assert f"#{here}" in text
    assert f"#{elsewhere}" not in text
