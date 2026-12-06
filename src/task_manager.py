"""In-memory multi-task routing for private chats (SCRUM-47).

A private user may work on several threads at once (a lab report, a thesis
outline, a payment). Each thread is a :class:`Task` with its own short history,
routing keywords and the ids of the bot messages that belong to it. The manager
is deliberately small and process-local: no SQLite table is added for this
first version, and a restart simply forgets the open threads.

Routing is deterministic and offline:

1. a reply to one of the bot's task messages selects that task;
2. otherwise each follow-up scores one point per token it shares with a task's
   topic and keywords, and a task wins only when its score is strictly highest;
3. a tie, a zero score, or several open tasks with nothing in common keeps the
   prompt unassigned so the handler can ask the user which task it belongs to.

Every mutation is guarded by one :class:`asyncio.Lock` per user, because the bot
application now handles concurrent updates: two of the same user's messages can
be routed at the same time. The lock only protects state reads and writes; the
model call always happens outside it.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone

__all__ = ["DEFAULT_MAX_OPEN", "Route", "Task", "TaskManager", "tokenize"]

#: A Khmer run is one token because the script has no word spaces; every other
#: word is a run of letters and digits, so accented Latin words stay whole.
_TOKEN_RE = re.compile(r"[\u1780-\u17ff]+|[^\W_]+", re.UNICODE)

#: Longest topic shown in a list and in a routing question, in characters.
TOPIC_LIMIT = 60

#: Turns kept per task; the chat assistant applies its own prompt cap too.
HISTORY_LIMIT = 20

#: Open tasks allowed per user when the caller does not say otherwise.
DEFAULT_MAX_OPEN = 5

#: Words that carry no topic, dropped from routing so "can you tell me
#: about the deadline" is not won by the task that also said "about".
_STOPWORDS: frozenset[str] = frozenset(
    {"about", "again", "could", "does", "have", "into", "just", "like",
     "more", "need", "please", "should", "some", "tell", "than", "that",
     "them", "then", "there", "this", "what", "when", "where", "which",
     "who", "why", "will", "with", "would", "your", "task", "tasks"}
)


def tokenize(text: str) -> set[str]:
    """Return the lowercase routing tokens of ``text``.

    Args:
        text: Any user text (a topic or a follow-up prompt).

    Returns:
        A set of tokens. Text is normalised to NFC first so decomposed
        accents match composed ones; words are matched over all letters
        and digits, so accented Latin words survive. Single-character
        pieces are dropped because "a" or "1" would link unrelated
        threads, except Khmer, where one character can be a word.
    """

    tokens: set[str] = set()
    for raw in _TOKEN_RE.findall(
        unicodedata.normalize("NFC", str(text or "")).lower()
    ):
        if len(raw) < 2 and raw.isascii():
            continue
        if raw in _STOPWORDS:
            continue
        tokens.add(raw)
    return tokens


def _overlap(prompt_tokens: set[str], keywords: set[str]) -> int:
    """Count how many prompt tokens a task's keywords cover.

    A prompt token counts once when a keyword equals it or, for scripts
    without spaces (Khmer), when one contains the other.
    """

    hits = 0
    for token in prompt_tokens:
        if token in keywords:
            hits += 1
        elif not token.isascii():
            if any(token in key or key in token for key in keywords):
                hits += 1
    return hits


def _topic(text: str) -> str:
    """Return ``text`` flattened to one line and cut to :data:`TOPIC_LIMIT`."""

    clean = " ".join(str(text or "").split())
    if len(clean) <= TOPIC_LIMIT:
        return clean
    cut = clean[: max(TOPIC_LIMIT - 3, 0)]
    head, space, _ = cut.rpartition(" ")
    if space and len(head) >= TOPIC_LIMIT // 2:
        cut = head
    return cut.rstrip() + "..."


def _task_id(value: object) -> int | None:
    """Return ``value`` as a task id, or ``None`` when it is not one.

    Booleans are refused even though ``int(True)`` is one, and a float with a
    fraction is refused rather than silently truncated.
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


@dataclass
class Task:
    """One open thread: a short topic, its own history and routing state.

    Attributes:
        id: Per-user sequential number, never reused after a close.
        label: User-facing label, ``"Task<id>"``.
        topic: The opening prompt, flattened and capped at 60 characters.
        history: Alternating ``{"role", "content"}`` turns for this thread.
        keywords: Lowercase tokens used to route later follow-ups.
        message_ids: Ids of the bot messages that belong to this thread.
        created_at: When the task was opened (UTC).
        owner_id: The user owning this task, so per-task writes need no scan.
    """

    id: int
    label: str
    topic: str
    history: list[dict[str, str]] = field(default_factory=list)
    keywords: set[str] = field(default_factory=set)
    message_ids: set[int] = field(default_factory=set)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    owner_id: int = 0


@dataclass(frozen=True)
class Route:
    """Where one follow-up belongs.

    Attributes:
        task: The single task the prompt belongs to, or ``None``.
        needs_choice: True when the handler must ask which task is meant.
        candidates: The tasks to offer when ``needs_choice`` is true, newest
            first; empty otherwise.
    """

    task: Task | None
    needs_choice: bool
    candidates: list[Task]


class TaskManager:
    """Route private-chat prompts to per-user open tasks, concurrently safe."""

    def __init__(self, max_open: int = DEFAULT_MAX_OPEN) -> None:
        """Create an empty manager; no task exists until ``open_task``.

        Args:
            max_open: How many tasks one user may keep open at once. Values
                below one are raised to one so a user can always have a task.
        """

        try:
            self.max_open = max(int(max_open), 1)
        except (TypeError, ValueError):
            self.max_open = DEFAULT_MAX_OPEN
        self._open: dict[int, dict[int, Task]] = {}
        self._counter: dict[int, int] = {}
        self._pending: dict[int, str] = {}
        self._index: dict[int, dict[int, int]] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    # -- locking -----------------------------------------------------------

    def _lock(self, user_id: int) -> asyncio.Lock:
        """Return (creating lazily) the per-user lock guarding task state."""

        lock = self._locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[user_id] = lock
        return lock

    def _open_tasks(self, user_id: int) -> list[Task]:
        """Return this user's open tasks, newest first; callers hold the lock."""

        return [
            task
            for _, task in sorted(
                self._open.get(user_id, {}).items(), reverse=True
            )
        ]

    # -- lifecycle ---------------------------------------------------------

    async def open_task(self, user_id: int, topic: str) -> Task | None:
        """Open a new task for ``topic``, or refuse at the per-user cap.

        Args:
            user_id: Private-chat owner (``chat_id == user_id``).
            topic: The opening prompt; it becomes the topic and the keywords.

        Returns:
            The new :class:`Task`, or ``None`` when the topic is blank or the
            user already keeps ``max_open`` tasks. The caller shows the list
            and asks the user to close one.
        """

        clean = _topic(topic)
        if not clean:
            return None
        async with self._lock(user_id):
            if len(self._open.get(user_id, {})) >= self.max_open:
                return None
            next_id = self._counter.get(user_id, 0) + 1
            self._counter[user_id] = next_id
            task = Task(
                id=next_id,
                label=f"Task{next_id}",
                topic=clean,
                keywords=tokenize(str(topic or "")),
                owner_id=user_id,
            )
            self._open.setdefault(user_id, {})[next_id] = task
            return task

    async def close(self, user_id: int, task_id: int) -> bool:
        """Close one task and forget its message index.

        Returns:
            True when the task was open and is now closed, else False.
        """

        target = _task_id(task_id)
        if target is None:
            return False
        async with self._lock(user_id):
            task = self._open.get(user_id, {}).pop(target, None)
            if task is None:
                return False
            index = self._index.get(user_id)
            if index:
                for message_id in [
                    message_id
                    for message_id, owner in index.items()
                    if owner == task.id
                ]:
                    index.pop(message_id, None)
            if not self._open.get(user_id):
                self._open.pop(user_id, None)
            if not self._index.get(user_id):
                self._index.pop(user_id, None)
            # The counter is kept so a closed id is never handed out again.
            return True

    async def list_open(self, user_id: int) -> list[Task]:
        """Return this user's open tasks, newest first."""

        async with self._lock(user_id):
            return self._open_tasks(user_id)

    async def find(self, user_id: int, task_id: int) -> Task | None:
        """Return one open task by id, or ``None`` when it is closed."""

        target = _task_id(task_id)
        if target is None:
            return None
        async with self._lock(user_id):
            return self._open.get(user_id, {}).get(target)

    # -- routing -----------------------------------------------------------

    async def route(
        self, user_id: int, prompt: str, reply_to_message_id: int | None = None
    ) -> Route:
        """Decide which open task ``prompt`` belongs to.

        Args:
            user_id: Private-chat owner.
            prompt: The follow-up text.
            reply_to_message_id: The id of the message the user replied to, if
                any. When it belongs to one of this user's tasks, that task
                wins outright and no scoring happens.

        Returns:
            A :class:`Route`. With no open task the result carries neither a
            task nor a choice, which means "open the first task". A reply hit
            or a single clearly best score selects a task. Anything else asks
            the user, offering every open task newest first.
        """

        async with self._lock(user_id):
            tasks = self._open_tasks(user_id)
            if not tasks:
                return Route(task=None, needs_choice=False, candidates=[])
            if reply_to_message_id is not None:
                owner = self._index.get(user_id, {}).get(reply_to_message_id)
                matched = next((task for task in tasks if task.id == owner), None)
                if matched is not None:
                    return Route(task=matched, needs_choice=False, candidates=[])
                # The user pointed at a message no open task owns; guessing by
                # keywords would answer a different thread than the one meant.
                return Route(task=None, needs_choice=True, candidates=list(tasks))
            tokens = tokenize(prompt)
            scores = [(task, _overlap(tokens, task.keywords)) for task in tasks]
            best = max(score for _, score in scores)
            winners = [task for task, score in scores if score == best]
            if best > 0 and len(winners) == 1:
                return Route(task=winners[0], needs_choice=False, candidates=[])
            # No shared word or a tie: never guess, ask instead.
            return Route(task=None, needs_choice=True, candidates=list(tasks))

    async def pending(self, user_id: int, prompt: str) -> bool:
        """Keep ``prompt`` until the user picks a task with an inline button.

        Args:
            user_id: Private-chat owner.
            prompt: The follow-up text to answer once the choice is made.

        Returns:
            False when ``prompt`` is blank or a prompt is already waiting for
            this user; the earlier prompt is kept, never overwritten.
        """

        text = str(prompt or "").strip()
        if not text:
            return False
        async with self._lock(user_id):
            if user_id in self._pending:
                return False
            self._pending[user_id] = text
            return True

    async def take_pending(self, user_id: int, task_id: int | None = None) -> str | None:
        """Return and clear the prompt waiting for this user's button press.

        Args:
            user_id: Private-chat owner.
            task_id: The chosen task id, or ``0`` for "new task". It is only
                read by the caller; the pending prompt is returned either way.

        Returns:
            The stored prompt, or ``None`` when nothing was waiting.
        """

        async with self._lock(user_id):
            return self._pending.pop(user_id, None)

    # -- per-task state ----------------------------------------------------

    async def record(self, task: Task, role: str, content: str) -> bool:
        """Append one turn to ``task``'s history and learn from user turns.

        Args:
            task: The task being answered.
            role: ``"user"`` or ``"assistant"``; anything else is ignored.
            content: The turn text; blank text is ignored.

        Returns:
            True when the turn was stored, False when it was ignored because
            the task is closed, the role is unknown or the text is blank.
        """

        text = str(content or "").strip()
        if role not in {"user", "assistant"} or not text:
            return False
        async with self._lock(task.owner_id):
            if self._open.get(task.owner_id, {}).get(task.id) is not task:
                return False
            task.history.append({"role": role, "content": text})
            del task.history[:-HISTORY_LIMIT]
            if task.history and task.history[0]["role"] != "user":
                # Keep the thread starting on a user turn so the prompt pairs.
                del task.history[0]
            if role == "user":
                # A follow-up is a useful keyword source too, but the model's
                # own words are not: they would route unrelated text later.
                task.keywords |= tokenize(text)
            return True

    async def remember_message(self, task: Task, message_id: int | None) -> bool:
        """Remember that ``message_id`` is one of ``task``'s bot messages.

        Returns:
            True when the id was remembered, False when it was ignored because
            the task is closed or the id is not an integer.
        """

        if not isinstance(message_id, int) or isinstance(message_id, bool):
            return False
        async with self._lock(task.owner_id):
            if self._open.get(task.owner_id, {}).get(task.id) is not task:
                return False
            task.message_ids.add(message_id)
            self._index.setdefault(task.owner_id, {})[message_id] = task.id
            return True

    async def lookup_by_message(
        self, user_id: int, message_id: int | None
    ) -> Task | None:
        """Return the open task owning ``message_id``, or ``None``."""

        if message_id is None:
            return None
        async with self._lock(user_id):
            owner = self._index.get(user_id, {}).get(message_id)
            if owner is None:
                return None
            return self._open.get(user_id, {}).get(owner)
