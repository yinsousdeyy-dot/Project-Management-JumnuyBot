"""Payment, subscription, entitlement and double-entry ledger core (SCRUM-47).

This module is the offline heart of JumnuyBot's billing: plans, subscriptions,
entitlements, provider webhooks and an append-only ledger. It is written for
Cambodian payment reality -- prices are quoted in US dollars *and* Cambodian
riel, local students pay by ABA PayWay / KHQR, and a semester is a first-class
billing period next to a month.

Three invariants hold everywhere:

* **No network.** :meth:`BillingEngine.checkout_url` renders a deterministic
  hosted-checkout URL; it never contacts ABA, KHQR or any other provider.
* **Append-only ledger.** :class:`BillingEngine` exposes no method that updates
  or deletes a ``ledger_entries`` row. Corrections are new, reversing entries.
* **Idempotent webhooks.** ``provider_events`` has a ``UNIQUE(provider,
  event_id)`` constraint, so replaying a provider event is a no-op.
* **Balanced books.** Every ``txn_id`` has ``sum(debit) == sum(credit)`` per
  currency. Money moves as *cash* debit / *deferred revenue* credit and is
  reversed by mirror-image rows.

All money is stored as integer minor units: cents for ``USD`` and riel for
``KHR`` (the riel has no commonly used subunit).
"""

from __future__ import annotations

import calendar
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator
from urllib.parse import quote

from src.config import Database, Settings

logger = logging.getLogger(__name__)

__all__ = [
    "BillingEngine",
    "CHECKOUT_BASE_URL",
    "CHECKOUT_PROVIDER",
    "MERCHANT_ID",
    "PLAN_CODES",
    "PLAN_FEATURES",
    "PLAN_SEEDS",
    "SUPPORTED_CURRENCIES",
]

#: Hosted checkout endpoint used by the mock KHQR / ABA PayWay flow.
CHECKOUT_BASE_URL = "https://pay.aba-payway.com/purchase"

#: Merchant identifier embedded in the checkout URL (never a real credential).
MERCHANT_ID = "jumnuybot"

#: ``provider_events.provider`` used for locally created checkout sessions.
#: It is deliberately distinct from real webhook providers (``aba_payway``) so
#: a checkout key can never be mistaken for a provider event id.
CHECKOUT_PROVIDER = "mock-khqr"

#: Currencies the ledger keeps separate.
SUPPORTED_CURRENCIES: frozenset[str] = frozenset({"USD", "KHR"})

#: Feature limits granted by each plan. ``-1`` means unlimited.
PLAN_FEATURES: dict[str, dict[str, int]] = {
    "FREE": {
        "ai_questions_per_day": 10,
        "summaries_per_day": 3,
        "search_results": 50,
        "study_documents": 3,
        "group_seats": 0,
        "storage_days": 30,
    },
    "PRO_STUDENT": {
        "ai_questions_per_day": 300,
        "summaries_per_day": 100,
        "search_results": 1000,
        "study_documents": 50,
        "group_seats": 0,
        "storage_days": 365,
    },
    "GROUP_PLUS": {
        "ai_questions_per_day": 500,
        "summaries_per_day": 300,
        "search_results": 5000,
        "study_documents": 200,
        "group_seats": 200,
        "storage_days": 730,
    },
    "UNIVERSITY": {
        "ai_questions_per_day": -1,
        "summaries_per_day": -1,
        "search_results": -1,
        "study_documents": -1,
        "group_seats": 5000,
        "storage_days": 3650,
    },
}

#: The four plans sold in the pilot, seeded once per database.
#:
#: ``price_usd_cents`` / ``price_khr`` are the prices for the plan's own
#: ``period``. Semester alternatives live in ``included_json`` so one plan keeps
#: one row while still offering the cheaper per-semester price Cambodian
#: students actually pay.
PLAN_SEEDS: tuple[dict[str, Any], ...] = (
    {
        "code": "FREE",
        "name": "Free",
        "price_usd_cents": 0,
        "price_khr": 0,
        "period": "month",
        "included": {"custom": False, "per": "student"},
    },
    {
        "code": "PRO_STUDENT",
        "name": "Pro Student",
        "price_usd_cents": 199,
        "price_khr": 8000,
        "period": "month",
        "included": {
            "custom": False,
            "per": "student",
            "semester_price_usd_cents": 1499,
            "semester_price_khr": 60000,
        },
    },
    {
        "code": "GROUP_PLUS",
        "name": "Group Plus",
        "price_usd_cents": 499,
        "price_khr": 20000,
        "period": "month",
        "included": {
            "custom": False,
            "per": "group",
            "semester_price_usd_cents": 1500,
        },
    },
    {
        "code": "UNIVERSITY",
        "name": "University",
        "price_usd_cents": 25000,
        "price_khr": 0,
        "period": "year",
        "included": {"custom": True, "per": "institution", "min_usd_cents": 25000},
    },
)

#: Plan codes in display order.
PLAN_CODES: tuple[str, ...] = tuple(seed["code"] for seed in PLAN_SEEDS)

#: Ledger accounts touched by this module.
ACCOUNT_CASH = "cash"
ACCOUNT_DEFERRED_REVENUE = "deferred_revenue"

#: Subscription states. ``active`` and ``trial`` grant the plan's features.
STATUS_ACTIVE = "active"
STATUS_TRIAL = "trial"
STATUS_PAST_DUE = "past_due"
STATUS_REFUNDED = "refunded"
STATUS_EXPIRED = "expired"
STATUS_SUPERSEDED = "superseded"

#: States that may still transition to ``past_due`` (a refund is terminal).
_LIVE_STATUSES = frozenset({STATUS_ACTIVE, STATUS_TRIAL, STATUS_PAST_DUE})

#: Scope aliases accepted from callers and webhook payloads.
_SCOPE_ALIASES: dict[str, str] = {
    "user": "user",
    "student": "user",
    "private": "user",
    "group": "group",
    "chat": "group",
    "supergroup": "group",
    "org": "org",
    "orga": "org",
    "institution": "org",
    "university": "org",
}

#: Period aliases, normalised to the three periods JumnuyBot sells.
_PERIOD_ALIASES: dict[str, str] = {
    "month": "month",
    "monthly": "month",
    "mo": "month",
    "semester": "semester",
    "term": "semester",
    "sem": "semester",
    "year": "year",
    "yearly": "year",
    "annual": "year",
    "annually": "year",
}

#: Currency aliases.
_CURRENCY_ALIASES: dict[str, str] = {
    "USD": "USD",
    "US$": "USD",
    "$": "USD",
    "DOLLAR": "USD",
    "DOLLARS": "USD",
    "KHR": "KHR",
    "RIEL": "KHR",
    "៛": "KHR",
}

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS plans (
        code TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        price_usd_cents INTEGER NOT NULL DEFAULT 0,
        price_khr INTEGER NOT NULL DEFAULT 0,
        period TEXT NOT NULL DEFAULT 'month',
        included_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subscriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope_type TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        plan_code TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        trial_end TEXT NOT NULL DEFAULT '',
        current_period_end TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        txn_id TEXT NOT NULL,
        account TEXT NOT NULL,
        debit_minor INTEGER NOT NULL DEFAULT 0,
        credit_minor INTEGER NOT NULL DEFAULT 0,
        currency TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        ref TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS provider_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL,
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'webhook',
        payload_json TEXT NOT NULL DEFAULT '{}',
        received_at TEXT NOT NULL,
        processed_at TEXT NOT NULL DEFAULT '',
        UNIQUE (provider, event_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS entitlements (
        scope_type TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        feature TEXT NOT NULL,
        limit_value INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (scope_type, scope_id, feature)
    )
    """,
)

_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_subscriptions_scope "
    "ON subscriptions (scope_type, scope_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_txn ON ledger_entries (txn_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_ref ON ledger_entries (ref)",
    "CREATE INDEX IF NOT EXISTS idx_entitlements_scope "
    "ON entitlements (scope_type, scope_id)",
)


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    """Return the current instant as an aware UTC datetime."""

    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    """Return ``moment`` as a second-precision ISO-8601 UTC string."""

    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_moment(value: Any) -> datetime | None:
    """Parse an ISO-8601 value into an aware UTC datetime, or ``None``."""

    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _days_in_month(year: int, month: int) -> int:
    """Return the number of days in ``year``/``month``."""

    return calendar.monthrange(year, month)[1]


def _add_months(moment: datetime, months: int) -> datetime:
    """Return ``moment`` shifted by ``months``, clamping the day if needed."""

    index = moment.month - 1 + months
    year = moment.year + index // 12
    month = index % 12 + 1
    day = min(moment.day, _days_in_month(year, month))
    return moment.replace(year=year, month=month, day=day)


def _add_period(moment: datetime, period: str) -> datetime | None:
    """Return ``moment`` advanced by one billing ``period``."""

    if period == "month":
        return _add_months(moment, 1)
    if period == "semester":
        return _add_months(moment, 6)
    if period == "year":
        return _add_months(moment, 12)
    return None


def _normalize_period(value: Any) -> str | None:
    """Return the canonical period name for ``value``, or ``None``."""

    return _PERIOD_ALIASES.get(str(value or "").strip().lower())


def _normalize_currency(value: Any) -> str | None:
    """Return the canonical currency code for ``value``, or ``None``."""

    return _CURRENCY_ALIASES.get(str(value or "").strip().upper())


def _normalize_plan_code(value: Any) -> str:
    """Return a plan code in the canonical ``UPPER_SNAKE`` shape."""

    text = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    return text


def _normalize_scope(scope_type: Any, scope_id: Any) -> tuple[str, str] | None:
    """Return a ``(type, id)`` scope pair, or ``None`` when invalid."""

    kind = _SCOPE_ALIASES.get(str(scope_type or "").strip().lower())
    if kind is None:
        return None
    if scope_id is None:
        return None
    text = str(scope_id).strip()
    if not text:
        return None
    return kind, text


def _as_minor(value: Any) -> int | None:
    """Return ``value`` as a non-negative integer minor amount, or ``None``.

    Money is integer minor units only: ``1.99`` is not $1.99 and must never be
    guessed at, so floats and dotted strings are rejected rather than rounded.
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return None
        return int(text)
    return None


def _as_limit(value: Any) -> int:
    """Return an entitlement limit as an integer (-1 stays unlimited)."""

    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _scope_id_out(value: Any) -> Any:
    """Return a stored scope id as an int when it is a plain integer."""

    text = str(value)
    try:
        return int(text)
    except (TypeError, ValueError):
        return text


def _decode_json(text: Any) -> dict[str, Any]:
    """Decode a stored JSON object, returning ``{}`` for anything else."""

    if not text:
        return {}
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _dump_json(value: Any) -> str:
    """Serialise ``value`` deterministically for storage."""

    return json.dumps(value, sort_keys=True, default=str)


def _plan_price(plan: dict[str, Any], currency: str, period: str) -> int | None:
    """Return the seeded price of ``plan`` in ``currency`` for ``period``.

    ``None`` means the plan has no published price for that combination and
    the caller must supply an explicit amount.
    """

    included = plan.get("included") or {}
    plan_period = str(plan.get("period") or "month")
    if currency == "USD":
        if period == plan_period:
            return int(plan.get("price_usd_cents") or 0)
        if period == "semester":
            value = included.get("semester_price_usd_cents")
            return int(value) if value is not None else None
        return None
    if currency == "KHR":
        if period == plan_period:
            value = int(plan.get("price_khr") or 0)
            return value if value > 0 else None
        if period == "semester":
            value = included.get("semester_price_khr")
            return int(value) if value is not None else None
        return None
    return None


class BillingEngine:
    """Plans, subscriptions, entitlements, webhooks and the ledger.

    Args:
        db: Shared SQLite storage. The five billing tables are created lazily
            here (``CREATE TABLE IF NOT EXISTS``) and never join
            :data:`src.config.TABLE_SCHEMA`, so the schema snapshot tests keep
            describing exactly the core tables.
        settings: Runtime settings. Only the bot username is read, and only to
            label prices; no secret or network call is involved.

    The engine is safe to construct more than once against the same database:
    schema creation and plan seeding are idempotent.
    """

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._ensure_schema()
        self._seed_plans()

    # -- schema and seeding ------------------------------------------------

    def _ensure_schema(self) -> None:
        """Create the billing tables and indexes (idempotent)."""

        connection = self.db.connection
        for statement in (*_SCHEMA, *_INDEXES):
            connection.execute(statement)
        connection.commit()

    def _seed_plans(self) -> None:
        """Insert the four pilot plans without overwriting operator edits."""

        connection = self.db.connection
        for seed in PLAN_SEEDS:
            connection.execute(
                """
                INSERT OR IGNORE INTO plans
                    (code, name, price_usd_cents, price_khr, period, included_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    seed["code"],
                    seed["name"],
                    int(seed["price_usd_cents"]),
                    int(seed["price_khr"]),
                    seed["period"],
                    _dump_json(seed["included"]),
                ),
            )
        connection.commit()

    # -- transaction helper ------------------------------------------------

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a block as one SQLite transaction, rolling back on error."""

        connection = self.db.connection
        try:
            yield connection
        except Exception:
            connection.rollback()
            raise
        else:
            connection.commit()

    # -- plans -------------------------------------------------------------

    def plan(self, code: Any) -> dict[str, Any] | None:
        """Return one plan with its decoded ``included`` mapping, or ``None``."""

        normalized = _normalize_plan_code(code)
        if not normalized:
            return None
        rows = self.db.query("SELECT * FROM plans WHERE code = ?", (normalized,))
        return self._plan_row(rows[0]) if rows else None

    def plans(self) -> list[dict[str, Any]]:
        """Return every plan in the stable order of :data:`PLAN_CODES`."""

        order = {code: index for index, code in enumerate(PLAN_CODES)}
        rows = [self._plan_row(row) for row in self.db.query("SELECT * FROM plans")]
        rows.sort(key=lambda row: (order.get(row["code"], len(order)), row["code"]))
        return rows

    @staticmethod
    def _plan_row(row: dict[str, Any]) -> dict[str, Any]:
        """Return a plan row with ``included_json`` decoded into ``included``."""

        plan = dict(row)
        plan["included"] = _decode_json(plan.pop("included_json", ""))
        return plan

    # -- checkout ----------------------------------------------------------

    def checkout_url(
        self,
        scope_type: Any,
        scope_id: Any,
        plan_code: Any,
        idempotency_key: Any,
    ) -> str:
        """Return a deterministic mock KHQR / ABA PayWay checkout URL.

        The URL is derived only from its inputs, so retrying the same
        ``idempotency_key`` returns the identical string. A ``provider_events``
        row of kind ``checkout_created`` records the session, which is what
        makes the retry idempotent.

        Args:
            scope_type: ``user``, ``group`` or ``org`` (aliases accepted).
            scope_id: Telegram user id or chat id.
            plan_code: One of :data:`PLAN_CODES`.
            idempotency_key: Caller-chosen key that identifies one checkout.

        Returns:
            The checkout URL, or ``""`` when the plan is unknown, the scope is
            invalid or the plan needs no payment (``FREE``).
        """

        scope = _normalize_scope(scope_type, scope_id)
        plan = self.plan(plan_code)
        key = str(idempotency_key or "").strip()
        if scope is None or plan is None or not key:
            return ""
        if plan["code"] == "FREE":
            return ""

        stored = self._checkout_event(key)
        if stored:
            return stored

        scope_kind, scope_text = scope
        price = int(plan.get("price_usd_cents") or 0)
        url = (
            f"{CHECKOUT_BASE_URL}"
            f"?merchant={quote(MERCHANT_ID)}"
            f"&plan={quote(plan['code'])}"
            f"&scope={quote(f'{scope_kind}:{scope_text}')}"
            f"&amount={price}"
            f"&currency=USD"
            f"&ref={quote(key)}"
        )
        self._record_event(
            CHECKOUT_PROVIDER,
            key,
            {
                "kind": "checkout_created",
                "url": url,
                "scope_type": scope_kind,
                "scope_id": scope_text,
                "plan_code": plan["code"],
            },
            kind="checkout_created",
        )
        # A racing caller may have stored the same key; the URL is identical.
        return self._checkout_event(key) or url

    def _checkout_event(self, key: str) -> str:
        """Return the stored checkout URL for ``key``, or ``""``."""

        rows = self.db.query(
            "SELECT payload_json FROM provider_events "
            "WHERE provider = ? AND event_id = ? AND kind = 'checkout_created'",
            (CHECKOUT_PROVIDER, key),
        )
        if not rows:
            return ""
        return str(_decode_json(rows[0]["payload_json"]).get("url") or "")

    # -- provider events ---------------------------------------------------

    def _record_event(
        self,
        provider: str,
        event_id: str,
        payload: dict[str, Any],
        *,
        kind: str = "webhook",
    ) -> bool:
        """Store ``(provider, event_id)``; return ``False`` when already seen."""

        try:
            with self._transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO provider_events
                        (provider, event_id, kind, payload_json, received_at, processed_at)
                    VALUES (?, ?, ?, ?, ?, '')
                    """,
                    (provider, event_id, kind, _dump_json(payload), _iso(_utcnow())),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def _mark_processed(self, provider: str, event_id: str) -> None:
        """Stamp ``processed_at`` on a stored provider event."""

        self.db.execute(
            "UPDATE provider_events SET processed_at = ? "
            "WHERE provider = ? AND event_id = ?",
            (_iso(_utcnow()), provider, event_id),
        )

    def _forget_event(self, provider: str, event_id: str) -> None:
        """Drop an unprocessed event so a corrected retry can succeed."""

        self.db.execute(
            "DELETE FROM provider_events WHERE provider = ? AND event_id = ? "
            "AND processed_at = ''",
            (provider, event_id),
        )

    # -- webhooks ----------------------------------------------------------

    def handle_webhook(
        self,
        provider: Any,
        event_id: Any,
        payload: Any,
        signature_valid: Any,
    ) -> dict[str, Any]:
        """Apply one provider event, idempotently and without ever raising.

        Args:
            provider: Provider name, e.g. ``"aba_payway"``.
            event_id: Provider-side unique event id (the replay key).
            payload: Decoded JSON object describing the event.
            signature_valid: Result of the caller's signature check. A falsy
                value is refused before any row is written.

        Returns:
            A result dictionary. ``{"ok": False, "error": ...}`` describes a
            refused or malformed event; ``{"duplicate": True}`` marks a replay.
        """

        result: dict[str, Any] = {"ok": False, "duplicate": False}
        try:
            if not signature_valid:
                result["error"] = "invalid_signature"
                return result
            provider_name = str(provider or "").strip()
            key = str(event_id or "").strip()
            result["provider"] = provider_name
            result["event_id"] = key
            if not provider_name or not key:
                result["error"] = "missing_event_id"
                return result
            if not isinstance(payload, dict):
                result["error"] = "invalid_payload"
                return result

            if not self._record_event(provider_name, key, payload):
                result.update({"ok": True, "duplicate": True})
                return result

            outcome = self._apply_event(provider_name, key, payload)
            if outcome.get("ok"):
                self._mark_processed(provider_name, key)
            else:
                # Nothing was applied, so let a corrected retry be processed.
                self._forget_event(provider_name, key)
            result.update(outcome)
            result["duplicate"] = bool(outcome.get("duplicate", False))
            return result
        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.warning("Billing webhook failed: %s", exc.__class__.__name__)
            result["ok"] = False
            result["error"] = "processing_failed"
            return result

    def _apply_event(
        self, provider: str, event_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Dispatch one stored event to its handler."""

        kind = str(payload.get("type") or payload.get("event") or "").strip().lower()
        kind = kind.replace("_", ".")
        if kind in {"payment.succeeded", "payment.success", "payment.paid"}:
            return self._on_payment_succeeded(event_id, payload)
        if kind in {"payment.failed", "payment.failure", "payment.declined"}:
            return self._on_payment_failed(payload)
        if kind in {"refund", "payment.refunded", "refund.succeeded"}:
            return self._on_refund(payload)
        return {"ok": False, "error": "unsupported_event", "type": kind}

    def _on_payment_succeeded(
        self, event_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Book revenue, activate the plan and grant its entitlements."""

        scope = _normalize_scope(payload.get("scope_type"), payload.get("scope_id"))
        if scope is None:
            return {"ok": False, "error": "invalid_scope"}
        plan = self.plan(payload.get("plan_code"))
        if plan is None:
            return {"ok": False, "error": "unknown_plan"}
        currency = _normalize_currency(payload.get("currency"))
        if currency is None:
            return {"ok": False, "error": "invalid_currency"}
        period = _normalize_period(payload.get("period") or plan["period"])
        if period is None:
            return {"ok": False, "error": "invalid_period"}

        raw_amount = payload.get("amount_minor")
        if raw_amount is None:
            # The provider may omit the amount on a recurring charge, so the
            # published price is the invoice amount.
            amount = _plan_price(plan, currency, period)
        else:
            amount = _as_minor(raw_amount)
            if amount is None:
                # A present-but-unparsable amount is a malformed event, not an
                # invitation to guess: ``1.99`` is not 199 cents.
                return {"ok": False, "error": "invalid_amount"}
        if amount is None:
            return {"ok": False, "error": "missing_amount"}
        if amount == 0:
            # A zero-value event is a no-op, not a sale: the free plan needs no
            # payment and a zero receipt would credit deferred revenue for $0.
            return {
                "ok": False,
                "error": "nonzero_amount_required",
                "plan_code": plan["code"],
            }

        ref = str(payload.get("ref") or payload.get("invoice_ref") or event_id).strip()
        txn_id = str(payload.get("txn_id") or f"txn:{ref}").strip()
        if self._txn_exists(txn_id):
            # A provider retry with a fresh event id but the same reference
            # must never book the revenue twice.
            return {
                "ok": True,
                "duplicate": True,
                "txn_id": txn_id,
                "ref": ref,
                "subscription": self.subscription(*scope),
            }

        occurred = _parse_moment(payload.get("occurred_at")) or _utcnow()
        scope_kind, scope_text = scope
        plan_code = plan["code"]

        with self._transaction() as connection:
            self._append_entry(
                connection,
                txn_id=txn_id,
                account=ACCOUNT_CASH,
                debit_minor=amount,
                credit_minor=0,
                currency=currency,
                occurred_at=_iso(occurred),
                ref=ref,
            )
            self._append_entry(
                connection,
                txn_id=txn_id,
                account=ACCOUNT_DEFERRED_REVENUE,
                debit_minor=0,
                credit_minor=amount,
                currency=currency,
                occurred_at=_iso(occurred),
                ref=ref,
            )
            self._activate(
                connection,
                scope_kind,
                scope_text,
                plan_code,
                period,
                ref,
                occurred,
                status=STATUS_ACTIVE,
            )
            self._apply_entitlements(
                connection,
                scope_kind,
                scope_text,
                plan_code,
                source=f"plan:{plan_code}",
                now=occurred,
            )

        return {
            "ok": True,
            "type": "payment.succeeded",
            "txn_id": txn_id,
            "ref": ref,
            "amount_minor": amount,
            "currency": currency,
            "period": period,
            "plan_code": plan_code,
            "subscription": self.subscription(scope_kind, scope_text),
            "entitlement": self.entitlement(scope_kind, scope_text),
        }

    def _on_payment_failed(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Mark the scope's live subscription ``past_due`` (grace starts now)."""

        scope = _normalize_scope(payload.get("scope_type"), payload.get("scope_id"))
        if scope is None:
            return {"ok": False, "error": "invalid_scope"}
        occurred = _parse_moment(payload.get("occurred_at")) or _utcnow()
        scope_kind, scope_text = scope

        current = self._current_row(scope_kind, scope_text)
        if current is None:
            return {
                "ok": True,
                "type": "payment.failed",
                "status": STATUS_PAST_DUE,
                "note": "no_subscription",
                "subscription": None,
            }
        if current["status"] in _LIVE_STATUSES:
            self.db.execute(
                "UPDATE subscriptions SET status = ?, updated_at = ? WHERE id = ?",
                (STATUS_PAST_DUE, _iso(occurred), int(current["id"])),
            )
        return {
            "ok": True,
            "type": "payment.failed",
            "status": STATUS_PAST_DUE,
            "ref": str(payload.get("ref") or "").strip(),
            "subscription": self.subscription(scope_kind, scope_text),
        }

    def _on_refund(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Append mirror-image entries and mark the subscription refunded."""

        scope = _normalize_scope(payload.get("scope_type"), payload.get("scope_id"))
        if scope is None:
            return {"ok": False, "error": "invalid_scope"}
        ref = str(
            payload.get("ref")
            or payload.get("original_ref")
            or payload.get("invoice_ref")
            or ""
        ).strip()
        if not ref:
            return {"ok": False, "error": "missing_ref"}

        originals = [
            entry
            for entry in self.ledger_for(ref)
            if not str(entry["txn_id"]).startswith("refund:")
        ]
        if not originals:
            return {"ok": False, "error": "unknown_ref"}

        txn_id = str(payload.get("txn_id") or f"refund:{ref}").strip()
        if self._txn_exists(txn_id):
            return {
                "ok": True,
                "duplicate": True,
                "txn_id": txn_id,
                "ref": ref,
                "subscription": self.subscription(*scope),
            }
        if self._refund_exists(ref):
            # The money for this reference was already given back. A second
            # reversal under a new txn_id would refund the same sale twice, so
            # it is reported as a duplicate instead of booking mirror entries.
            return {
                "ok": True,
                "duplicate": True,
                "txn_id": f"refund:{ref}",
                "ref": ref,
                "subscription": self.subscription(*scope),
            }

        occurred = _parse_moment(payload.get("occurred_at")) or _utcnow()
        scope_kind, scope_text = scope

        with self._transaction() as connection:
            for entry in originals:
                self._append_entry(
                    connection,
                    txn_id=txn_id,
                    account=str(entry["account"]),
                    debit_minor=_as_limit(entry["credit_minor"]),
                    credit_minor=_as_limit(entry["debit_minor"]),
                    currency=str(entry["currency"]),
                    occurred_at=_iso(occurred),
                    ref=ref,
                )
            current = self._current_row(scope_kind, scope_text)
            if current is not None and current["status"] != STATUS_REFUNDED:
                connection.execute(
                    "UPDATE subscriptions SET status = ?, updated_at = ? WHERE id = ?",
                    (STATUS_REFUNDED, _iso(occurred), int(current["id"])),
                )
            # Money was given back, so the paid features go with it. Only the
            # entitlement rows change: no message, task or note is touched.
            self._apply_entitlements(
                connection,
                scope_kind,
                scope_text,
                "FREE",
                source="refund",
                now=occurred,
            )

        return {
            "ok": True,
            "type": "refund",
            "txn_id": txn_id,
            "ref": ref,
            "reversed_entries": len(originals),
            "subscription": self.subscription(scope_kind, scope_text),
        }

    # -- ledger ------------------------------------------------------------

    def _append_entry(
        self,
        connection: sqlite3.Connection,
        *,
        txn_id: str,
        account: str,
        debit_minor: int,
        credit_minor: int,
        currency: str,
        occurred_at: str,
        ref: str,
    ) -> None:
        """Append one ledger row. There is deliberately no update twin."""

        connection.execute(
            """
            INSERT INTO ledger_entries
                (txn_id, account, debit_minor, credit_minor, currency,
                 occurred_at, ref, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                txn_id,
                account,
                int(debit_minor),
                int(credit_minor),
                currency,
                occurred_at,
                ref,
                _iso(_utcnow()),
            ),
        )

    def ledger_for(self, ref: Any) -> list[dict[str, Any]]:
        """Return every ledger entry for business reference ``ref``."""

        text = str(ref or "").strip()
        if not text:
            return []
        return self.db.query(
            "SELECT * FROM ledger_entries WHERE ref = ? ORDER BY id",
            (text,),
        )

    def ledger_txn(self, txn_id: Any) -> list[dict[str, Any]]:
        """Return every ledger entry of one journal ``txn_id``."""

        text = str(txn_id or "").strip()
        if not text:
            return []
        return self.db.query(
            "SELECT * FROM ledger_entries WHERE txn_id = ? ORDER BY id",
            (text,),
        )

    def txn_ids(self) -> list[str]:
        """Return every distinct ``txn_id`` in the ledger, in insertion order."""

        rows = self.db.query(
            "SELECT txn_id, MIN(id) AS first_id FROM ledger_entries "
            "GROUP BY txn_id ORDER BY first_id"
        )
        return [str(row["txn_id"]) for row in rows]

    def _txn_exists(self, txn_id: str) -> bool:
        """Return whether the journal ``txn_id`` already has entries."""

        rows = self.db.query(
            "SELECT 1 FROM ledger_entries WHERE txn_id = ? LIMIT 1", (txn_id,)
        )
        return bool(rows)

    def _refund_exists(self, ref: str) -> bool:
        """Return whether ``ref`` has already been reversed at all."""

        rows = self.db.query(
            "SELECT 1 FROM ledger_entries WHERE ref = ? "
            "AND txn_id LIKE 'refund:%' LIMIT 1",
            (ref,),
        )
        return bool(rows)

    def assert_ledger_balanced(self, txn_id: Any) -> bool:
        """Return whether ``txn_id`` balances per currency.

        A journal balances when, for every currency it touches, total debits
        equal total credits. Unknown or empty journals are not balanced.
        """

        text = str(txn_id or "").strip()
        if not text:
            return False
        try:
            rows = self.db.query(
                "SELECT currency, SUM(debit_minor) AS debit, "
                "SUM(credit_minor) AS credit FROM ledger_entries "
                "WHERE txn_id = ? GROUP BY currency",
                (text,),
            )
        except sqlite3.Error:  # pragma: no cover - closed/broken connection
            return False
        if not rows:
            return False
        return all(
            _as_limit(row["debit"]) == _as_limit(row["credit"]) for row in rows
        )

    # -- subscriptions -----------------------------------------------------

    def subscription(self, scope_type: Any, scope_id: Any) -> dict[str, Any] | None:
        """Return the scope's current subscription row, or ``None``.

        The live (``active``/``trial``) row wins; otherwise the most recent
        historical row is returned so callers can still report ``past_due``,
        ``expired`` or ``refunded``.
        """

        scope = _normalize_scope(scope_type, scope_id)
        if scope is None:
            return None
        live = self._active_row(*scope)
        if live is not None:
            return live
        return self._current_row(*scope)

    def _active_row(self, scope_type: str, scope_id: str) -> dict[str, Any] | None:
        """Return the most recent ``active``/``trial`` row for a scope."""

        rows = self.db.query(
            "SELECT * FROM subscriptions WHERE scope_type = ? AND scope_id = ? "
            "AND status IN (?, ?) ORDER BY id DESC LIMIT 1",
            (scope_type, scope_id, STATUS_ACTIVE, STATUS_TRIAL),
        )
        return self._subscription_row(rows[0]) if rows else None

    def _current_row(self, scope_type: str, scope_id: str) -> dict[str, Any] | None:
        """Return the most recent subscription row of any status."""

        rows = self.db.query(
            "SELECT * FROM subscriptions WHERE scope_type = ? AND scope_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (scope_type, scope_id),
        )
        return self._subscription_row(rows[0]) if rows else None

    @staticmethod
    def _subscription_row(row: dict[str, Any]) -> dict[str, Any]:
        """Return a subscription row with a numeric ``scope_id`` when possible."""

        record = dict(row)
        record["scope_id"] = _scope_id_out(record.get("scope_id", ""))
        return record

    def _activate(
        self,
        connection: sqlite3.Connection,
        scope_type: str,
        scope_id: str,
        plan_code: str,
        period: str,
        ref: str,
        occurred: datetime,
        *,
        status: str,
        trial_end: str = "",
    ) -> int:
        """Supersede any live row and insert the scope's new subscription.

        Extending an equal, still-running plan continues from its period end so
        a renewal never shortens paid-for time. The previous row is kept with
        ``superseded`` status: one *active* subscription per scope, full history
        retained.
        """

        previous = self._active_row(scope_type, scope_id)
        base = occurred
        if (
            previous is not None
            and previous["plan_code"] == plan_code
            and status == STATUS_ACTIVE
        ):
            previous_end = _parse_moment(previous.get("current_period_end"))
            if previous_end is not None and previous_end > occurred:
                base = previous_end
        period_end = _add_period(base, period) or base

        connection.execute(
            "UPDATE subscriptions SET status = ?, updated_at = ? "
            "WHERE scope_type = ? AND scope_id = ? AND status IN (?, ?)",
            (
                STATUS_SUPERSEDED,
                _iso(occurred),
                scope_type,
                scope_id,
                STATUS_ACTIVE,
                STATUS_TRIAL,
            ),
        )
        cursor = connection.execute(
            """
            INSERT INTO subscriptions
                (scope_type, scope_id, plan_code, status, trial_end,
                 current_period_end, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scope_type,
                scope_id,
                plan_code,
                status,
                trial_end,
                _iso(period_end),
                _iso(occurred),
                _iso(occurred),
            ),
        )
        return int(cursor.lastrowid or 0)

    def start_trial(
        self,
        scope_type: Any,
        scope_id: Any,
        plan_code: Any,
        now: Any = None,
        days: int = 14,
    ) -> dict[str, Any] | None:
        """Start a free trial of a paid plan for one scope.

        Trials exist so :meth:`expire_trials` has something to expire; the
        pilot grants them manually rather than from a checkout.

        Returns:
            The new subscription row, or ``None`` when the input is invalid
            (unknown plan, ``FREE`` plan, bad scope or a non-positive length).
        """

        scope = _normalize_scope(scope_type, scope_id)
        plan = self.plan(plan_code)
        if scope is None or plan is None or plan["code"] == "FREE":
            return None
        try:
            length = int(days)
        except (TypeError, ValueError):
            return None
        if length <= 0:
            return None
        moment = _parse_moment(now) or _utcnow()
        trial_end = moment + timedelta(days=length)
        scope_kind, scope_text = scope
        with self._transaction() as connection:
            self._activate(
                connection,
                scope_kind,
                scope_text,
                plan["code"],
                str(plan["period"]),
                "trial",
                moment,
                status=STATUS_TRIAL,
                trial_end=_iso(trial_end),
            )
            self._apply_entitlements(
                connection,
                scope_kind,
                scope_text,
                plan["code"],
                source=f"trial:{plan['code']}",
                now=moment,
            )
        return self.subscription(scope_kind, scope_text)

    # -- entitlements ------------------------------------------------------

    def entitlement(self, scope_type: Any, scope_id: Any) -> dict[str, int]:
        """Return the scope's effective ``{feature: limit}`` mapping.

        A scope without a live subscription is entitled to the ``FREE`` plan,
        which is a real, useful floor rather than an empty mapping.
        """

        scope = _normalize_scope(scope_type, scope_id)
        if scope is None:
            return dict(PLAN_FEATURES["FREE"])
        live = self._active_row(*scope)
        plan_code = str(live["plan_code"]) if live else "FREE"
        rows = self.db.query(
            "SELECT feature, limit_value FROM entitlements "
            "WHERE scope_type = ? AND scope_id = ? ORDER BY feature",
            scope,
        )
        if not rows:
            return dict(PLAN_FEATURES.get(plan_code, PLAN_FEATURES["FREE"]))
        return {str(row["feature"]): _as_limit(row["limit_value"]) for row in rows}

    def _apply_entitlements(
        self,
        connection: sqlite3.Connection,
        scope_type: str,
        scope_id: str,
        plan_code: str,
        *,
        source: str,
        now: datetime,
    ) -> None:
        """Upsert every feature limit of ``plan_code`` for one scope."""

        plan = self.plan(plan_code)
        features: dict[str, Any] = PLAN_FEATURES.get(plan_code, PLAN_FEATURES["FREE"])
        if plan is not None:
            included_features = (plan.get("included") or {}).get("features")
            if isinstance(included_features, dict) and included_features:
                features = included_features
        stamp = _iso(now)
        for feature, limit in sorted(features.items()):
            connection.execute(
                """
                INSERT INTO entitlements
                    (scope_type, scope_id, feature, limit_value, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (scope_type, scope_id, feature) DO UPDATE SET
                    limit_value = excluded.limit_value,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    scope_type,
                    scope_id,
                    str(feature),
                    _as_limit(limit),
                    source,
                    stamp,
                ),
            )

    # -- scheduled maintenance --------------------------------------------

    def expire_trials(self, now: Any = None) -> int:
        """Move finished trials to the ``FREE`` plan and return how many.

        Expiry only writes billing rows: messages, assignments and every other
        user artifact are untouched.
        """

        moment = _parse_moment(now) or _utcnow()
        stamped = _iso(moment)
        expired = 0
        candidates = self.db.query(
            "SELECT * FROM subscriptions WHERE status = ? ORDER BY id",
            (STATUS_TRIAL,),
        )
        for row in candidates:
            trial_end = _parse_moment(row.get("trial_end"))
            if trial_end is None or trial_end > moment:
                continue
            scope_kind = str(row["scope_type"])
            scope_id = str(row["scope_id"])
            with self._transaction() as connection:
                connection.execute(
                    "UPDATE subscriptions SET status = ?, plan_code = 'FREE', "
                    "updated_at = ? WHERE id = ?",
                    (STATUS_EXPIRED, stamped, int(row["id"])),
                )
                self._apply_entitlements(
                    connection,
                    scope_kind,
                    scope_id,
                    "FREE",
                    source="trial_expired",
                    now=moment,
                )
            expired += 1
        return expired

    def downgrade_past_due(self, now: Any = None, grace_days: int = 7) -> int:
        """Move subscriptions that exhausted their grace period to ``FREE``.

        Args:
            now: Evaluation instant (defaults to the current UTC time).
            grace_days: Days a ``past_due`` subscription keeps its plan. Values
                below zero are treated as zero.

        Returns:
            How many subscriptions were downgraded. Only billing rows change,
            so no stored message, assignment or note is ever deleted.
        """

        moment = _parse_moment(now) or _utcnow()
        try:
            grace = max(0, int(grace_days))
        except (TypeError, ValueError):
            grace = 7
        cutoff = moment - timedelta(days=grace)
        stamped = _iso(moment)
        downgraded = 0
        candidates = self.db.query(
            "SELECT * FROM subscriptions WHERE status = ? ORDER BY id",
            (STATUS_PAST_DUE,),
        )
        for row in candidates:
            updated = _parse_moment(row.get("updated_at")) or moment
            if updated > cutoff:
                continue
            scope_kind = str(row["scope_type"])
            scope_id = str(row["scope_id"])
            with self._transaction() as connection:
                connection.execute(
                    "UPDATE subscriptions SET status = ?, updated_at = ? "
                    "WHERE scope_type = ? AND scope_id = ? AND status = ? "
                    "AND id <> ?",
                    (
                        STATUS_SUPERSEDED,
                        stamped,
                        scope_kind,
                        scope_id,
                        STATUS_ACTIVE,
                        int(row["id"]),
                    ),
                )
                connection.execute(
                    "UPDATE subscriptions SET plan_code = 'FREE', status = ?, "
                    "updated_at = ? WHERE id = ?",
                    (STATUS_ACTIVE, stamped, int(row["id"])),
                )
                self._apply_entitlements(
                    connection,
                    scope_kind,
                    scope_id,
                    "FREE",
                    source="past_due_grace_expired",
                    now=moment,
                )
            downgraded += 1
        return downgraded
