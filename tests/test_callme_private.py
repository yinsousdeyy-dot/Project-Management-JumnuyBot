"""``/callme``, ``/verify`` and ``/stopcalls`` are private-chat only.

In a group these commands would otherwise post the one-time verification code
(and the phone number the user typed) into the whole chat's history. These
tests pin the in-handler guard as well as the unchanged private-chat flow.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from telegram import Chat, Message, Update, User

from src import bot_handlers
from src.bot_services import build_services
from src.call_me import handle_callme, handle_stopcalls, handle_verify
from src.config import Settings

USER_ID = 700
GROUP_ID = -1001234567890
USER_PHONE = "+85512345678"
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
SENTINEL = "only works in a private chat"


def make_update(text: str, *, chat_type: str, chat_id: int) -> Update:
    """Return a command update from ``USER_ID`` in a chat of ``chat_type``."""

    return Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=NOW,
            chat=Chat(id=chat_id, type=chat_type),
            from_user=User(id=USER_ID, first_name="Student", is_bot=False),
            text=text,
        ),
    )


def make_services() -> Any:
    """Return offline services over a fresh in-memory database."""

    settings = Settings(
        telegram_bot_token="123456:TEST-token",
        admin_user_ids=(1,),
        bot_username="testbot",
        default_timezone="UTC",
        database_path=":memory:",
    )
    return build_services(settings)


def run_handler(
    handler: Any, update: Update, args: list[str]
) -> tuple[list[str], list[Any]]:
    """Run ``handler``; return (sent texts, functions passed to services.call)."""

    services = make_services()
    sent: list[str] = []

    async def _run() -> list[Any]:
        called: list[Any] = []
        original = services.call

        async def _spy(fn: Any, *inner: Any, **kwargs: Any) -> Any:
            called.append(fn)
            return await original(fn, *inner, **kwargs)

        services.call = _spy
        bot = AsyncMock()
        bot.id = 999
        context = SimpleNamespace(
            bot=bot, bot_data={"services": services}, args=list(args)
        )
        await handler(update, context)
        sent.extend(
            str(call.kwargs.get("text", ""))
            for call in bot.send_message.await_args_list
        )
        return called

    try:
        return sent, asyncio.run(_run())
    finally:
        services.db.close()


def test_callme_in_a_group_refuses_without_storing_or_issuing_a_code() -> None:
    """A group ``/callme`` never calls ``handle_callme`` and leaks no number."""

    sent, called = run_handler(
        bot_handlers.cmd_callme,
        make_update(f"/callme {USER_PHONE}", chat_type="group", chat_id=GROUP_ID),
        [USER_PHONE],
    )

    assert handle_callme not in called
    assert called == []
    assert sent, "the group must be told the command is private-only"
    assert SENTINEL in sent[0].lower()
    assert USER_PHONE not in sent[0]
    assert "85512345678" not in sent[0]


def test_verify_in_a_group_never_calls_handle_verify() -> None:
    """A group ``/verify`` cannot confirm a number from chat history."""

    sent, called = run_handler(
        bot_handlers.cmd_verify,
        make_update("/verify 123456", chat_type="supergroup", chat_id=GROUP_ID),
        ["123456"],
    )

    assert handle_verify not in called
    assert called == []
    assert sent and SENTINEL in sent[0].lower()
    assert "123456" not in sent[0]


def test_stopcalls_in_a_group_never_calls_handle_stopcalls() -> None:
    """``/stopcalls`` mutates per-user state only from a private chat."""

    sent, called = run_handler(
        bot_handlers.cmd_stopcalls,
        make_update("/stopcalls", chat_type="group", chat_id=GROUP_ID),
        [],
    )

    assert handle_stopcalls not in called
    assert called == []
    assert sent and SENTINEL in sent[0].lower()


def test_callme_in_private_chat_still_issues_a_code_without_echoing_the_number() -> None:
    """The private flow is unchanged and its reply does not repeat the number."""

    sent, called = run_handler(
        bot_handlers.cmd_callme,
        make_update(f"/callme {USER_PHONE}", chat_type="private", chat_id=USER_ID),
        [USER_PHONE],
    )

    assert handle_callme in called
    assert sent and "Reply /verify" in sent[0]
    assert USER_PHONE not in sent[0]


def test_verify_in_private_chat_still_works() -> None:
    """A code issued in private chat verifies through the handler."""

    services = make_services()
    sent: list[str] = []

    async def _run() -> list[Any]:
        issued = await asyncio.to_thread(
            handle_callme, USER_ID, USER_PHONE, services.db, services.settings
        )
        called: list[Any] = []
        original = services.call

        async def _spy(fn: Any, *inner: Any, **kwargs: Any) -> Any:
            called.append(fn)
            return await original(fn, *inner, **kwargs)

        services.call = _spy
        bot = AsyncMock()
        bot.id = 999
        context = SimpleNamespace(
            bot=bot, bot_data={"services": services}, args=[issued["code"]]
        )
        await bot_handlers.cmd_verify(
            make_update(
                f"/verify {issued['code']}", chat_type="private", chat_id=USER_ID
            ),
            context,
        )
        sent.extend(
            str(call.kwargs.get("text", ""))
            for call in bot.send_message.await_args_list
        )
        return called

    try:
        called = asyncio.run(_run())

        assert handle_verify in called
        assert sent and "verified" in sent[0].lower()
        assert services.db.get_user_phone(USER_ID)["verified_at"]
    finally:
        services.db.close()
