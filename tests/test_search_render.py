"""Rendering tests for search results (SCRUM-47 follow-up).

Search hits used to print the raw ISO timestamp (``2026-12-07T00:25:58+00:00``)
and append the deep link as bare text. ``t.me/c/<id>/<msg>`` only resolves for
people who are already in the group, so the rendered line now reads in the
reader's own clock and hides the URL behind an anchor whose label names the
group (or says the link is members-only).

Calendar note: ``2026-12-07T00:25:58Z`` is a Monday. The expected weekday
names below are the real ones -- ``Mon`` in Phnom Penh and ``Sun`` in New York
-- not the off-by-one ``Sun``/``Sat`` labels in the original ticket.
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
from src.bot_services import build_services
from src.config import Database, Settings

BOT_ID = 999
BOT_USERNAME = "testbot"
ADMIN_ID = 1
STUDENT_ID = 500
GROUP_CHAT_ID = -1001234567890
SOURCE = "2026-12-07T00:25:58+00:00"


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings() -> Settings:
    """Return deterministic settings with one admin and no Rayu key."""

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


def make_user(user_id: int = STUDENT_ID, *, username: str = "student") -> User:
    """Return a Telegram user."""

    return User(id=user_id, first_name="Student", is_bot=False, username=username)


def make_message(
    text: str,
    *,
    chat_id: int = GROUP_CHAT_ID,
    message_id: int = 1,
    chat_type: str = "supergroup",
    user: User | None = None,
) -> Message:
    """Return a Telegram message shaped like a real update."""

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type, title="CS101"),
        from_user=user or make_user(),
        text=text,
    )


def make_update(message: Message) -> Update:
    """Return an update carrying ``message``."""

    return Update(update_id=1, message=message)


def make_context(services: Any, *, args: list[str] | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services``."""

    return SimpleNamespace(
        bot=make_bot(),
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


def authorize(services: Any) -> None:
    """Register and authorize the test group through the real connector."""

    services.groups.on_bot_added(GROUP_CHAT_ID, "CS101", ADMIN_ID)
    assert services.groups.on_authorize(GROUP_CHAT_ID, ADMIN_ID)["ok"] is True


def hit(
    text: str = "Lab report due",
    *,
    chat_id: int = GROUP_CHAT_ID,
    message_id: int = 1586,
    date: str = SOURCE,
) -> SimpleNamespace:
    """Return a search hit carrying one stored message."""

    return SimpleNamespace(
        message=SimpleNamespace(
            chat_id=chat_id, message_id=message_id, text=text, date=date
        )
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


# ---------------------------------------------------------------------------
# Date rendering
# ---------------------------------------------------------------------------


def test_format_message_date_renders_the_readers_clock() -> None:
    """The same instant reads in Phnom Penh and New York local time."""

    assert (
        bot_handlers.format_message_date(SOURCE, "Asia/Phnom_Penh")
        == "Mon 07 Dec 2026, 07:25 (ICT)"
    )
    assert (
        bot_handlers.format_message_date(SOURCE, "America/New_York")
        == "Sun 06 Dec 2026, 19:25 (EST)"
    )


def test_format_message_date_omits_the_label_for_utc() -> None:
    """UTC is the reference clock, so it carries no abbreviation."""

    assert (
        bot_handlers.format_message_date(SOURCE, "UTC")
        == "Mon 07 Dec 2026, 00:25"
    )


def test_format_message_date_accepts_a_datetime() -> None:
    """An aware ``datetime`` is converted exactly like an ISO string."""

    moment = datetime.fromisoformat(SOURCE)

    assert (
        bot_handlers.format_message_date(moment, "Asia/Phnom_Penh")
        == "Mon 07 Dec 2026, 07:25 (ICT)"
    )


def test_format_message_date_uses_khmer_names_with_ascii_digits() -> None:
    """Khmer readers get Khmer weekday/month names and the same ASCII digits."""

    rendered = bot_handlers.format_message_date(SOURCE, "Asia/Phnom_Penh", lang="km")

    assert rendered == "ថ្ងៃចន្ទ 07 ធ្នូ 2026, 07:25 (ICT)"


# ---------------------------------------------------------------------------
# Hit rendering
# ---------------------------------------------------------------------------


def test_public_group_links_its_title_instead_of_a_bare_url() -> None:
    """A public group renders a titled anchor and no standalone URL."""

    text = bot_handlers._format_hits(
        [hit()],
        lambda chat_id: "name",
        tz_name="Asia/Phnom_Penh",
        chat_titles=lambda chat_id: "Group Title",
    )

    assert text == (
        "1. Lab report due — Mon 07 Dec 2026, 07:25 (ICT)\n"
        '   🔗 <a href="https://t.me/name/1586">Group Title</a>'
    )
    # The URL exists exactly once, inside the href attribute.
    assert text.count("https://t.me/name/1586") == 1
    assert (
        "https://t.me/name/1586"
        not in text.replace('href="https://t.me/name/1586"', "")
    )


def test_public_group_without_a_title_offers_open_in_group() -> None:
    """A public username still gets a friendly label without a stored title."""

    text = bot_handlers._format_hits([hit()], lambda chat_id: "name")

    assert '<a href="https://t.me/name/1586">Open in group</a>' in text


def test_private_group_is_labelled_members_only() -> None:
    """A ``/c/`` link only works for members, and the label says so."""

    text = bot_handlers._format_hits(
        [hit()], lambda chat_id: "", tz_name="UTC"
    )

    assert text == (
        "1. Lab report due — Mon 07 Dec 2026, 00:25\n"
        '   🔗 <a href="https://t.me/c/1234567890/1586">Open (members only)</a>'
    )


def test_excerpt_markup_is_escaped() -> None:
    """Message text is HTML-escaped, so a ``<b>`` tag stays literal text."""

    text = bot_handlers._format_hits(
        [hit("<b>bold</b> & plan")],
        lambda chat_id: "name",
        chat_titles=lambda chat_id: "CS101",
    )

    assert "&lt;b&gt;bold&lt;/b&gt; &amp; plan" in text
    assert "<b>" not in text


def test_lookup_failures_never_hide_a_hit() -> None:
    """A broken title or username lookup degrades to the members-only label."""

    def broken(chat_id: int) -> str:
        raise RuntimeError("database is gone")

    text = bot_handlers._format_hits([hit()], broken, chat_titles=broken)

    assert "1. Lab report due" in text
    assert 'href="https://t.me/c/1234567890/1586"' in text


# ---------------------------------------------------------------------------
# Handler call sites
# ---------------------------------------------------------------------------


def test_cmd_search_sends_html_with_the_readers_timezone(services: Any) -> None:
    """``/search`` renders HTML and uses the asker's stored timezone."""

    services.db.upsert_user(STUDENT_ID, timezone="Asia/Phnom_Penh")
    services.ingestor.ingest(
        STUDENT_ID,
        1,
        "lab report deadline",
        SOURCE,
        user_id=STUDENT_ID,
        require_authorization=False,
    )
    context = make_context(services, args=["lab", "report"])
    update = make_update(
        make_message(
            "/search lab report",
            chat_id=STUDENT_ID,
            chat_type="private",
        )
    )

    asyncio.run(bot_handlers.cmd_search(update, context))

    text = sent_text(context)
    assert "Matches for “lab report”:" in text
    assert "Mon 07 Dec 2026, 07:25 (ICT)" in text
    assert '<a href="https://t.me/c/500/1">Open (members only)</a>' in text
    assert context.bot.send_message.await_args.kwargs["parse_mode"] == "HTML"


def test_cmd_ask_uses_the_senders_timezone_in_a_group(services: Any) -> None:
    """A group search reads in the sender's clock, not the group default."""

    authorize(services)
    services.db.upsert_user(STUDENT_ID, timezone="Asia/Phnom_Penh")
    services.ingestor.ingest(
        GROUP_CHAT_ID,
        1,
        "lab report deadline",
        SOURCE,
        user_id=STUDENT_ID,
    )
    context = make_context(services, args=["deadline"])
    update = make_update(
        make_message("/ask deadline", message_id=2, user=make_user(STUDENT_ID))
    )

    asyncio.run(bot_handlers.cmd_ask(update, context))

    text = sent_text(context)
    assert "Mon 07 Dec 2026, 07:25 (ICT)" in text
    assert '<a href="https://t.me/c/1234567890/1">CS101</a>' in text
    assert context.bot.send_message.await_args.kwargs["parse_mode"] == "HTML"


def test_group_mention_search_sends_html(services: Any) -> None:
    """The mention search branch sends the same HTML body."""

    authorize(services)
    services.db.upsert_user(STUDENT_ID, timezone="Asia/Phnom_Penh")
    services.ingestor.ingest(
        GROUP_CHAT_ID,
        1,
        "lab report deadline",
        SOURCE,
        user_id=STUDENT_ID,
    )
    context = make_context(services)
    update = make_update(
        make_message(
            f"@{BOT_USERNAME} deadline",
            message_id=2,
            user=make_user(STUDENT_ID),
        )
    )

    asyncio.run(bot_handlers.on_group_text(update, context))

    text = sent_text(context)
    assert "Top matches for “deadline”:" in text
    assert "Mon 07 Dec 2026, 07:25 (ICT)" in text
    assert context.bot.send_message.await_args.kwargs["parse_mode"] == "HTML"
