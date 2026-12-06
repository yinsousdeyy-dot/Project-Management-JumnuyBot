"""Free-form private-chat answers grounded in the user's own archive (SCRUM-47).

A private chat is the user's own space: ``chat_id == user_id``, so every
message the user sends to the bot is already stored in that archive. This
module turns an otherwise unrecognised sentence ("Hi", "show me my schedule")
into a real answer built only from three local sources:

* the last :attr:`~src.config.Settings.chat_context_messages` archived messages
  from the past 30 days,
* the top :data:`SEARCH_HITS` keyword hits for the question,
* the caller's open tasks, with due dates rendered in their own timezone.

Nothing is fetched from the network unless a gateway key is configured, and a
missing key, a timeout or any other failure degrades to a deterministic local
answer instead of raising. The handler layer is the only place that decides
what an attachment means; :meth:`ChatAssistant.answer` never downloads bytes.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from src.ai_usage import UsageMeter
from src.announcement_summary import RayuClient
from src.config import Database, Settings
from src.message_search import MessageSearch
from src.models import Message
from src.source_references import format_message_date

__all__ = ["ChatAssistant", "GROUP_SYSTEM_PROMPT", "SYSTEM_PROMPT"]

#: Grounding rules handed to the model on every free-form chat request.
SYSTEM_PROMPT = (
    "You are JumnuyBot, a personal assistant in a private Telegram chat. "
    "Answer ONLY from the provided context (the user's saved messages and "
    "tasks). If the answer is not in the context, say so plainly and suggest "
    "/search or /ask. Keep dates exactly as formatted in the context (they "
    "are in the user's timezone). Reply in the user's language — English or "
    "Khmer — in plain text, under ~1200 characters, no HTML, no markdown tables."
)

#: Grounding rules for a group answer: one course group, never a private archive.
#: It states the bot's real abilities on purpose, because an absolute "no access
#: to a private archive" made the model deny skills it actually has.
GROUP_SYSTEM_PROMPT = (
    "You are JumnuyBot, answering in a course group chat. Answer ONLY from the "
    "provided context: messages stored from THIS one course group. Never "
    "mention or invent anyone's private chat, private archive or tasks. About "
    "your own abilities, be accurate: you CAN read documents sent to this group "
    "(their extracted text is in the context), you CANNOT see photos or images, "
    "and you CAN search and cite this group's messages. If the answer is not in "
    "the context, say so plainly and suggest /ask with a shorter question. "
    "Quote dates exactly as formatted in the context and reply in the group's "
    "language — English or Khmer — in plain text, under ~1200 characters, no "
    "HTML, no markdown tables."
)

#: How far back the archive context reaches.
ARCHIVE_WINDOW_DAYS = 30

#: Number of keyword hits offered to the model.
SEARCH_HITS = 5

#: Number of hits quoted when the model cannot be reached.
FALLBACK_HITS = 3

#: Longest single archived message included in the context, in characters.
MAX_MESSAGE_CHARS = 500

#: Shown when neither the model nor a search hit can answer.
FALLBACK_HINT = (
    "I could not find that in your saved messages. Try /search with a few "
    "keywords, or /ask with a shorter question."
)

#: Shown when the gateway answered but took too long.
TIMEOUT_REPLY = "That took too long — please try again."

logger = logging.getLogger(__name__)


class ChatAssistant:
    """Answer free-form private-chat questions from the user's own data."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        client: Any | None = None,
        *,
        search: MessageSearch | None = None,
        usage: UsageMeter | None = None,
    ) -> None:
        """Store the collaborators; no network or SQL runs until ``answer``.

        Args:
            db: Shared storage (archive, users, tasks).
            settings: Immutable runtime configuration.
            client: Optional pre-built AI client exposing
                ``chat(messages, max_tokens=...)``. When omitted a
                :class:`~src.announcement_summary.RayuClient` is created only
                if ``settings.rayu_api_key`` is set.
            search: Optional shared search index; a private one is created
                otherwise.
            usage: Optional meter so a successful generation is recorded, which
                keeps the caller's daily quota honest.
        """

        self.db = db
        self.settings = settings
        self.search = search if search is not None else MessageSearch(db)
        self.usage = usage
        self.client = self._resolve_client(client)

    # -- construction ------------------------------------------------------

    def _resolve_client(self, client: Any | None) -> Any | None:
        """Return a usable client, or ``None`` when the model is unavailable.

        A client without ``chat`` (older fakes and the summarizer-only test
        doubles expose just ``complete``) cannot serve a multi-message
        conversation, so it is treated as unconfigured rather than failing at
        call time.
        """

        if client is not None:
            return client if callable(getattr(client, "chat", None)) else None
        if not self._ai_configured():
            return None
        return RayuClient(
            api_key=self.settings.rayu_api_key,
            base_url=self.settings.rayu_base_url,
            model=self.settings.rayu_model,
            timeout=int(getattr(self.settings, "ai_timeout_seconds", 45) or 45),
        )

    def _ai_configured(self) -> bool:
        """Mirror ``health._ai_configured``: a non-blank gateway key."""

        return bool(str(getattr(self.settings, "rayu_api_key", "") or "").strip())

    # -- public API --------------------------------------------------------

    def answer(
        self,
        user_id: int,
        question: str,
        *,
        attachment_text: str = "",
        history: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Answer ``question`` from the caller's archive, tasks and search hits.

        Never raises: a missing key, a timeout or any other failure degrades to
        a deterministic reply built from the local search hits.

        Args:
            user_id: Owner of the private chat (``chat_id == user_id``).
            question: The user's sentence, already stripped by the handler.
            attachment_text: Plain text pre-extracted from a document the
                handler downloaded. Clamped to
                :attr:`~src.config.Settings.chat_doc_text_limit`.
            history: Earlier turns of one task, oldest first, as
                ``{"role", "content"}`` dicts. They are replayed before the
                current question without replacing the archive context, and
                are capped by :func:`_history_turns`.

        Returns:
            ``{"ok", "reply", "used_ai", "sources"}`` where ``sources`` lists
            the cited ``{chat_id, message_id, label}`` mappings.
        """

        user_tz = self._user_timezone(user_id)
        hits = self._search_hits(user_id, question)
        sources = [
            {
                "chat_id": hit.message.chat_id,
                "message_id": hit.message.message_id,
                "label": _clip(hit.message.text or "", 80),
            }
            for hit in hits
        ]

        if self.client is None:
            return self._fallback(hits, user_tz)

        messages = self._build_messages(
            user_id, question, attachment_text, hits, user_tz, history
        )
        try:
            reply = self.client.chat(messages, max_tokens=None)
        except Exception as exc:  # noqa: BLE001 - a chat failure must not break the bot
            if _is_timeout(exc):
                logger.info("Free-form chat timed out for user %s", user_id)
                return {
                    "ok": False,
                    "reply": TIMEOUT_REPLY,
                    "used_ai": False,
                    "sources": sources,
                }
            logger.warning(
                "Free-form chat failed for user %s (%s)", user_id, type(exc).__name__
            )
            return self._fallback(hits, user_tz, sources=sources)

        text = str(reply or "").strip()
        if not text:
            return self._fallback(hits, user_tz, sources=sources)

        self._record_usage(user_id, messages, text)
        return {"ok": True, "reply": text, "used_ai": True, "sources": sources}

    def answer_group(
        self, chat_id: int, question: str, *, requester_id: int
    ) -> dict[str, Any]:
        """Answer an addressed question from ONE authorized group's messages.

        This is a deliberately separate path from :meth:`answer`: the private
        method is scoped to ``[user_id]`` by construction, while this one is
        scoped to ``[chat_id]``. Neither the requester's private archive nor
        their tasks are ever read here, so a group answer can never leak
        private or cross-group content.

        Quota metering is charged to ``requester_id`` (the sender who asked),
        not to the group, so the per-user daily cap stays honest. The handler
        runs this through ``BotServices.call``, which enforces that cap and
        bounds the request with ``ai_timeout_seconds``.

        Args:
            chat_id: Group chat whose stored messages ground the answer.
            question: The addressed question, already stripped of the mention.
            requester_id: Telegram user the AI usage is charged to.

        Returns:
            ``{"ok", "reply", "used_ai", "sources"}`` with ``sources`` as
            ``{chat_id, message_id, label}`` mappings from this group only.
        """

        user_tz = self._user_timezone(requester_id)
        hits = self._group_search_hits(chat_id, question)
        sources = [
            {
                "chat_id": hit.message.chat_id,
                "message_id": hit.message.message_id,
                "label": _clip(hit.message.text or "", 80),
            }
            for hit in hits
        ]

        if self.client is None:
            # Without a gateway key the deterministic group hits are all there
            # is. No hit means the handler shows its NO_MATCHES text.
            if not hits:
                return {"ok": False, "reply": "", "used_ai": False, "sources": []}
            return self._fallback(hits, user_tz)

        archive = self._group_archive(chat_id)
        if not archive and not hits:
            return {"ok": False, "reply": "", "used_ai": False, "sources": []}

        messages = self._build_group_messages(question, archive, hits, user_tz)
        try:
            reply = self.client.chat(messages, max_tokens=None)
        except Exception as exc:  # noqa: BLE001 - a chat failure must not break the bot
            if _is_timeout(exc):
                logger.info("Group answer timed out for chat %s", chat_id)
                return {
                    "ok": False,
                    "reply": TIMEOUT_REPLY,
                    "used_ai": False,
                    "sources": sources,
                }
            logger.warning(
                "Group answer failed for chat %s (%s)", chat_id, type(exc).__name__
            )
            return self._fallback(hits, user_tz, sources=sources)

        text = str(reply or "").strip()
        if not text:
            return self._fallback(hits, user_tz, sources=sources)

        self._record_usage(requester_id, messages, text, group_id=chat_id)
        return {"ok": True, "reply": text, "used_ai": True, "sources": sources}

    # -- context -----------------------------------------------------------

    def _user_timezone(self, user_id: int) -> str:
        """Return the caller's IANA zone, falling back to the default."""

        try:
            row = self.db.get_user(user_id) or {}
        except Exception:  # noqa: BLE001 - a bad row must not break a reply
            row = {}
        return (
            str(row.get("timezone") or "").strip()
            or str(getattr(self.settings, "default_timezone", "UTC") or "UTC")
        )

    def _archive(self, user_id: int) -> list[Message]:
        """Return the most recent archived private messages, oldest first."""

        since = (
            datetime.now(timezone.utc) - timedelta(days=ARCHIVE_WINDOW_DAYS)
        ).isoformat(timespec="seconds")
        limit = max(int(getattr(self.settings, "chat_context_messages", 12) or 0), 0)
        if limit == 0:
            return []
        try:
            messages = list(self.db.list_messages_for_chats([user_id], since=since))
        except Exception:  # noqa: BLE001 - context is best effort
            logger.debug("Could not read the private archive for user %s", user_id)
            return []
        return messages[-limit:]

    def _group_archive(self, chat_id: int) -> list[Message]:
        """Return the most recent messages of ``chat_id``, oldest first.

        Scoped to exactly one chat id, so another group's messages can never
        enter the context even when both are authorized.
        """

        since = (
            datetime.now(timezone.utc) - timedelta(days=ARCHIVE_WINDOW_DAYS)
        ).isoformat(timespec="seconds")
        limit = max(int(getattr(self.settings, "chat_context_messages", 12) or 0), 0)
        if limit == 0:
            return []
        try:
            messages = list(self.db.list_messages_for_chats([chat_id], since=since))
        except Exception:  # noqa: BLE001 - context is best effort
            logger.debug("Could not read the archive for group %s", chat_id)
            return []
        return messages[-limit:]

    def _group_search_hits(self, chat_id: int, question: str) -> list[Any]:
        """Return keyword hits inside ``chat_id`` only, never raising."""

        if not (question or "").strip():
            return []
        try:
            return list(self.search.search(question, chat_id, SEARCH_HITS))
        except Exception:  # noqa: BLE001 - search is optional context
            logger.debug("Group search for the free-form chat failed")
            return []

    def _search_hits(self, user_id: int, question: str) -> list[Any]:
        """Return the caller's own keyword hits for ``question``, never raising."""

        if not (question or "").strip():
            return []
        try:
            return list(self.search.search(question, user_id, SEARCH_HITS))
        except Exception:  # noqa: BLE001 - search is optional context
            logger.debug("Search for the free-form chat failed")
            return []

    def _open_tasks(self, user_id: int, user_tz: str) -> list[str]:
        """Return one ``- title — due <when>`` line per open task."""

        try:
            rows = list(self.db.list_tasks(user_id=user_id))
        except Exception:  # noqa: BLE001 - tasks are optional context
            logger.debug("Could not list tasks for user %s", user_id)
            return []
        lines: list[str] = []
        for row in rows:
            title = str(row.get("title") or "").strip() or "(untitled task)"
            due = str(row.get("due_date") or "").strip()
            suffix = f" — due {format_message_date(due, user_tz)}" if due else ""
            status = str(row.get("status") or "").strip()
            progress = f" [{status}]" if status and status != "open" else ""
            lines.append(f"- {title}{suffix}{progress}")
        return lines

    def _build_messages(
        self,
        user_id: int,
        question: str,
        attachment_text: str,
        hits: list[Any],
        user_tz: str,
        history: list[dict[str, str]] | None = None,
    ) -> list[dict[str, str]]:
        """Assemble the OpenAI-format conversation sent to the gateway.

        The archive, search hits, open tasks and attachment always form the
        grounding context. ``history`` (one task's earlier turns) is replayed
        after it and before the current question, so a follow-up keeps its
        thread without losing the archive.
        """

        sections: list[str] = []
        archive = self._archive(user_id)
        if archive:
            sections.append("### Recent messages")
            sections.extend(
                f"- [{format_message_date(message.date, user_tz)}] "
                f"{_clip(message.text, MAX_MESSAGE_CHARS)}"
                for message in archive
                if str(message.text or "").strip()
            )
        if hits:
            sections.append("### Search results")
            sections.extend(
                f"- [{format_message_date(hit.message.date, user_tz)}] "
                f"{_clip(hit.message.text, MAX_MESSAGE_CHARS)}"
                for hit in hits
                if str(hit.message.text or "").strip()
            )
        tasks = self._open_tasks(user_id, user_tz)
        if tasks:
            sections.append("### Open tasks")
            sections.extend(tasks)

        limit = max(int(getattr(self.settings, "chat_doc_text_limit", 0) or 0), 0)
        document = (attachment_text or "").strip()[:limit] if limit else ""
        if document:
            sections.append("### Attached document")
            sections.append(document)

        earlier = _history_turns(history)
        if earlier:
            sections.append("### Earlier turns in this task")
            sections.extend(
                f"- {turn['role']}: {_clip(turn['content'], MAX_MESSAGE_CHARS)}"
                for turn in earlier
            )

        if not sections:
            sections.append("(no saved messages or tasks yet)")

        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "Context:\n"
                + "\n".join(sections)
                + f"\n\nQuestion: {question.strip()}",
            },
        ]

    def _build_group_messages(
        self,
        question: str,
        archive: list[Message],
        hits: list[Any],
        user_tz: str,
    ) -> list[dict[str, str]]:
        """Assemble the conversation for one group, without private context.

        Same section structure as :meth:`_build_messages`, minus the open
        tasks and attached document: neither belongs to a group. The system
        framing names the single course group so the model never presents the
        context as the asker's private archive.
        """

        sections: list[str] = []
        if archive:
            sections.append("### Recent messages in this group")
            sections.extend(
                f"- [{format_message_date(message.date, user_tz)}] "
                f"{_clip(message.text, MAX_MESSAGE_CHARS)}"
                for message in archive
                if str(message.text or "").strip()
            )
        if hits:
            sections.append("### Search results in this group")
            sections.extend(
                f"- [{format_message_date(hit.message.date, user_tz)}] "
                f"{_clip(hit.message.text, MAX_MESSAGE_CHARS)}"
                for hit in hits
                if str(hit.message.text or "").strip()
            )
        if not sections:
            sections.append("(no stored messages in this group yet)")

        return [
            {"role": "system", "content": GROUP_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "Context from one course group:\n"
                + "\n".join(sections)
                + f"\n\nQuestion: {question.strip()}",
            },
        ]

    # -- fallbacks ---------------------------------------------------------

    def _fallback(
        self,
        hits: list[Any],
        user_tz: str,
        *,
        sources: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Quote the best local hits, or a hint when nothing matched."""

        lines: list[str] = []
        for index, hit in enumerate(hits[:FALLBACK_HITS], start=1):
            text = _clip(hit.message.text or "", 160)
            if not text:
                continue
            when = format_message_date(hit.message.date, user_tz)
            lines.append(f"{index}. {when} — {text}")
        reply = "\n".join(lines) if lines else FALLBACK_HINT
        return {
            "ok": bool(lines),
            "reply": reply,
            "used_ai": False,
            "sources": sources
            if sources is not None
            else [
                {
                    "chat_id": hit.message.chat_id,
                    "message_id": hit.message.message_id,
                    "label": _clip(hit.message.text or "", 80),
                }
                for hit in hits
            ],
        }

    def _record_usage(
        self,
        user_id: int,
        messages: list[dict[str, str]],
        reply: str,
        *,
        group_id: int | None = None,
    ) -> None:
        """Record one usage event so the daily quota reflects this answer.

        ``group_id`` names the group a group answer served; a private answer
        keeps the historical ``user_id`` attribution.
        """

        if self.usage is None:
            return
        try:
            prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
            self.usage.record(
                user_id,
                user_id if group_id is None else group_id,
                "free_chat",
                tokens_in=prompt_chars // 4,
                tokens_out=len(reply) // 4,
                model=str(getattr(self.settings, "rayu_model", "") or ""),
            )
        except Exception:  # noqa: BLE001 - metering must never break a reply
            logger.debug("Could not record free-form chat usage")


#: Turns of one task replayed into the prompt, oldest first.
HISTORY_TURNS = 8

#: Total characters of task history allowed in one prompt.
HISTORY_CHARS = 3000


def _history_turns(
    history: list[dict[str, str]] | None,
) -> list[dict[str, str]]:
    """Return the last few usable turns of one task, oldest first.

    Both caps apply: at most :data:`HISTORY_TURNS` turns and at most
    :data:`HISTORY_CHARS` characters in total. The newest turns are kept, so a
    long thread keeps its most recent context rather than its opening.

    Args:
        history: Earlier ``{"role", "content"}`` turns, oldest first. Anything
            that is not a user or assistant turn with text is skipped.

    Returns:
        A new list of plain ``{"role", "content"}`` dicts, never the caller's
        objects, so the assistant cannot mutate a task's stored history.
    """

    if not history:
        return []
    usable: list[dict[str, str]] = []
    for turn in history:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "").strip().lower()
        content = str(turn.get("content") or "").strip()
        if role not in {"user", "assistant"} or not content:
            continue
        usable.append({"role": role, "content": content})
    selected: list[dict[str, str]] = []
    used = 0
    for turn in reversed(usable[-HISTORY_TURNS:]):
        cost = len(turn["content"])
        if selected and used + cost > HISTORY_CHARS:
            break
        selected.append(turn)
        used += cost
    selected.reverse()
    return selected


def _clip(text: Any, limit: int) -> str:
    """Return ``text`` flattened to one line and cut to ``limit`` characters."""

    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 3, 0)].rstrip() + "..."


def _is_timeout(exc: BaseException) -> bool:
    """Return whether ``exc`` reports a request timeout."""

    import requests

    if isinstance(exc, (TimeoutError, requests.exceptions.Timeout)):
        return True
    # ``requests`` wraps socket timeouts; asyncio raises its own subclass.
    return isinstance(exc, requests.exceptions.RequestException) and isinstance(
        getattr(exc, "__cause__", None), TimeoutError
    )
