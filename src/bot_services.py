"""Composition root for the live Telegram bot (SCRUM-45).

:class:`BotServices` bundles the already-complete Sprint 3 feature modules --
consent, ingestion, search, summarization and access control -- behind one
small object that the Telegram handler layer reads from
``context.bot_data["services"]``.

Two invariants make this module safe in production and in tests:

* **No token, no network.** :func:`build_services` only constructs objects.
  Creating :class:`~src.announcement_summary.AnnouncementSummarizer` never
  contacts the Rayu gateway, and nothing here talks to Telegram.
* **One serialized database connection.** The shared
  :class:`~src.config.Database` owns a single SQLite connection created with
  ``check_same_thread=False``. :meth:`BotServices.call` funnels every blocking
  operation through :func:`asyncio.to_thread` while holding one
  :class:`threading.Lock`, so concurrent handlers never interleave writes on
  that connection and the event loop itself is never blocked.
* **Network never waits on the database lock.** Bound methods of the
  gateway/Twilio services are detected by :func:`_is_network` and routed to
  :meth:`BotServices.call_net`, which runs the blocking call in a worker
  thread *without* the database lock and under a bounded
  ``settings.ai_timeout_seconds`` timeout. A slow model or a stalled phone
  call therefore cannot stall search, reminders or storage for other chats.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, get_origin, get_type_hints

from src.access_control import AccessController
from src.ai_usage import UsageMeter, quota_subject
from src.announcement_summary import AnnouncementSummarizer
from src.assignment_manager import AssignmentManager, ReminderScheduler
from src.call_escalation import CallEscalator
from src.chat_assistant import ChatAssistant
from src.config import Database, Settings, load_settings
from src.conversation_digest import ConversationDigest
from src.group_connector import GroupConnector
from src.message_ingestion import MessageIngestor
from src.message_search import MessageSearch, TTLCache
from src.personal_assistant import PersonalAssistant
from src.study_assistant import StudyAssistant
from src.task_manager import TaskManager
from src.urgency import UrgencyAnalyzer

__all__ = ["NETWORK_CALLABLES", "BotServices", "build_services"]

#: Class names whose bound methods reach the outside world (Rayu gateway or
#: Twilio) and must therefore never hold the shared database lock.
NETWORK_CALLABLES: frozenset[str] = frozenset(
    {
        "AnnouncementSummarizer",
        "UrgencyAnalyzer",
        "StudyAssistant",
        "CallEscalator",
        "ChatAssistant",
    }
)

#: The subset of :data:`NETWORK_CALLABLES` that spends hosted-model budget and
#: is therefore charged against the per-user daily AI quota. ``CallEscalator``
#: is deliberately absent: placing a phone call is not an AI request.
AI_CALLABLES: frozenset[str] = NETWORK_CALLABLES - {"CallEscalator"}

#: Fallback AI timeout when settings do not carry ``ai_timeout_seconds``.
DEFAULT_AI_TIMEOUT_SECONDS = 45

logger = logging.getLogger(__name__)


def _is_network(fn: Callable[..., Any]) -> bool:
    """Return whether ``fn`` is a bound method of a network-capable service.

    Detection is structural rather than an exact-function registry: it walks
    the bound instance's MRO, so subclasses are recognised too and plain
    functions or lambdas are never mistaken for network calls.
    """

    owner = getattr(fn, "__self__", None)
    if owner is None:
        return False
    return any(klass.__name__ in NETWORK_CALLABLES for klass in type(owner).__mro__)


def _is_ai(fn: Callable[..., Any]) -> bool:
    """Return whether ``fn`` is a bound method that spends hosted-model budget.

    Same structural detection as :func:`_is_network`, restricted to
    :data:`AI_CALLABLES`, so phone-call escalation stays exempt from the AI
    quota while every model-backed feature is charged.
    """

    owner = getattr(fn, "__self__", None)
    if owner is None:
        return False
    return any(klass.__name__ in AI_CALLABLES for klass in type(owner).__mro__)


def _charged_user_id(
    explicit: int | None, kwargs: dict[str, Any]
) -> int | None:
    """Resolve whose quota an AI call is charged against, if anyone's.

    The explicit ``user_id`` keyword wins. Otherwise the callers that already
    carry an owner -- the private-chat study commands pass
    ``owner_user_id=...`` -- are honoured, followed by an explicit ``chat_id``
    when it is a positive Telegram user id (private chats use the user's own
    id as the chat id). A call with no attributable user is not blocked.
    """

    if explicit is not None:
        try:
            return int(explicit)
        except (TypeError, ValueError):
            return None
    for key in ("owner_user_id", "user_id", "chat_id"):
        value = kwargs.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value > 0:
            return int(value)
    return None


def _denial_result(
    fn: Callable[..., Any],
    reply: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    """Shape a quota refusal like whatever ``fn`` normally returns.

    Callers consume ``call()``'s result directly -- ``result.get("reply")``
    for dict-returning AI features, a plain string for the study assistant and
    ``(id, reply)`` for uploads -- so the refusal must keep that shape instead
    of raising. A service may override the default with a ``quota_denied``
    method (see :meth:`~src.urgency.UrgencyAnalyzer.quota_denied`), which is
    consulted first because its built object is richer than any reply: the
    urgency verdict still carries a real priority for the assistant's own
    rendering.
    """

    builder = getattr(getattr(fn, "__self__", None), "quota_denied", None)
    if callable(builder):
        return builder(reply, *args, **kwargs)

    try:
        annotation: Any = get_type_hints(fn).get("return")
    except Exception:  # noqa: BLE001 - unresolvable hints fall back to str
        annotation = None
    origin = get_origin(annotation)
    if annotation is dict or origin is dict:
        return {
            "reply": reply,
            "summary": reply,
            "sources": [],
            "uncertain": False,
            "used_ai": False,
            "ai_failed": True,
        }
    if annotation is tuple or origin is tuple:
        return (None, reply)
    if annotation is list or origin is list:
        # ``/mytasks`` and document listings iterate rows of dicts; a string
        # would blow up on ``row.get``. An empty list keeps them running.
        return []
    return reply


@dataclass
class BotServices:
    """Every Sprint 3 feature module, ready for the Telegram handler layer.

    Attributes:
        settings: Immutable runtime configuration.
        db: Shared SQLite storage (one connection, ``check_same_thread=False``).
        cache: TTL cache shared by search and ingestion so a newly stored
            message invalidates cached search results.
        search: Keyword/intent message search.
        ingestor: Telegram message ingestion with privacy and dedupe rules.
        summarizer: Announcement summarizer used by ``/today`` and the digest.
        digest: Period digest behind ``/today``, ``/week`` and ``/month``.
        groups: Group consent connector used by add/authorize/revoke flows.
        access: Admin and group-privacy gatekeeper.
        urgency: Urgency analyzer behind the urgent/important buttons.
        calls: Phone-call escalator for critical tasks.
        assistant: Private-chat decision logic for the reply keyboard.
        reminders: Deadline reminder scheduler over the ``reminders`` table.
        assignments: Assignment detection, confirmation and completion.
        study: Lecture, exam-prep and group-project study assistant.
        tasks: Ephemeral multi-task router for private free-form text.
        usage: AI usage meter recording calls and enforcing the daily quota.
        lock: Serializes blocking work submitted through :meth:`call`.
    """

    settings: Settings
    db: Database
    cache: TTLCache
    search: MessageSearch
    ingestor: MessageIngestor
    summarizer: AnnouncementSummarizer
    groups: GroupConnector
    access: AccessController
    urgency: UrgencyAnalyzer | None = None
    calls: CallEscalator | None = None
    assistant: PersonalAssistant | None = None
    reminders: ReminderScheduler | None = None
    assignments: AssignmentManager | None = None
    study: StudyAssistant | None = None
    digest: ConversationDigest | None = None
    usage: UsageMeter | None = None
    chat: ChatAssistant | None = None
    tasks: TaskManager | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    async def call(
        self,
        fn: Callable[..., Any],
        *args: Any,
        user_id: int | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run blocking ``fn(*args, **kwargs)`` in a worker thread under a lock.

        Bound methods of the AI/Twilio services (see :data:`NETWORK_CALLABLES`)
        are transparently routed to :meth:`call_net`, so existing handler code
        keeps one entry point while slow gateway calls no longer block database
        work for other chats.

        This is also the single enforcement point for the per-user daily AI
        quota. Before an AI-bound method (anything in :data:`AI_CALLABLES`,
        i.e. every hosted-model feature but not Twilio) is dispatched,
        :meth:`~src.ai_usage.UsageMeter.allow` is consulted for the requesting
        user. When the allowance is exhausted the network call is never made;
        the caller instead receives a refusal shaped like its normal result
        (see :func:`_denial_result`). Phone escalation is never gated.

        The quota is charged to ``user_id`` when given, else to an argument
        that already names one (``owner_user_id``, ``user_id`` or a positive
        ``chat_id``). A call that names no user cannot be attributed and is not
        blocked. Usage is recorded by the feature itself, never here, so an
        allowed call is not double-counted.

        The lock is acquired in a worker thread as well, so awaiting another
        coroutine never blocks the event loop while this call is in flight.
        Every module touching the shared SQLite connection should go through
        this method.

        Args:
            fn: Synchronous callable, typically a feature-module method.
            *args: Positional arguments forwarded to ``fn``.
            user_id: Optional Telegram user the AI quota is charged to.
                Callers that know the requester should pass it explicitly.
            **kwargs: Keyword arguments forwarded to ``fn``.

        Returns:
            Whatever ``fn`` returns, propagated unchanged -- or, when the daily
            AI quota is exhausted, a short refusal in that same shape.
        """

        if _is_network(fn):
            if not _is_ai(fn):
                return await self.call_net(fn, *args, **kwargs)
            subject = _charged_user_id(user_id, kwargs) if self.usage else None
            if subject is not None:
                allowed, _reason = self.usage.allow(subject)
                if not allowed:
                    logger.info(
                        "AI quota exhausted for user %s; refusing %s",
                        subject,
                        getattr(fn, "__qualname__", repr(fn)),
                    )
                    return _denial_result(fn, self.usage.limit_reply(), args, kwargs)
            with quota_subject(subject):
                return await self.call_net(fn, *args, **kwargs)

        # Acquire and release inside one worker thread so cancellation can never
        # strand the lock: a cancelled await abandons the thread, which still
        # releases the lock when ``fn`` returns. Acquiring in a separate await
        # could cancel after the lock was taken but before this ``try`` began.
        def _run_locked() -> Any:
            with self.lock:
                return fn(*args, **kwargs)

        return await asyncio.to_thread(_run_locked)

    async def call_net(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a blocking network call in a worker thread without the lock.

        The call is bounded by ``settings.ai_timeout_seconds`` (falling back to
        :data:`DEFAULT_AI_TIMEOUT_SECONDS`). On timeout the worker thread is
        abandoned rather than awaited -- ``requests`` cannot be interrupted --
        the event is logged, and ``None`` is returned so the caller degrades to
        its offline path.

        Args:
            fn: Synchronous callable performing network I/O.
            *args: Positional arguments forwarded to ``fn``.
            **kwargs: Keyword arguments forwarded to ``fn``.

        Returns:
            Whatever ``fn`` returns, or ``None`` when the timeout expired.
        """

        timeout = getattr(self.settings, "ai_timeout_seconds", None)
        try:
            seconds = float(timeout) if timeout else float(DEFAULT_AI_TIMEOUT_SECONDS)
        except (TypeError, ValueError):
            seconds = float(DEFAULT_AI_TIMEOUT_SECONDS)
        if seconds <= 0:
            seconds = float(DEFAULT_AI_TIMEOUT_SECONDS)
        label = getattr(fn, "__qualname__", repr(fn))
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, *args, **kwargs), timeout=seconds
            )
        except asyncio.TimeoutError:
            logger.warning(
                "AI/network call %s exceeded %ss; falling back", label, seconds
            )
            return None


def build_services(
    settings: Settings | None = None,
    *,
    db: Database | None = None,
    summarizer_client: Any | None = None,
    urgency_client: Any | None = None,
    call_transport: Any | None = None,
) -> BotServices:
    """Assemble :class:`BotServices` without requiring a token or network.

    Args:
        settings: Optional pre-built settings. Loaded from the environment
            when omitted; an empty ``TELEGRAM_BOT_TOKEN`` is perfectly valid.
        db: Optional storage handle. A fresh :class:`~src.config.Database` for
            ``settings.database_path`` is created (and initialized) when
            omitted, which keeps tests on ``Database(":memory:")``.
        summarizer_client: Optional pre-built AI client exposing
            ``complete(prompt) -> str``. Used by tests to stay offline; when
            omitted the summarizer decides based on ``settings.rayu_api_key``.
        urgency_client: Optional AI client for the urgency analyzer. Tests
            inject a fake so triage never reaches the network.
        call_transport: Optional callable replacing the Twilio HTTP transport.
            Tests inject a fake so no call is ever placed.

    Returns:
        A fully wired :class:`BotServices` instance. No Telegram or Rayu
        request is made by this function.
    """

    resolved = settings or load_settings()
    database = db if db is not None else Database(resolved.database_path)
    database.initialize()

    # One cache instance is shared so ingestion invalidates search results.
    cache = TTLCache(resolved.cache_ttl_seconds)
    search = MessageSearch(database, cache, resolved.cache_ttl_seconds)
    ingestor = MessageIngestor(database, cache=cache)
    usage = UsageMeter(database, resolved)
    summarizer = AnnouncementSummarizer(resolved, database, summarizer_client, usage=usage)
    digest = ConversationDigest(database, resolved, summarizer)
    groups = GroupConnector(database, resolved)
    access = AccessController(resolved, database)
    urgency = UrgencyAnalyzer(resolved, urgency_client, usage=usage)
    calls = CallEscalator(resolved, call_transport)
    assistant = PersonalAssistant(
        resolved,
        database,
        ingestor,
        search,
        urgency,
        calls,
    )
    reminders = ReminderScheduler(database, resolved)
    assignments = AssignmentManager(database, resolved, scheduler=reminders)
    study = StudyAssistant(database, resolved, client=summarizer_client, usage=usage)
    chat = ChatAssistant(database, resolved, search=search, usage=usage)
    tasks = TaskManager(max_open=resolved.task_max_open)

    return BotServices(
        settings=resolved,
        db=database,
        cache=cache,
        search=search,
        ingestor=ingestor,
        summarizer=summarizer,
        digest=digest,
        groups=groups,
        access=access,
        urgency=urgency,
        calls=calls,
        assistant=assistant,
        reminders=reminders,
        assignments=assignments,
        study=study,
        usage=usage,
        chat=chat,
        tasks=tasks,
    )
