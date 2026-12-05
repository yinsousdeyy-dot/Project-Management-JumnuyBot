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
from typing import Any

from src.access_control import AccessController
from src.ai_usage import UsageMeter
from src.announcement_summary import AnnouncementSummarizer
from src.assignment_manager import AssignmentManager, ReminderScheduler
from src.call_escalation import CallEscalator
from src.config import Database, Settings, load_settings
from src.conversation_digest import ConversationDigest
from src.group_connector import GroupConnector
from src.message_ingestion import MessageIngestor
from src.message_search import MessageSearch, TTLCache
from src.personal_assistant import PersonalAssistant
from src.study_assistant import StudyAssistant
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
    }
)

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
    lock: threading.Lock = field(default_factory=threading.Lock)

    async def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run blocking ``fn(*args, **kwargs)`` in a worker thread under a lock.

        Bound methods of the AI/Twilio services (see :data:`NETWORK_CALLABLES`)
        are transparently routed to :meth:`call_net`, so existing handler code
        keeps one entry point while slow gateway calls no longer block database
        work for other chats.

        The lock is acquired in a worker thread as well, so awaiting another
        coroutine never blocks the event loop while this call is in flight.
        Every module touching the shared SQLite connection should go through
        this method.

        Args:
            fn: Synchronous callable, typically a feature-module method.
            *args: Positional arguments forwarded to ``fn``.
            **kwargs: Keyword arguments forwarded to ``fn``.

        Returns:
            Whatever ``fn`` returns, propagated unchanged.
        """

        if _is_network(fn):
            return await self.call_net(fn, *args, **kwargs)

        await asyncio.to_thread(self.lock.acquire)
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        finally:
            self.lock.release()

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
    )
