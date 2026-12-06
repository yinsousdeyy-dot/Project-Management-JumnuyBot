"""AI usage metering and per-user daily quotas (D-08).

Every hosted-model call may be metered here so operators can see how much
generation the bot performs and so a single user cannot exhaust the shared
gateway budget. The module owns its own table (``usage_events``), created on
construction exactly like the ``study_documents`` table, so it can be added to
an existing database without a migration step or a schema change elsewhere.

Token counts are estimates from the character length of the prompt and the
answer (``len(text) // 4``); no tokenizer dependency is needed. Metering is
best-effort: a metering failure must never break a user-facing answer, so the
recording helpers swallow storage errors.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator

from src.config import Database, Settings

__all__ = ["DEFAULT_AI_DAILY_QUOTA", "UsageMeter", "quota_subject"]

#: Fallback daily per-user allowance when no settings object supplies one.
DEFAULT_AI_DAILY_QUOTA = 60

#: Whose quota the model call in flight is charged against. The dispatcher
#: (:meth:`src.bot_services.BotServices.call`) sets it while a gated AI call
#: runs, so a feature that records with an unknown user id still lands on the
#: requester instead of the anonymous ``0`` row. ``asyncio.to_thread`` copies
#: the context into the worker thread and every request task has its own
#: context, so concurrent chats never see each other's subject.
_QUOTA_SUBJECT: ContextVar[int | None] = ContextVar("ai_usage_quota_subject", default=None)


@contextmanager
def quota_subject(user_id: int | None) -> Iterator[None]:
    """Attribute usage recorded inside the block to ``user_id``.

    Args:
        user_id: Telegram user charged for the AI call in flight, or ``None``
            to leave attribution untouched.
    """

    if user_id is None:
        yield
        return
    token = _QUOTA_SUBJECT.set(int(user_id))
    try:
        yield
    finally:
        _QUOTA_SUBJECT.reset(token)


_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_minor INTEGER NOT NULL DEFAULT 0,
    occurred_at TEXT NOT NULL
)
"""

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_usage_events_user_day "
    "ON usage_events (user_id, occurred_at)"
)


def _utc_now() -> str:
    """Return the current instant as an ISO-8601 UTC string."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_utc(moment: datetime | None) -> datetime:
    """Return ``moment`` as an aware UTC datetime, defaulting to now."""

    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


class UsageMeter:
    """Record hosted-model usage and enforce a daily per-user quota.

    Args:
        db: Shared storage handle. The ``usage_events`` table and its index are
            created (idempotently) in the constructor.
        settings: Optional runtime settings supplying
            ``ai_daily_quota_per_user``. A value of ``0`` (or any negative
            number, or an explicit ``None``) disables the cap -- that is,
            unlimited -- while omitting ``settings`` entirely falls back to
            :data:`DEFAULT_AI_DAILY_QUOTA`.

    A ``UsageMeter`` performs no I/O beyond its own table creation, so building
    :class:`~src.bot_services.BotServices` stays network-free.
    """

    def __init__(self, db: Database, settings: Settings | None = None) -> None:
        self.db = db
        self.settings = settings
        if settings is None:
            self.quota = DEFAULT_AI_DAILY_QUOTA
        else:
            configured = getattr(
                settings, "ai_daily_quota_per_user", DEFAULT_AI_DAILY_QUOTA
            )
            if configured is None:
                # An explicit ``None`` is the documented way to disable the cap.
                configured = 0
            try:
                self.quota = int(configured)
            except (TypeError, ValueError):  # pragma: no cover - load_settings coerces
                self.quota = DEFAULT_AI_DAILY_QUOTA
        self.db.execute(_TABLE_SQL)
        self.db.execute(_INDEX_SQL)

    # -- recording ---------------------------------------------------------

    def record(
        self,
        user_id: int,
        group_id: int,
        kind: str,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_minor: int = 0,
        model: str = "",
        *,
        occurred_at: str | None = None,
    ) -> int:
        """Append one usage event and return its row identifier.

        Args:
            user_id: Telegram user the generation is attributed to. ``0`` when
                the calling layer has no user context (for example the
                summarizer, which only sees stored messages). A falsy value is
                upgraded to the subject of the AI dispatch in flight, so a
                gated call is always charged to its requester.
            group_id: Telegram chat the generation served, ``0`` when unknown.
            kind: Feature label such as ``"announcement_summary"``.
            tokens_in: Estimated prompt tokens.
            tokens_out: Estimated completion tokens.
            cost_minor: Provider cost in minor currency units, when known.
            model: Model identifier, when known.
            occurred_at: Optional ISO-8601 override, mainly for tests.

        Returns:
            The new ``usage_events.id`` (``0`` when the insert failed).
        """

        try:
            cursor = self.db.execute(
                """
                INSERT INTO usage_events
                    (user_id, group_id, kind, model, tokens_in, tokens_out,
                     cost_minor, occurred_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id or _QUOTA_SUBJECT.get() or 0),
                    int(group_id or 0),
                    str(kind or ""),
                    str(model or ""),
                    int(tokens_in or 0),
                    int(tokens_out or 0),
                    int(cost_minor or 0),
                    occurred_at or _utc_now(),
                ),
            )
        except Exception:  # noqa: BLE001 - metering must never break a feature
            return 0
        return int(cursor.lastrowid or 0)

    # -- reading -----------------------------------------------------------

    def daily_count(self, user_id: int, day_iso: str) -> int:
        """Return how many events ``user_id`` produced on ``day_iso``'s date.

        Args:
            user_id: Telegram user identifier.
            day_iso: ``YYYY-MM-DD`` date; a full ISO timestamp is truncated to
                its date part.
        """

        day = str(day_iso or "")[:10]
        if not day:
            return 0
        try:
            rows = self.db.query(
                "SELECT COUNT(*) AS total FROM usage_events "
                "WHERE user_id = ? AND substr(occurred_at, 1, 10) = ?",
                (int(user_id), day),
            )
        except Exception:  # noqa: BLE001 - a missing table means "no usage"
            return 0
        return int(rows[0]["total"]) if rows else 0

    def allow(
        self, user_id: int, now: datetime | None = None
    ) -> tuple[bool, str]:
        """Return whether ``user_id`` may make another AI request today.

        Only events whose ``occurred_at`` date (UTC) equals today's UTC date
        are counted, so the allowance resets at midnight UTC. This method is a
        pure read: it never records an allowed or a denied attempt, because
        recording is owned by the feature that actually calls the model.

        Args:
            user_id: Telegram user identifier.
            now: Optional reference instant; defaults to the current UTC time.

        Returns:
            ``(True, "")`` while the daily allowance has room, otherwise
            ``(False, reason)`` with a user-facing, secret-free reason. A
            quota of ``0``, a negative quota, or an explicit ``None`` means
            unlimited and always allows.
        """

        if self.quota <= 0:
            return True, ""
        day = _as_utc(now).date().isoformat()
        used = self.daily_count(user_id, day)
        if used < self.quota:
            return True, ""
        return False, self._limit_reason()

    def limit_reply(self) -> str:
        """Return the user-facing reply for an exhausted daily allowance.

        The text names the cap, says when the allowance resets, and points at
        ``/subscribe`` so a heavy user can raise it. It never contains
        credentials or another user's data.
        """

        return (
            f"You've used today's AI limit ({self.quota}). "
            "Try again after midnight UTC, or /subscribe for a higher plan."
        )

    def _limit_reason(self) -> str:
        """Return the ``allow`` denial reason (kept for older callers)."""

        return (
            f"Daily AI limit reached ({self.quota} requests per day). "
            "Please try again tomorrow."
        )

    # -- introspection -----------------------------------------------------

    def events(self, user_id: int, day_iso: str) -> list[dict[str, Any]]:
        """Return the recorded events of ``user_id`` on one date."""

        day = str(day_iso or "")[:10]
        if not day:
            return []
        return self.db.query(
            "SELECT * FROM usage_events "
            "WHERE user_id = ? AND substr(occurred_at, 1, 10) = ? "
            "ORDER BY id ASC",
            (int(user_id), day),
        )
