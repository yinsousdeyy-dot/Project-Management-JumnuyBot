"""Lecture & document assistant, exam prep companion, and group project coordinator
(SCRUM-46, SCRUM-47, SCRUM-48, SCRUM-53, SCRUM-54, SCRUM-55, SCRUM-56, SCRUM-57, SCRUM-58).

All features are offline-safe: when a Rayu API key (or injected client) is
available they use the hosted LLM; otherwise they degrade gracefully to
deterministic extraction over stored documents and group messages.
"""

from __future__ import annotations

import io
import re
from datetime import datetime, timezone
from typing import Any, Sequence

from src.config import Database, Settings
from src.message_search import visible_chat_ids
from src.models import Message

__all__ = ["StudyAssistant"]

_DECISION_RE = re.compile(
    r"\b("
    r"decided|decision|agreed|agree|confirm|confirmed|action\s*item|"
    r"assigned\s+to|responsible|owner|we\s+will|let'?s|next\s+step|plan"
    r")\b",
    re.IGNORECASE,
)

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD_RE = re.compile(r"[^\W_]{3,}", re.UNICODE)

_DOC_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS study_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    content TEXT NOT NULL,
    uploaded_by INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
)
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _extract_text_from_bytes(filename: str, raw: bytes) -> str:
    """Extract plain text from uploaded study material bytes."""

    lower = (filename or "").lower()
    if lower.endswith(".pdf"):
        for mod_name in ("pypdf", "PyPDF2"):
            try:
                pdf_mod = __import__(mod_name)
                reader = pdf_mod.PdfReader(io.BytesIO(raw))
                pages = [page.extract_text() or "" for page in reader.pages]
                joined = "\n".join(p.strip() for p in pages if p.strip())
                if joined:
                    return joined
            except Exception:
                pass
        # Best-effort fallback for uncompressed PDF text/UTF-8 bytes.
        decoded = raw.decode("utf-8", errors="ignore")
        printable = re.findall(r"[A-Za-z0-9][A-Za-z0-9 ,.;:!?()'\"/-]{8,}", decoded)
        return "\n".join(printable[:200]).strip()

    for encoding in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            text = raw.decode(encoding)
            if text.strip():
                return text.strip()
        except UnicodeDecodeError:
            continue
    return ""


def _relevant_snippets(
    topic: str,
    docs: Sequence[dict[str, Any]],
    messages: Sequence[Message],
    limit: int = 6,
) -> list[str]:
    """Return top matching text snippets from stored documents and messages."""

    topic_words = set(_WORD_RE.findall((topic or "").lower()))
    pool: list[str] = []
    for doc in docs:
        for line in _SENTENCE_RE.split(str(doc.get("content") or "")):
            clean = " ".join(line.split()).strip()
            if len(clean) >= 20:
                pool.append(f"[{doc.get('filename', 'doc')}] {clean}")
    for msg in messages:
        clean = " ".join((msg.text or "").split()).strip()
        if len(clean) >= 10:
            pool.append(clean)

    if not topic_words:
        return pool[:limit]

    scored: list[tuple[int, str]] = []
    for item in pool:
        words = set(_WORD_RE.findall(item.lower()))
        overlap = len(topic_words & words)
        if overlap > 0:
            scored.append((overlap, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if scored:
        return [text for _, text in scored[:limit]]
    return pool[:limit]


class StudyAssistant:
    """Study document parser, concept explainer, exam prep, and project coordinator."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        client: Any | None = None,
        usage: Any | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.usage = usage
        if client is not None:
            self.client: Any | None = client
        elif getattr(settings, "rayu_api_key", ""):
            from src.announcement_summary import RayuClient

            self.client = RayuClient(
                api_key=settings.rayu_api_key,
                base_url=settings.rayu_base_url,
                model=settings.rayu_model,
            )
        else:
            self.client = None
        self._ensure_table()

    def _ensure_table(self) -> None:
        self.db.execute(_DOC_TABLE_SQL)

    def _ask_ai(self, prompt: str) -> str:
        if self.client is None:
            return ""
        try:
            answer = self.client.complete(prompt)
        except Exception:
            return ""
        if self.usage is not None:
            self._record_usage(prompt, answer)
        return answer.strip() if isinstance(answer, str) else ""

    def _record_usage(self, prompt: str, answer: Any) -> None:
        """Meter one study-assistant generation (best-effort)."""

        tokens_out = len(answer) // 4 if isinstance(answer, str) else 0
        if self.usage is None:
            return
        try:
            self.usage.record(
                0, 0, "study_assistant", len(prompt) // 4, tokens_out
            )
        except Exception:  # noqa: BLE001 - metering must never break a reply
            return

    # -- Lecture & Document Assistant (SCRUM-46, 47, 48) -------------------

    def upload_document(
        self,
        chat_id: int,
        filename: str,
        raw_bytes: bytes,
        uploaded_by: int = 0,
    ) -> tuple[int | None, str]:
        """Parse and store a study document for ``chat_id``."""

        self._ensure_table()
        clean_name = (filename or "document.txt").strip()
        text = _extract_text_from_bytes(clean_name, raw_bytes)
        if not text:
            return None, f"Could not extract readable text from '{clean_name}'."

        capped = text[:20000]
        cursor = self.db.execute(
            """
            INSERT INTO study_documents (chat_id, filename, content, uploaded_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (int(chat_id), clean_name, capped, int(uploaded_by), _utc_now()),
        )
        doc_id = int(cursor.lastrowid or 0)
        return doc_id, (
            f"Saved study document #{doc_id}: '{clean_name}' "
            f"({len(capped)} chars). Use /explain <topic>, /quiz, or /flashcards."
        )

    def _scope(self, chat_id: int | None, owner_user_id: int | None) -> list[int] | None:
        """Resolve the chat ids a study query may read, or ``None`` for no filter."""

        if chat_id is not None:
            return [int(chat_id)]
        if owner_user_id is None:
            return None
        return visible_chat_ids(self.db, int(owner_user_id))

    def _messages(
        self, chat_id: int | None, owner_user_id: int | None
    ) -> list[Message]:
        """List messages for the resolved scope, never leaking other chats."""

        scope = self._scope(chat_id, owner_user_id)
        if scope is None:
            return self.db.list_messages(None)
        return self.db.list_messages_for_chats(scope)

    def list_documents(
        self,
        chat_id: int | None = None,
        owner_user_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """List stored study documents.

        Args:
            chat_id: Optional chat filter.
            owner_user_id: Reader to scope by when ``chat_id`` is ``None``.
                Only their private archive and the groups they have posted in
                are returned. ``None`` here keeps the historical unscoped
                behaviour used by tests and admin flows.
        """

        self._ensure_table()
        scope = self._scope(chat_id, owner_user_id)
        if scope is None:
            return self.db.query("SELECT * FROM study_documents ORDER BY id DESC")
        placeholders = ", ".join("?" for _ in scope)
        return self.db.query(
            f"SELECT * FROM study_documents WHERE chat_id IN ({placeholders}) "
            "ORDER BY id DESC",
            tuple(scope),
        )

    def explain_concept(
        self,
        topic: str,
        chat_id: int | None = None,
        owner_user_id: int | None = None,
    ) -> str:
        """Explain ``topic`` using uploaded study docs and group messages."""

        clean_topic = (topic or "").strip()
        if not clean_topic:
            return "Usage: /explain <topic>"

        docs = self.list_documents(chat_id, owner_user_id)
        messages = self._messages(chat_id, owner_user_id)
        snippets = _relevant_snippets(clean_topic, docs, messages, limit=6)

        context_block = "\n".join(f"- {s}" for s in snippets) if snippets else "(no stored notes)"
        ai_answer = self._ask_ai(
            f"Explain the concept '{clean_topic}' clearly and concisely for a university student.\n"
            f"Course context:\n{context_block}"
        )
        if ai_answer:
            return ai_answer

        if not snippets:
            return (
                f"No study notes found for '{clean_topic}'. "
                "Upload a study file or discuss the topic in the group first."
            )
        bullets = "\n".join(f"- {s[:220]}" for s in snippets[:4])
        return f"Key notes related to '{clean_topic}':\n{bullets}"

    # -- Exam Preparation Companion (SCRUM-53, 54, 55) ---------------------

    def generate_quiz(
        self,
        topic: str = "",
        chat_id: int | None = None,
        count: int = 3,
        owner_user_id: int | None = None,
    ) -> str:
        """Generate practice quiz questions from stored docs and messages."""

        docs = self.list_documents(chat_id, owner_user_id)
        messages = self._messages(chat_id, owner_user_id)
        snippets = _relevant_snippets(topic, docs, messages, limit=max(count * 2, 6))
        if not snippets:
            return "No study material or messages found yet to generate a quiz."

        context_block = "\n".join(f"- {s}" for s in snippets)
        ai_answer = self._ask_ai(
            f"Create {count} short practice quiz questions (with answers at the end) "
            f"based only on these course notes"
            + (f" about '{topic}'" if topic.strip() else "")
            + f":\n{context_block}"
        )
        if ai_answer:
            return ai_answer

        lines = ["Practice Quiz:"]
        for idx, snippet in enumerate(snippets[:count], start=1):
            words = _WORD_RE.findall(snippet)
            target = max(words, key=len) if words else "key term"
            blanked = re.sub(
                rf"\b{re.escape(target)}\b", "_____", snippet[:180], count=1
            )
            lines.append(f"{idx}. Fill in the blank: {blanked}\n   Answer: {target}")
        return "\n\n".join(lines)

    def generate_flashcards(
        self,
        topic: str = "",
        chat_id: int | None = None,
        count: int = 4,
        owner_user_id: int | None = None,
    ) -> str:
        """Generate revision flashcards from stored docs and messages."""

        docs = self.list_documents(chat_id, owner_user_id)
        messages = self._messages(chat_id, owner_user_id)
        snippets = _relevant_snippets(topic, docs, messages, limit=max(count, 5))
        if not snippets:
            return "No study material or messages found yet to create flashcards."

        context_block = "\n".join(f"- {s}" for s in snippets)
        ai_answer = self._ask_ai(
            f"Create {count} concise study flashcards (Front / Back format) "
            f"based on these course notes"
            + (f" for '{topic}'" if topic.strip() else "")
            + f":\n{context_block}"
        )
        if ai_answer:
            return ai_answer

        cards = ["Revision Flashcards:"]
        for idx, snippet in enumerate(snippets[:count], start=1):
            words = _WORD_RE.findall(snippet)
            keyword = max(words, key=len) if words else f"Concept {idx}"
            cards.append(f"Card {idx}\nFront: What should you know about '{keyword}'?\nBack: {snippet[:200]}")
        return "\n\n".join(cards)

    # -- Group Project Coordinator (SCRUM-56, 57, 58) ----------------------

    def summarize_decisions(self, chat_id: int) -> str:
        """Summarize team meeting decisions from group messages."""

        messages = self.db.list_messages(chat_id)
        decision_msgs = [
            msg for msg in messages if _DECISION_RE.search(msg.text or "")
        ][-15:]
        if not decision_msgs:
            return "No team meeting decisions detected in this group yet."

        formatted = "\n".join(
            f"- {msg.sender_name or 'Member'}: {' '.join(msg.text.split())[:220]}"
            for msg in decision_msgs
        )
        ai_answer = self._ask_ai(
            "Summarize the team meeting decisions and action items below into clear bullets:\n"
            + formatted
        )
        if ai_answer:
            return ai_answer
        return f"Team Meeting Decisions:\n{formatted}"

    def assign_owner(
        self,
        assignment_id: int,
        owner_user_id: int,
        actor_id: int | None = None,
        chat_id: int | None = None,
    ) -> tuple[bool, str]:
        """Assign explicit ownership of an assignment to ``owner_user_id``.

        When ``actor_id`` is supplied the caller must be able to see the task:
        a configured admin, the current owner, or a member of the chat the task
        came from. Without an actor the historical permissive behaviour holds.
        """

        row = self.db.get_assignment(int(assignment_id))
        if row is None:
            return False, f"Assignment #{assignment_id} not found."
        if actor_id is not None and not self._can_assign_owner(row, actor_id, chat_id):
            return False, f"You don't have access to task #{assignment_id}."
        self.db.update_assignment(int(assignment_id), owner_user_id=int(owner_user_id))
        return True, (
            f"Assigned #{assignment_id} ({row['title']}) to user {int(owner_user_id)}."
        )

    def _can_assign_owner(
        self,
        row: dict[str, Any],
        actor_id: int,
        chat_id: int | None,
    ) -> bool:
        """Return whether ``actor_id`` may reassign the task in ``row``."""

        try:
            actor = int(actor_id)
        except (TypeError, ValueError):
            return True

        if actor in {int(admin) for admin in getattr(self.settings, "admin_user_ids", ())}:
            return True

        if row.get("owner_user_id") is not None:
            try:
                if int(row["owner_user_id"]) == actor:
                    return True
            except (TypeError, ValueError):
                pass

        source_chat = row.get("source_chat_id")
        if source_chat is None:
            return True
        if chat_id is None:
            # Unscoped internal caller: nothing to compare the task against.
            return True
        try:
            return int(chat_id) == int(source_chat)
        except (TypeError, ValueError):
            return False

    def list_my_tasks(self, owner_user_id: int) -> list[dict[str, Any]]:
        """List all assignments owned by ``owner_user_id``."""

        return [
            row
            for row in self.db.list_assignments()
            if row.get("owner_user_id") == int(owner_user_id)
            and row.get("status") != "dismissed"
        ]
