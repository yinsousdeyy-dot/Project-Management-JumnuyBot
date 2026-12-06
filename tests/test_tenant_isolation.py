"""Regression tests for the P0 tenant-isolation defects (D-01, D-02).

Both defects let a reader in a private chat see content belonging to chats
they have no relationship with:

* ``PersonalAssistant.handle_search`` searched every stored chat (text and
  media) because it passed ``chat_id=None``.
* ``/explain``, ``/quiz`` and ``/flashcards`` ran unscoped in private chats,
  so ``study_documents`` and ``messages`` were read from every chat.

The rule enforced here is: a reader may see their own private archive
(``chat_id == user_id``) plus the groups in which they have themselves posted a
stored message. Every test is offline and deterministic.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Update, User
from telegram import Message as TelegramMessage

from src import bot_handlers
from src.bot_services import build_services
from src.config import Database, Settings
from src.message_search import MessageSearch, visible_chat_ids
from src.models import Message
from src.study_assistant import StudyAssistant

ADMIN_ID = 1
READER_ID = 500
OTHER_ID = 777
GROUP_A = -1001
GROUP_B = -1002
DATE = "2026-11-20T09:00:00+00:00"


# ---------------------------------------------------------------------------
# Fixtures and factories
# ---------------------------------------------------------------------------


def make_settings() -> Settings:
    """Return deterministic settings with no Rayu key (fully offline)."""

    return Settings(
        database_path=":memory:",
        default_timezone="UTC",
        admin_user_ids=(ADMIN_ID,),
        bot_username="testbot",
        cache_ttl_seconds=60,
    )


@pytest.fixture()
def db() -> Database:
    """Provide an initialized in-memory database."""

    database = Database(":memory:")
    database.initialize()
    try:
        yield database
    finally:
        database.close()


def _message(chat_id: int, message_id: int, text: str, user_id: int = 0) -> Message:
    """Build a stored message row."""

    return Message(
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        date=DATE,
        user_id=user_id,
        sender_name="Reader",
    )


def _seed_two_tenants(db: Database) -> None:
    """Store one private and two group messages from two different users."""

    db.upsert_group(GROUP_A, "Group A", authorized=True)
    db.upsert_group(GROUP_B, "Group B", authorized=True)
    # The reader's own private archive.
    db.add_message(_message(READER_ID, 1, "my own lab report draft", READER_ID))
    # A group the reader has posted in, and one they have not.
    db.add_message(_message(GROUP_A, 10, "group a lab report deadline", READER_ID))
    db.add_message(_message(GROUP_B, 20, "group b lab report secret", OTHER_ID))
    db.add_message(_message(GROUP_B, 21, "another group b lab report note", 0))


def _assistant(db: Database, settings: Settings) -> Any:
    """Build a PersonalAssistant with real search and no AI clients."""

    services = build_services(settings, db=db)
    return services.assistant


# ---------------------------------------------------------------------------
# D-01 -- visible chat scoping primitives
# ---------------------------------------------------------------------------


def test_visible_chat_ids_is_private_archive_plus_own_groups(db: Database) -> None:
    """Scope is the private archive plus groups where the user posted."""

    _seed_two_tenants(db)

    assert visible_chat_ids(db, READER_ID) == [READER_ID, GROUP_A]
    # A user with no stored message can still read their private archive only.
    assert visible_chat_ids(db, 4242) == [4242]
    # Unknown authors (user_id == 0) never widen anybody's scope.
    assert GROUP_B not in visible_chat_ids(db, READER_ID)


def test_search_chat_ids_filter_excludes_other_chats(db: Database) -> None:
    """``chat_ids`` restricts ranking to the given chats."""

    _seed_two_tenants(db)
    search = MessageSearch(db)

    hits = search.search("lab report", chat_ids=[READER_ID, GROUP_A])
    chat_ids = {hit.message.chat_id for hit in hits}

    assert chat_ids == {READER_ID, GROUP_A}
    assert all(hit.message.chat_id != GROUP_B for hit in hits)

    unlimited = search.search("lab report")
    assert GROUP_B in {hit.message.chat_id for hit in unlimited}


def test_search_chat_ids_cache_key_is_scope_aware(db: Database) -> None:
    """Different chat scopes must not share a cache entry."""

    _seed_two_tenants(db)
    search = MessageSearch(db)

    narrow = search.search("lab report", chat_ids=[READER_ID])
    wide = search.search("lab report", chat_ids=[READER_ID, GROUP_A])

    assert {hit.message.chat_id for hit in narrow} == {READER_ID}
    assert {hit.message.chat_id for hit in wide} == {READER_ID, GROUP_A}

    # Ordering must not matter for the cache key either.
    reordered = search.search("lab report", chat_ids=[GROUP_A, READER_ID])
    assert [hit.message.message_id for hit in reordered] == [
        hit.message.message_id for hit in wide
    ]


def test_search_chat_ids_empty_scope_returns_nothing(db: Database) -> None:
    """An empty scope never falls back to every chat."""

    _seed_two_tenants(db)
    assert MessageSearch(db).search("lab report", chat_ids=[]) == []


def test_multi_scope_cache_is_invalidated_when_a_chat_changes(db: Database) -> None:
    """A new message in a visible chat is never hidden by the cached scope."""

    from src.message_ingestion import MessageIngestor

    _seed_two_tenants(db)
    search = MessageSearch(db)
    scope = [READER_ID, GROUP_A]

    first = search.search("lab report", chat_ids=scope)
    assert 11 not in {hit.message.message_id for hit in first}

    ingestor = MessageIngestor(db, cache=search.cache)
    assert (
        ingestor.ingest(GROUP_A, 11, "lab report new deadline", DATE, user_id=READER_ID)
        is not None
    )

    refreshed = search.search("lab report", chat_ids=scope)
    assert 11 in {hit.message.message_id for hit in refreshed}

    # And the explicit per-chat invalidation drops the multi-scope entry too.
    search.search("lab report", chat_ids=scope)
    assert search.invalidate_cache(GROUP_A) >= 1
    assert 11 in {hit.message.message_id for hit in search.search("lab report", chat_ids=scope)}


# ---------------------------------------------------------------------------
# D-01 -- handle_search end-to-end
# ---------------------------------------------------------------------------


def test_handle_search_private_chat_does_not_leak_other_groups(db: Database) -> None:
    """Private-chat search only sees the reader's archive and own groups."""

    _seed_two_tenants(db)
    assistant = _assistant(db, make_settings())

    result = assistant.handle_search(READER_ID, "lab report")

    reply = result["reply"]
    assert "my own lab report draft" in reply
    assert "group a lab report deadline" in reply
    assert "group b lab report" not in reply
    assert all(str(GROUP_B) not in line for line in result["lines"])


def test_handle_search_private_chat_scopes_media_matches(db: Database) -> None:
    """Media search is scoped to the reader's visible chats as well."""

    _seed_two_tenants(db)
    db.add_message(
        Message(
            chat_id=GROUP_A,
            message_id=30,
            text="",
            date=DATE,
            user_id=READER_ID,
            media_type="document",
            file_name="visible-report.pdf",
            file_id="F-VISIBLE",
        )
    )
    db.add_message(
        Message(
            chat_id=GROUP_B,
            message_id=31,
            text="",
            date=DATE,
            user_id=OTHER_ID,
            media_type="document",
            file_name="hidden-report.pdf",
            file_id="F-HIDDEN",
        )
    )
    assistant = _assistant(db, make_settings())

    result = assistant.handle_search(READER_ID, "report.pdf")

    assert any("visible-report.pdf" in line for line in result["lines"])
    assert not any("hidden-report.pdf" in line for line in result["lines"])
    assert "hidden-report.pdf" not in result["reply"]


def test_handle_search_still_returns_own_private_media(db: Database) -> None:
    """The reader's own private files remain searchable."""

    db.upsert_group(GROUP_B, "Group B", authorized=True)
    db.add_message(
        Message(
            chat_id=READER_ID,
            message_id=40,
            text="",
            date=DATE,
            user_id=READER_ID,
            media_type="document",
            file_name="mine.pdf",
            file_id="F-MINE",
        )
    )
    db.add_message(
        Message(
            chat_id=GROUP_B,
            message_id=41,
            text="",
            date=DATE,
            user_id=OTHER_ID,
            media_type="document",
            file_name="theirs.pdf",
            file_id="F-THEIRS",
        )
    )
    assistant = _assistant(db, make_settings())

    result = assistant.handle_search(READER_ID, "mine.pdf")

    assert any("mine.pdf" in line for line in result["lines"])
    assert "theirs.pdf" not in result["reply"]


# ---------------------------------------------------------------------------
# D-02 -- StudyAssistant scoping
# ---------------------------------------------------------------------------


def _study(db: Database) -> StudyAssistant:
    return StudyAssistant(db, make_settings())


def test_study_list_documents_scopes_to_owner(db: Database) -> None:
    """``owner_user_id`` limits documents to the reader's visible chats."""

    # The reader has posted in GROUP_A, so that group is inside their scope.
    db.add_message(_message(GROUP_A, 5, "hello from the reader", READER_ID))
    study = _study(db)
    study.upload_document(READER_ID, "mine.txt", b"AVL trees need rotations.", READER_ID)
    study.upload_document(GROUP_A, "group_a.txt", b"AVL trees in group A.", READER_ID)
    study.upload_document(GROUP_B, "group_b.txt", b"AVL trees in group B.", OTHER_ID)

    scoped = {row["filename"] for row in study.list_documents(owner_user_id=READER_ID)}
    assert scoped == {"mine.txt", "group_a.txt"}

    # Historical behaviour is preserved when both filters are omitted.
    everything = {row["filename"] for row in study.list_documents()}
    assert everything == {"mine.txt", "group_a.txt", "group_b.txt"}

    # An explicit chat still wins over the owner scope.
    explicit = study.list_documents(GROUP_B, owner_user_id=READER_ID)
    assert [row["filename"] for row in explicit] == ["group_b.txt"]


def test_study_explain_quiz_flashcards_scope_documents_and_messages(
    db: Database,
) -> None:
    """Private-chat study commands must not read another tenant's content."""

    db.upsert_group(GROUP_B, "Group B", authorized=True)
    db.add_message(
        _message(GROUP_B, 90, "GROUPBONLY binary heaps are stored in arrays", OTHER_ID)
    )
    study = _study(db)
    study.upload_document(READER_ID, "mine.txt", b"MYONLYOWNDOC red black trees.", READER_ID)
    study.upload_document(
        GROUP_B, "theirs.txt", b"THEIRONLYDOC b-trees split nodes.", OTHER_ID
    )

    explanation = study.explain_concept("trees", owner_user_id=READER_ID)
    assert "MYONLYOWNDOC" in explanation
    assert "THEIRONLYDOC" not in explanation
    assert "GROUPBONLY" not in explanation

    quiz = study.generate_quiz("trees", owner_user_id=READER_ID, count=2)
    assert "MYONLYOWNDOC" in quiz or "red black" in quiz
    assert "THEIRONLYDOC" not in quiz
    assert "GROUPBONLY" not in quiz

    cards = study.generate_flashcards("trees", owner_user_id=READER_ID, count=2)
    assert "MYONLYOWNDOC" in cards or "red black" in cards
    assert "THEIRONLYDOC" not in cards
    assert "GROUPBONLY" not in cards

    # No filters keeps the previous (unscoped) behaviour.
    unscoped = study.explain_concept("trees")
    assert "MYONLYOWNDOC" in unscoped


# ---------------------------------------------------------------------------
# D-02 -- handler wiring
# ---------------------------------------------------------------------------


class _RecordingStudy:
    """Stand-in StudyAssistant that records how it was called."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
        self.calls.append((name, args, kwargs))
        return f"{name} ok"

    def explain_concept(self, *args: Any, **kwargs: Any) -> str:
        return self._record("explain_concept", args, kwargs)

    def generate_quiz(self, *args: Any, **kwargs: Any) -> str:
        return self._record("generate_quiz", args, kwargs)

    def generate_flashcards(self, *args: Any, **kwargs: Any) -> str:
        return self._record("generate_flashcards", args, kwargs)


def _update(text: str, chat_id: int, chat_type: str) -> Update:
    msg = TelegramMessage(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(
            id=chat_id,
            type=chat_type,
            title=None if chat_type == "private" else "Group",
        ),
        from_user=User(id=READER_ID, first_name="Reader", is_bot=False),
        text=text,
    )
    return Update(update_id=1, message=msg)


def _context(services: Any, args: list[str]) -> SimpleNamespace:
    bot = AsyncMock()
    bot.id = 999
    return SimpleNamespace(bot=bot, bot_data={"services": services}, args=args, error=None)


def _authorize_group(services: Any, chat_id: int) -> None:
    added = services.groups.on_bot_added(chat_id, "Group", ADMIN_ID)
    assert added["status"] == "consent_required"
    assert services.groups.on_authorize(chat_id, ADMIN_ID)["ok"] is True


def test_private_study_handlers_forward_owner_scope() -> None:
    """In private chats the three handlers pass ``owner_user_id``."""

    services = build_services(make_settings(), db=Database(":memory:"))
    recorder = _RecordingStudy()
    services.study = recorder
    context = _context(services, ["trees"])
    update = _update("/explain trees", READER_ID, "private")

    asyncio.run(bot_handlers.cmd_explain(update, context))
    asyncio.run(bot_handlers.cmd_quiz(update, context))
    asyncio.run(bot_handlers.cmd_flashcards(update, context))

    assert [name for name, _, _ in recorder.calls] == [
        "explain_concept",
        "generate_quiz",
        "generate_flashcards",
    ]
    for _, args, kwargs in recorder.calls:
        assert args[1] is None
        assert kwargs.get("owner_user_id") == READER_ID


def test_group_study_handlers_keep_chat_scope_without_owner() -> None:
    """In an authorized group the handlers scope by chat id, not by owner."""

    services = build_services(make_settings(), db=Database(":memory:"))
    _authorize_group(services, GROUP_A)
    recorder = _RecordingStudy()
    services.study = recorder
    context = _context(services, ["trees"])
    update = _update("/explain trees", GROUP_A, "supergroup")

    asyncio.run(bot_handlers.cmd_explain(update, context))
    asyncio.run(bot_handlers.cmd_quiz(update, context))
    asyncio.run(bot_handlers.cmd_flashcards(update, context))

    assert len(recorder.calls) == 3
    for _, args, kwargs in recorder.calls:
        assert args[1] == GROUP_A
        assert kwargs.get("owner_user_id") is None
