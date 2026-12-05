"""Offline tests for StudyAssistant (SCRUM-46..48, 53..58) and Unicode search."""

from __future__ import annotations

from src.config import Database, Settings
from src.message_search import MessageSearch, tokenize
from src.models import Message
from src.study_assistant import StudyAssistant


def _make_settings() -> Settings:
    return Settings(
        database_path=":memory:",
        default_timezone="Asia/Phnom_Penh",
        admin_user_ids=(1,),
        bot_username="jumnuybot",
    )


def test_unicode_and_khmer_search() -> None:
    tokens = tokenize("សួស្តី Assignment 2!")
    assert "assignment" in tokens
    assert "2" in tokens
    assert len(tokens) >= 3

    db = Database(":memory:")
    db.upsert_group(-1001, "CS101", authorized=True)
    db.add_message(
        Message(
            chat_id=-1001,
            message_id=1,
            text="សូមផ្ញើ កិច្ចការ ថ្ងៃស្អែក",
            date="2026-12-01T03:00:00+00:00",
        )
    )
    search = MessageSearch(db)
    hits = search.search("កិច្ចការ", chat_id=-1001)
    assert len(hits) == 1
    db.close()


def test_study_assistant_docs_explain_quiz_flashcards_and_decisions() -> None:
    db = Database(":memory:")
    settings = _make_settings()
    assistant = StudyAssistant(db, settings)

    doc_id, msg = assistant.upload_document(
        -1001,
        "week5_notes.txt",
        b"Binary search trees allow O(log n) lookup when balanced. "
        b"AVL trees maintain balance using rotations after insertions.",
        uploaded_by=10,
    )
    assert doc_id is not None
    assert "Saved study document" in msg
    assert len(assistant.list_documents(-1001)) == 1

    explanation = assistant.explain_concept("AVL trees", chat_id=-1001)
    assert "AVL" in explanation

    quiz = assistant.generate_quiz("trees", chat_id=-1001, count=2)
    assert "Practice Quiz" in quiz
    assert "Answer:" in quiz

    cards = assistant.generate_flashcards("trees", chat_id=-1001, count=2)
    assert "Revision Flashcards" in cards
    assert "Front:" in cards and "Back:" in cards

    db.upsert_group(-1001, "CS101", authorized=True)
    db.add_message(
        Message(
            chat_id=-1001,
            message_id=50,
            text="We decided to submit the final slides by Friday.",
            date="2026-12-01T04:00:00+00:00",
            sender_name="Alice",
        )
    )
    decisions = assistant.summarize_decisions(-1001)
    assert "Team Meeting Decisions" in decisions
    assert "Alice" in decisions

    aid = db.add_assignment("Build demo slides", "2026-12-05T10:00:00+00:00", source_chat_id=-1001)
    ok, assign_msg = assistant.assign_owner(aid, 777)
    assert ok is True
    assert "777" in assign_msg
    my_tasks = assistant.list_my_tasks(777)
    assert len(my_tasks) == 1
    assert my_tasks[0]["id"] == aid
    db.close()
