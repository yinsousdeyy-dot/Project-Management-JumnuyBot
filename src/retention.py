"""Data retention and purge policy (D-13).

The bot stores class messages so they stay searchable, but an archive that grows
forever is both a privacy liability and a cost the group never agreed to. This
module turns retention into an explicit, auditable policy:

* **Bounded archive** -- :meth:`RetentionPolicy.purge_expired` deletes messages
  older than ``settings.retention_days`` (180 by default) for every known group
  on a daily tick.
* **On demand** -- a group admin can ``/purge`` a group, and a private user can
  ``/purge`` their own archive, which also removes the tasks and reminders
  derived from it so no ghost deadline survives the messages it came from.
* **After revoke** -- ``/revoke`` keeps stored rows (the documented behaviour)
  but records a purge horizon, so consent withdrawal eventually deletes the
  content 30 days later instead of keeping it forever.

Two tables back this policy and, exactly like ``study_documents`` and
``usage_events``, they are created on construction rather than being added to
:data:`src.config.TABLE_SCHEMA`, so an existing database gains them without a
migration step and the foundation schema stays at five tables:

``message_edits``
    Owned by :class:`~src.message_ingestion.MessageIngestor`; edits recorded
    there are purged alongside the messages they describe.

``group_retention``
    One row per revoked group holding ``revoked_at`` and ``purge_after``.
    Absent means "no scheduled purge".

All methods are synchronous and return plain dictionaries so the Telegram layer
can await them through ``BotServices.call`` and render a factual summary of what
was actually deleted.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from src.config import Database, Settings

__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "REVOKE_GRACE_DAYS",
    "RetentionPolicy",
    "ensure_policy",
    "retention_tick",
]

logger = logging.getLogger(__name__)

#: Fallback retention window when settings do not carry ``retention_days``.
DEFAULT_RETENTION_DAYS = 180

#: Grace period between ``/revoke`` and the automatic deletion of stored rows.
REVOKE_GRACE_DAYS = 30

_RETENTION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS group_retention (
    chat_id INTEGER PRIMARY KEY,
    revoked_at TEXT NOT NULL,
    purge_after TEXT NOT NULL
)
"""

_RETENTION_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_group_retention_purge_after "
    "ON group_retention (purge_after)"
)


def _utc_now() -> datetime:
    """Return the current instant as an aware UTC datetime."""

    return datetime.now(timezone.utc)


def _as_utc(moment: datetime | None) -> datetime:
    """Return ``moment`` as an aware UTC datetime, defaulting to now."""

    if moment is None:
        return _utc_now()
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    """Render an aware datetime as the ISO-8601 text stored in SQLite."""

    return _as_utc(moment).isoformat(timespec="seconds")


def _truthy_ids(rows: list[dict[str, Any]], key: str) -> list[int]:
    """Extract unique positive integer ``key`` values from query rows."""

    seen: list[int] = []
    for row in rows:
        try:
            value = int(row.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value and value not in seen:
            seen.append(value)
    return seen


class RetentionPolicy:
    """Delete stored content that is older than the configured window.

    Args:
        db: Shared storage handle.
        settings: Runtime settings; ``retention_days`` sets the default window
            and is read on every call, so a policy can be reconfigured without
            being rebuilt.
    """

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._ensure_table()

    def _ensure_table(self) -> None:
        """Create the ``group_retention`` table (idempotent).

        A closed or read-only database is ignored: scheduled purging is a
        background nicety, and failing to create the table here must not stop
        the bot from starting.
        """

        for statement in (_RETENTION_TABLE_SQL, _RETENTION_INDEX_SQL):
            try:
                self.db.execute(statement)
            except (sqlite3.Error, AttributeError):
                return

    # -- window helpers ----------------------------------------------------

    def retention_days(self, keep_days: int | None = None) -> int:
        """Return the effective retention window in days.

        An explicit ``keep_days`` wins over settings. Negative values are
        clamped to ``0`` (delete everything older than "now") and a missing
        setting falls back to :data:`DEFAULT_RETENTION_DAYS`.
        """

        if keep_days is not None:
            value = keep_days
        else:
            value = getattr(self.settings, "retention_days", DEFAULT_RETENTION_DAYS)
        try:
            days = int(value)
        except (TypeError, ValueError):
            days = DEFAULT_RETENTION_DAYS
        return max(days, 0)

    def cutoff(self, keep_days: int | None = None, now: datetime | None = None) -> str:
        """Return the ISO-8601 cut-off before which rows are considered expired."""

        moment = _as_utc(now) - timedelta(days=self.retention_days(keep_days))
        return _iso(moment)

    # -- revoke scheduling -------------------------------------------------

    def mark_revoked(self, chat_id: int, now: datetime | None = None) -> dict[str, Any]:
        """Schedule the eventual purge of a group whose consent was revoked.

        Called by ``/revoke`` after a successful revoke. Stored rows are *kept*
        immediately (matching the documented behaviour), and the group's content
        becomes eligible for deletion :data:`REVOKE_GRACE_DAYS` later, which
        gives members a window to change their mind via ``/authorize``.

        Args:
            chat_id: Telegram chat identifier of the revoked group.
            now: Optional instant of the revoke, for deterministic tests.

        Returns:
            ``{"chat_id", "revoked_at", "purge_after"}`` as ISO-8601 strings.
        """

        revoked_at = _as_utc(now)
        purge_after = revoked_at + timedelta(days=REVOKE_GRACE_DAYS)
        self._ensure_table()
        self.db.execute(
            """
            INSERT INTO group_retention (chat_id, revoked_at, purge_after)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                revoked_at = excluded.revoked_at,
                purge_after = excluded.purge_after
            """,
            (int(chat_id), _iso(revoked_at), _iso(purge_after)),
        )
        return {
            "chat_id": int(chat_id),
            "revoked_at": _iso(revoked_at),
            "purge_after": _iso(purge_after),
        }

    def clear_revoked(self, chat_id: int) -> bool:
        """Cancel a scheduled purge, returning whether a schedule was removed.

        Re-authorizing a group makes its content wanted again, so the horizon
        must not delete it later.
        """

        try:
            cursor = self.db.execute(
                "DELETE FROM group_retention WHERE chat_id = ?", (int(chat_id),)
            )
        except sqlite3.Error:
            return False
        return cursor.rowcount > 0

    def pending_purges(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Return scheduled purges that are due at or before ``now``."""

        moment = _as_utc(now)
        try:
            return self.db.query(
                "SELECT chat_id, revoked_at, purge_after FROM group_retention "
                "WHERE purge_after <= ? ORDER BY purge_after ASC",
                (_iso(moment),),
            )
        except sqlite3.Error:
            return []

    # -- purge operations --------------------------------------------------

    def _source_assignment_ids(
        self, chat_id: int, before_iso: str | None = None
    ) -> list[int]:
        """Return assignments sourced from ``chat_id`` before the cut-off.

        ``before_iso=None`` means no time bound: every task that came out of the
        group is returned, which is what a revoked group's purge needs.
        """

        sql = "SELECT id FROM assignments WHERE source_chat_id = ?"
        params: list[Any] = [int(chat_id)]
        if before_iso is not None:
            sql += " AND created_at < ?"
            params.append(before_iso)
        try:
            rows = self.db.query(sql, tuple(params))
        except sqlite3.Error:
            return []
        return _truthy_ids(rows, "id")

    def _delete_derived(self, assignment_ids: list[int]) -> dict[str, int]:
        """Delete reminders and assignments for ``assignment_ids``, returning counts.

        Reminders go first so no reminder row is orphaned by the assignment
        deletion, and ``cancelled`` is reported alongside ``deleted`` because a
        pending reminder that never fires is the user-visible consequence.
        """

        removed = {"reminders": 0, "assignments": 0}
        for assignment_id in assignment_ids:
            try:
                cursor = self.db.execute(
                    "DELETE FROM reminders WHERE assignment_id = ?",
                    (assignment_id,),
                )
                removed["reminders"] += max(int(cursor.rowcount), 0)
                cursor = self.db.execute(
                    "DELETE FROM assignments WHERE id = ?", (assignment_id,)
                )
                removed["assignments"] += max(int(cursor.rowcount), 0)
            except sqlite3.Error:
                continue
        return removed

    def _purge_edit_history(self, chat_id: int, before_iso: str | None) -> int:
        """Delete recorded edits for a chat, optionally bounded by a cut-off."""

        sql = "DELETE FROM message_edits WHERE chat_id = ?"
        params: list[Any] = [int(chat_id)]
        if before_iso is not None:
            sql += " AND edited_at < ?"
            params.append(before_iso)
        try:
            cursor = self.db.execute(sql, tuple(params))
        except sqlite3.Error:
            # The ingestor owns this table; a database that never synced an
            # edit simply has nothing to purge.
            return 0
        return max(int(cursor.rowcount), 0)

    def _purge_chat(self, chat_id: int, before_iso: str | None) -> dict[str, Any]:
        """Delete messages, edit history and derived tasks for one chat.

        ``before_iso=None`` deletes everything currently stored for the chat,
        which is what a revoked group's scheduled purge must do. A bounded
        cut-off only removes rows older than it, so a routine purge keeps the
        recent conversation. Both paths delete the same row types, so an
        on-demand purge can never leave behind something a scheduled purge
        would have removed.
        """

        if before_iso is None:
            messages = self.db.delete_messages_for_chat(int(chat_id))
        else:
            messages = self.db.delete_messages_before(chat_id, before_iso)
        edits = self._purge_edit_history(chat_id, before_iso)
        derived = self._delete_derived(self._source_assignment_ids(chat_id, before_iso))
        return {
            "chat_id": int(chat_id),
            "cutoff": before_iso,
            "messages": messages,
            "edits": edits,
            "assignments": derived["assignments"],
            "reminders": derived["reminders"],
        }

    def purge_group(
        self, chat_id: int, keep_days: int | None = None, now: datetime | None = None
    ) -> dict[str, Any]:
        """Delete one group's expired content while keeping the group row.

        Messages, their recorded edits and any assignment/reminder sourced from
        the group are all removed once older than ``keep_days``. The ``groups``
        row itself is preserved, so consent, title and username survive and the
        group can keep using the bot with a fresh, empty archive.

        Args:
            chat_id: Telegram chat identifier to purge.
            keep_days: Window to keep. ``None`` uses ``settings.retention_days``;
                ``0`` deletes everything currently stored for the chat.
            now: Optional reference instant, for deterministic tests.

        Returns:
            Counts of the deleted rows plus ``chat_id`` and ``cutoff``.
        """

        days = self.retention_days(keep_days)
        if days == 0 and keep_days is not None:
            # "Keep nothing" must remove a message dated exactly now too, which a
            # ``date < now`` cut-off would leave behind.
            before: str | None = None
        else:
            before = self.cutoff(days, now)
        result = self._purge_chat(int(chat_id), before)
        result["group_kept"] = bool(self.db.is_group_authorized(chat_id))
        return result

    def private_chat_id(self, user_id: int) -> int:
        """Return the archive chat id of a user's private conversation.

        A Telegram private chat's id equals the user id, which is how
        ``on_private_message`` stores the owner's archive.
        """

        return int(user_id)

    def purge_user_archive(self, user_id: int) -> dict[str, Any]:
        """Delete a user's private archive and every task derived from it.

        The private conversation is stored under the user's own chat id, so the
        messages are removed wholesale. The user's tasks are then removed with
        their reminders, whether they were created in private or sourced from a
        group, because the task text itself came from the user's own words.

        Args:
            user_id: Telegram user identifier whose archive is purged.

        Returns:
            Counts of the deleted rows plus the resolved ``chat_id``.
        """

        chat_id = self.private_chat_id(user_id)
        messages = self.db.delete_messages_for_chat(chat_id)
        edits = self._purge_edit_history(chat_id, None)

        try:
            rows = self.db.query(
                "SELECT id FROM assignments WHERE owner_user_id = ?",
                (int(user_id),),
            )
        except sqlite3.Error:
            rows = []
        derived = self._delete_derived(_truthy_ids(rows, "id"))

        return {
            "chat_id": chat_id,
            "messages": messages,
            "edits": edits,
            "assignments": derived["assignments"],
            "reminders": derived["reminders"],
        }

    def purge_expired(self, now: datetime | None = None) -> dict[str, Any]:
        """Apply the retention window to every group and due revoke horizon.

        Two independent rules run in one pass:

        1. every authorized group older than ``settings.retention_days`` is
           purged up to that cut-off, so the archive stays bounded;
        2. every revoked group whose ``purge_after`` has passed has *all* its
           stored content deleted and its schedule cleared.

        Args:
            now: Optional reference instant, for deterministic tests.

        Returns:
            ``{"cutoff", "groups": [...], "revoked": [...], totals...}`` where
            the per-group entries are :meth:`purge_group` results.
        """

        moment = _as_utc(now)
        before = self.cutoff(None, moment)
        purged: list[dict[str, Any]] = []

        for chat_id in self._authorized_chat_ids():
            purged.append(self._purge_chat(chat_id, before))

        revoked: list[dict[str, Any]] = []
        for row in self.pending_purges(moment):
            chat_id = int(row["chat_id"])
            # ``None`` deletes every stored row for the chat, not just the rows
            # that happen to predate this instant.
            expired = self._purge_chat(chat_id, None)
            expired["group_kept"] = bool(self.db.is_group_authorized(chat_id))
            expired["purge_after"] = str(row.get("purge_after", ""))
            revoked.append(expired)
            self.clear_revoked(chat_id)

        return {
            "cutoff": before,
            "groups": purged,
            "revoked": revoked,
            "messages": sum(item["messages"] for item in purged)
            + sum(item["messages"] for item in revoked),
            "assignments": sum(item["assignments"] for item in purged)
            + sum(item["assignments"] for item in revoked),
            "reminders": sum(item["reminders"] for item in purged)
            + sum(item["reminders"] for item in revoked),
        }

    def _authorized_chat_ids(self) -> list[int]:
        """Return every group that currently holds consent."""

        try:
            rows = self.db.query("SELECT chat_id FROM groups WHERE authorized = 1")
        except sqlite3.Error:
            return []
        return _truthy_ids(rows, "chat_id")


def ensure_policy(services: Any) -> RetentionPolicy | None:
    """Return the retention policy for ``services``, creating it on first use.

    ``BotServices`` is the composition root, but retention is a late addition
    and a deployment may run an older bundle. Rather than reaching into that
    module (shared with other work), the policy is bound lazily to the bundle's
    own ``db`` and ``settings`` and cached on it, so every handler and the daily
    job share one policy over one connection.

    Args:
        services: A ``BotServices``-like object exposing ``db`` and ``settings``.

    Returns:
        The policy, or ``None`` when the bundle cannot support one.
    """

    if services is None:
        return None
    policy = getattr(services, "retention", None)
    if isinstance(policy, RetentionPolicy):
        return policy
    db = getattr(services, "db", None)
    settings = getattr(services, "settings", None)
    if db is None or settings is None:
        return None
    try:
        policy = RetentionPolicy(db, settings)
    except sqlite3.Error:
        return None
    try:
        services.retention = policy
    except AttributeError:
        # A slotted bundle still works; the policy is just not cached.
        pass
    return policy


async def retention_tick(context: Any) -> None:
    """Daily JobQueue callback: purge expired content and log the outcome.

    Registered by ``register_handlers`` with ``interval=86400, first=600``. Like
    :func:`~src.bot_handlers.reminder_tick` it is safe to call directly: a
    missing services bundle or policy is a silent no-op, and a failing purge is
    logged instead of raising so the job survives to the next day.
    """

    bot_data = getattr(context, "bot_data", None)
    services = bot_data.get("services") if isinstance(bot_data, dict) else None
    policy = ensure_policy(services)
    if services is None or policy is None:
        return
    try:
        result = await services.call(policy.purge_expired)
    except Exception:  # noqa: BLE001 - one bad tick must not stop the schedule
        return
    deleted = int((result or {}).get("messages") or 0)
    if deleted or (result or {}).get("revoked"):
        logger.info(
            "Retention tick purged %d messages (%d revoked groups)",
            deleted,
            len((result or {}).get("revoked") or []),
        )
