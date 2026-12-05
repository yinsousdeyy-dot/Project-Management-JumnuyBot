"""Offline tests for the payment and billing core (SCRUM-47).

Every scenario here is network-free: the checkout URL is rendered locally, the
webhook is called as a plain function, and storage is ``Database(":memory:")``.
Prices are Cambodian-realistic -- US dollars for ABA transfers and riel for
KHQR and cash -- so the assertions pin both currencies and the cheaper
per-semester price a student pays for a whole term.

The suite deliberately checks invariants rather than call counts: one active
subscription per scope, ``sum(debit) == sum(credit)`` per currency for every
journal, an append-only ledger that only grows, and a downgrade that never
deletes stored data.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from src.billing import (
    PLAN_CODES,
    PLAN_FEATURES,
    BillingEngine,
)
from src.config import Database, Settings, load_settings
from src.models import Message
from src.payment_handlers import (
    SIGNATURE_HEADER,
    billing_webhook_handler,
    build_pricing_text,
    sign_payload,
    verify_signature,
)

#: Deterministic instants so period maths never depends on the wall clock.
NOW = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)

#: A shared secret with no relation to any real provider.
SECRET = "test-payway-secret"

#: Provider name used by the webhook tests.
PROVIDER = "aba_payway"

USER_ID = 500
GROUP_ID = -1001234567890
OTHER_GROUP_ID = -1009876543210


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def engine(db: Database, settings: Settings) -> BillingEngine:
    """Provide a billing engine over the shared in-memory database."""

    return BillingEngine(db, settings)


def paid_payload(
    *,
    event: str = "payment.succeeded",
    scope_type: str = "user",
    scope_id: int = USER_ID,
    plan: str = "PRO_STUDENT",
    currency: str = "USD",
    amount: int | None = 199,
    period: str = "month",
    ref: str = "INV-1001",
    occurred_at: datetime | None = None,
) -> dict[str, Any]:
    """Return a provider webhook body shaped like an ABA PayWay callback."""

    payload: dict[str, Any] = {
        "type": event,
        "scope_type": scope_type,
        "scope_id": scope_id,
        "plan_code": plan,
        "currency": currency,
        "period": period,
        "ref": ref,
        "occurred_at": (occurred_at or NOW).isoformat(),
    }
    if amount is not None:
        payload["amount_minor"] = amount
    return payload


def deliver(
    engine: BillingEngine,
    payload: dict[str, Any],
    event_id: str,
    *,
    signature_valid: bool = True,
) -> dict[str, Any]:
    """Hand one event to the engine the way a provider callback would."""

    return engine.handle_webhook(PROVIDER, event_id, payload, signature_valid)


def ledger_row_count(db: Database) -> int:
    """Return the number of ledger rows (the append-only growth check)."""

    return int(db.query("SELECT COUNT(*) AS n FROM ledger_entries")[0]["n"])


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic test settings."""

    values: dict[str, Any] = {
        "telegram_bot_token": "test-token",
        "bot_username": "testbot",
        "payment_webhook_secret": SECRET,
    }
    values.update(overrides)
    return Settings(**values)


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def test_plans_are_seeded_with_cambodian_prices(engine: BillingEngine) -> None:
    """All four pilot plans exist with both USD and riel monthly prices."""

    plans = {plan["code"]: plan for plan in engine.plans()}

    assert list(plans) == list(PLAN_CODES)
    assert plans["FREE"]["price_usd_cents"] == 0
    assert plans["PRO_STUDENT"]["price_usd_cents"] == 199
    assert plans["PRO_STUDENT"]["price_khr"] == 8000
    assert plans["PRO_STUDENT"]["included"]["semester_price_usd_cents"] == 1499
    assert plans["PRO_STUDENT"]["included"]["semester_price_khr"] == 60000
    assert plans["GROUP_PLUS"]["price_usd_cents"] == 499
    assert plans["GROUP_PLUS"]["price_khr"] == 20000
    assert plans["GROUP_PLUS"]["included"]["semester_price_usd_cents"] == 1500
    assert plans["UNIVERSITY"]["period"] == "year"
    assert plans["UNIVERSITY"]["price_usd_cents"] == 25000
    assert plans["UNIVERSITY"]["included"]["custom"] is True


def test_plan_seeding_is_idempotent(db: Database, settings: Settings) -> None:
    """Constructing the engine twice neither duplicates nor rewrites plans."""

    first = BillingEngine(db, settings)
    before = {plan["code"]: plan for plan in first.plans()}

    second = BillingEngine(db, settings)

    assert len(second.plans()) == len(PLAN_CODES)
    assert {plan["code"]: plan for plan in second.plans()} == before


def test_plan_lookup_normalizes_case_and_separators(engine: BillingEngine) -> None:
    """Operators may type ``pro-student`` and still reach the seeded plan."""

    assert engine.plan("pro-student")["code"] == "PRO_STUDENT"
    assert engine.plan(" Pro Student ")["code"] == "PRO_STUDENT"
    assert engine.plan("no_such_plan") is None


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------


def test_checkout_url_is_deterministic_per_idempotency_key(
    engine: BillingEngine,
) -> None:
    """Repeating the same key returns the identical hosted-checkout URL."""

    first = engine.checkout_url("user", USER_ID, "PRO_STUDENT", "checkout-abc")
    second = engine.checkout_url("user", USER_ID, "PRO_STUDENT", "checkout-abc")

    assert first == second
    assert first.startswith("https://pay.aba-payway.com/purchase?")
    assert "plan=PRO_STUDENT" in first
    assert "ref=checkout-abc" in first
    assert "merchant=jumnuybot" in first


def test_checkout_records_one_provider_event_per_key(engine: BillingEngine) -> None:
    """The checkout session is stored once, so retries cannot create invoices."""

    engine.checkout_url("group", GROUP_ID, "GROUP_PLUS", "checkout-group")
    engine.checkout_url("group", GROUP_ID, "GROUP_PLUS", "checkout-group")

    rows = engine.db.query(
        "SELECT provider, event_id, kind FROM provider_events WHERE event_id = ?",
        ("checkout-group",),
    )

    assert len(rows) == 1
    assert rows[0]["kind"] == "checkout_created"


def test_checkout_url_rejects_bad_input_without_network(
    engine: BillingEngine,
) -> None:
    """Unknown plans, blank keys and the free plan produce no URL."""

    assert engine.checkout_url("user", USER_ID, "PRO_STUDENT", "  ") == ""
    assert engine.checkout_url("user", USER_ID, "NOPE", "key-1") == ""
    assert engine.checkout_url("spaceship", USER_ID, "PRO_STUDENT", "key-1") == ""
    assert engine.checkout_url("user", USER_ID, "FREE", "key-1") == ""


# ---------------------------------------------------------------------------
# Webhook authenticity and replay
# ---------------------------------------------------------------------------


def test_invalid_signature_is_refused_and_changes_nothing(
    engine: BillingEngine,
) -> None:
    """A false signature flag refuses the event, ledger and state untouched."""

    result = deliver(
        engine, paid_payload(), "evt-forged", signature_valid=False
    )

    assert result == {
        "ok": False,
        "duplicate": False,
        "error": "invalid_signature",
    }
    assert engine.subscription("user", USER_ID) is None
    assert ledger_row_count(engine.db) == 0
    assert engine.db.query("SELECT * FROM provider_events") == []


def test_duplicate_event_id_is_a_no_op(engine: BillingEngine) -> None:
    """Replaying a provider event returns duplicate and books nothing twice."""

    first = deliver(engine, paid_payload(), "evt-1")
    rows_after_first = ledger_row_count(engine.db)

    second = deliver(engine, paid_payload(), "evt-1")

    assert first["ok"] is True
    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert second["ok"] is True
    assert ledger_row_count(engine.db) == rows_after_first


def test_same_event_id_from_another_provider_is_not_a_duplicate(
    engine: BillingEngine,
) -> None:
    """The replay key is ``(provider, event_id)``, not ``event_id`` alone."""

    deliver(engine, paid_payload(ref="INV-A"), "shared-id")
    other = engine.handle_webhook(
        "khqr", "shared-id", paid_payload(ref="INV-B"), True
    )

    assert other["ok"] is True
    assert other["duplicate"] is False
    assert len(engine.ledger_for("INV-A")) == 2
    assert len(engine.ledger_for("INV-B")) == 2


def test_webhook_never_raises_on_bad_input(engine: BillingEngine) -> None:
    """Malformed bodies and missing identifiers become result dictionaries."""

    assert deliver(engine, {}, "evt-empty")["error"] == "unsupported_event"
    assert engine.handle_webhook(PROVIDER, "", {}, True)["error"] == (
        "missing_event_id"
    )
    assert engine.handle_webhook(
        PROVIDER, "evt-non-dict", ["not", "an", "object"], True
    )["error"] == "invalid_payload"
    assert engine.handle_webhook(PROVIDER, "evt-null", None, True)["error"] == (
        "invalid_payload"
    )


# ---------------------------------------------------------------------------
# payment.succeeded
# ---------------------------------------------------------------------------


def test_payment_succeeded_books_balanced_ledger_and_grants_plan(
    engine: BillingEngine,
) -> None:
    """A successful payment balances, activates the plan and stores limits."""

    result = deliver(engine, paid_payload(), "evt-paid-1")

    assert result["ok"] is True
    assert result["type"] == "payment.succeeded"
    assert result["amount_minor"] == 199
    assert result["currency"] == "USD"
    assert engine.assert_ledger_balanced(result["txn_id"]) is True

    entries = engine.ledger_for("INV-1001")
    assert {entry["account"] for entry in entries} == {"cash", "deferred_revenue"}
    assert sum(entry["debit_minor"] for entry in entries) == 199
    assert sum(entry["credit_minor"] for entry in entries) == 199

    subscription = engine.subscription("user", USER_ID)
    assert subscription["plan_code"] == "PRO_STUDENT"
    assert subscription["status"] == "active"
    assert subscription["scope_id"] == USER_ID
    assert subscription["current_period_end"].startswith("2027-01-05")

    free = PLAN_FEATURES["FREE"]
    paid = PLAN_FEATURES["PRO_STUDENT"]
    granted = engine.entitlement("user", USER_ID)
    assert granted["ai_questions_per_day"] == paid["ai_questions_per_day"]
    assert granted["ai_questions_per_day"] > free["ai_questions_per_day"]
    assert granted["group_seats"] == paid["group_seats"]


def test_payment_in_riel_keeps_its_own_currency(engine: BillingEngine) -> None:
    """A KHQR payment in riel balances in riel and buys a monthly plan."""

    result = deliver(
        engine,
        paid_payload(currency="KHR", amount=8000, ref="INV-RIEL"),
        "evt-riel",
    )

    assert result["ok"] is True
    entries = engine.ledger_for("INV-RIEL")
    assert {entry["currency"] for entry in entries} == {"KHR"}
    assert sum(entry["debit_minor"] for entry in entries) == 8000
    assert engine.assert_ledger_balanced(result["txn_id"]) is True


def test_payment_without_amount_uses_the_published_semester_price(
    engine: BillingEngine,
) -> None:
    """A semester checkout bills the seeded 1499 cents / 60000 riel price."""

    usd = deliver(
        engine,
        paid_payload(amount=None, period="semester", ref="INV-SEM-USD"),
        "evt-sem-usd",
    )
    khr = deliver(
        engine,
        paid_payload(
            amount=None,
            period="semester",
            currency="KHR",
            ref="INV-SEM-KHR",
            plan="PRO_STUDENT",
        ),
        "evt-sem-khr",
    )

    assert usd["amount_minor"] == 1499
    assert khr["amount_minor"] == 60000
    assert engine.assert_ledger_balanced(usd["txn_id"]) is True
    assert engine.assert_ledger_balanced(khr["txn_id"]) is True


def test_renewal_extends_from_the_current_period_end(engine: BillingEngine) -> None:
    """A second payment continues the paid period instead of restarting it."""

    deliver(engine, paid_payload(), "evt-renew-1")
    first_end = engine.subscription("user", USER_ID)["current_period_end"]

    deliver(
        engine,
        paid_payload(ref="INV-1002"),
        "evt-renew-2",
    )
    second_end = engine.subscription("user", USER_ID)["current_period_end"]

    assert first_end == "2027-01-05T03:00:00+00:00"
    assert second_end == "2027-02-05T03:00:00+00:00"


def test_second_payment_supersedes_rather_than_duplicates(
    engine: BillingEngine,
) -> None:
    """One active subscription per scope survives repeated successful payments."""

    deliver(engine, paid_payload(), "evt-supersede-1")
    deliver(engine, paid_payload(ref="INV-1002"), "evt-supersede-2")

    active = engine.db.query(
        "SELECT * FROM subscriptions WHERE scope_id = ? AND status = 'active'",
        (str(USER_ID),),
    )
    superseded = engine.db.query(
        "SELECT * FROM subscriptions WHERE scope_id = ? AND status = 'superseded'",
        (str(USER_ID),),
    )

    assert len(active) == 1
    assert len(superseded) == 1


# ---------------------------------------------------------------------------
# payment.failed and grace
# ---------------------------------------------------------------------------


def test_payment_failed_marks_subscription_past_due(engine: BillingEngine) -> None:
    """A declined renewal keeps the plan but flags the account ``past_due``."""

    deliver(engine, paid_payload(), "evt-paid")
    result = deliver(
        engine,
        paid_payload(event="payment.failed", ref="INV-1001", amount=None),
        "evt-failed",
    )

    assert result["ok"] is True
    assert result["status"] == "past_due"
    assert engine.subscription("user", USER_ID)["status"] == "past_due"
    assert engine.entitlement("user", USER_ID)["ai_questions_per_day"] == (
        PLAN_FEATURES["PRO_STUDENT"]["ai_questions_per_day"]
    )


def test_payment_failed_without_a_subscription_is_harmless(
    engine: BillingEngine,
) -> None:
    """A failure for an unknown scope is acknowledged, never raised."""

    result = deliver(
        engine,
        paid_payload(
            event="payment.failed", scope_id=OTHER_GROUP_ID, scope_type="group"
        ),
        "evt-failed-orphan",
    )

    assert result["ok"] is True
    assert result["note"] == "no_subscription"
    assert engine.subscription("group", OTHER_GROUP_ID) is None


def test_downgrade_past_due_waits_for_the_grace_period(
    engine: BillingEngine,
) -> None:
    """Nothing happens until the seven-day grace window has elapsed."""

    deliver(engine, paid_payload(), "evt-paid")
    deliver(engine, paid_payload(event="payment.failed"), "evt-failed")

    assert engine.downgrade_past_due(NOW + timedelta(days=1)) == 0
    assert engine.subscription("user", USER_ID)["status"] == "past_due"

    assert engine.downgrade_past_due(NOW + timedelta(days=30)) == 1

    downgraded = engine.subscription("user", USER_ID)
    assert downgraded["plan_code"] == "FREE"
    assert downgraded["status"] == "active"
    assert engine.entitlement("user", USER_ID)["ai_questions_per_day"] == (
        PLAN_FEATURES["FREE"]["ai_questions_per_day"]
    )


def test_downgrade_past_due_never_deletes_user_data(
    engine: BillingEngine, db: Database
) -> None:
    """A downgrade changes billing rows only; messages stay in place."""

    deliver(engine, paid_payload(), "evt-paid")
    db.add_message(
        Message(
            chat_id=GROUP_ID,
            message_id=1,
            text="Exam moved to Friday",
            date=NOW.isoformat(),
            user_id=USER_ID,
        )
    )
    deliver(engine, paid_payload(event="payment.failed"), "evt-failed")

    assert engine.downgrade_past_due(NOW + timedelta(days=30)) == 1

    stored = db.list_messages(GROUP_ID)
    assert [message.text for message in stored] == ["Exam moved to Friday"]
    assert engine.ledger_for("INV-1001") != []


def test_downgrade_accepts_a_custom_grace_and_zero(
    engine: BillingEngine,
) -> None:
    """``grace_days=0`` downgrades immediately; a longer grace waits longer."""

    deliver(engine, paid_payload(), "evt-paid")
    deliver(engine, paid_payload(event="payment.failed"), "evt-failed")

    assert engine.downgrade_past_due(NOW + timedelta(days=3), grace_days=14) == 0
    assert engine.downgrade_past_due(NOW + timedelta(days=1), grace_days=0) == 1


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------


def test_refund_reverses_entries_and_closes_the_subscription(
    engine: BillingEngine,
) -> None:
    """A refund appends mirror entries, balances, and marks the plan refunded."""

    paid = deliver(engine, paid_payload(), "evt-paid")
    before = engine.ledger_for("INV-1001")

    refund = deliver(
        engine,
        {
            "type": "refund",
            "scope_type": "user",
            "scope_id": USER_ID,
            "ref": "INV-1001",
            "occurred_at": (NOW + timedelta(days=2)).isoformat(),
        },
        "evt-refund",
    )

    assert refund["ok"] is True
    assert refund["reversed_entries"] == len(before)
    assert refund["txn_id"] == "refund:INV-1001"
    assert engine.assert_ledger_balanced(paid["txn_id"]) is True
    assert engine.assert_ledger_balanced(refund["txn_id"]) is True
    assert engine.subscription("user", USER_ID)["status"] == "refunded"

    entries = engine.ledger_for("INV-1001")
    assert len(entries) == len(before) * 2
    assert sum(entry["debit_minor"] for entry in entries) == (
        sum(entry["credit_minor"] for entry in entries)
    )


def test_refund_revokes_paid_entitlements_but_keeps_data(
    engine: BillingEngine, db: Database
) -> None:
    """Money given back takes the paid limits with it; stored data stays."""

    deliver(engine, paid_payload(), "evt-paid")
    db.add_message(
        Message(
            chat_id=GROUP_ID,
            message_id=7,
            text="Lab report due Monday",
            date=NOW.isoformat(),
            user_id=USER_ID,
        )
    )
    assert engine.entitlement("user", USER_ID)["ai_questions_per_day"] == (
        PLAN_FEATURES["PRO_STUDENT"]["ai_questions_per_day"]
    )

    deliver(
        engine,
        {"type": "refund", "scope_type": "user", "scope_id": USER_ID, "ref": "INV-1001"},
        "evt-refund",
    )

    assert engine.entitlement("user", USER_ID)["ai_questions_per_day"] == (
        PLAN_FEATURES["FREE"]["ai_questions_per_day"]
    )
    assert [message.text for message in db.list_messages(GROUP_ID)] == [
        "Lab report due Monday"
    ]


def test_zero_value_payment_is_refused_as_a_non_sale(engine: BillingEngine) -> None:
    """Paying nothing for the free plan books no revenue and says why."""

    result = deliver(
        engine,
        paid_payload(plan="FREE", amount=0, ref="INV-FREE"),
        "evt-free",
    )

    assert result["ok"] is False
    assert result["error"] == "nonzero_amount_required"
    assert ledger_row_count(engine.db) == 0
    assert engine.subscription("user", USER_ID) is None


def test_malformed_amounts_are_refused_never_rounded(
    engine: BillingEngine,
) -> None:
    """``1.99`` is not 199 cents: a bad amount is rejected, not guessed."""

    for index, bad in enumerate(["1.99", 1.99, -5, True, "$1.99"]):
        result = deliver(
            engine,
            paid_payload(amount=bad, ref=f"INV-BAD-{index}"),
            f"evt-bad-{index}",
        )
        assert result["ok"] is False
        assert result["error"] == "invalid_amount"

    assert ledger_row_count(engine.db) == 0
    assert engine.subscription("user", USER_ID) is None

    # A quoted integer string is exact, so it is accepted.
    accepted = deliver(
        engine,
        paid_payload(amount="199", ref="INV-BAD-OK"),
        "evt-bad-ok",
    )
    assert accepted["ok"] is True
    assert accepted["amount_minor"] == 199


def test_same_reference_refunded_twice_reverses_only_once(
    engine: BillingEngine,
) -> None:
    """A second refund under a new txn id cannot give the money back twice."""

    deliver(engine, paid_payload(), "evt-paid")
    first = deliver(
        engine,
        {"type": "refund", "scope_type": "user", "scope_id": USER_ID, "ref": "INV-1001"},
        "evt-refund-1",
    )
    rows_after_first = ledger_row_count(engine.db)

    second = deliver(
        engine,
        {
            "type": "refund",
            "scope_type": "user",
            "scope_id": USER_ID,
            "ref": "INV-1001",
            "txn_id": "refund:manual-retry",
        },
        "evt-refund-2",
    )

    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert ledger_row_count(engine.db) == rows_after_first
    net = sum(entry["debit_minor"] for entry in engine.ledger_for("INV-1001"))
    assert net == 398  # 199 charged + 199 reversed, not 597


def test_refund_for_an_unknown_reference_is_refused(engine: BillingEngine) -> None:
    """Refunding a reference with no revenue books nothing and says why."""

    result = deliver(
        engine,
        {"type": "refund", "scope_type": "user", "scope_id": USER_ID, "ref": "NOPE"},
        "evt-refund-unknown",
    )

    assert result["ok"] is False
    assert result["error"] == "unknown_ref"
    assert ledger_row_count(engine.db) == 0


def test_repeated_refund_event_is_idempotent(engine: BillingEngine) -> None:
    """Two refund callbacks for one reference reverse the money once."""

    deliver(engine, paid_payload(), "evt-paid")
    body = {
        "type": "refund",
        "scope_type": "user",
        "scope_id": USER_ID,
        "ref": "INV-1001",
    }

    first = deliver(engine, body, "evt-refund-1")
    rows_after_first = ledger_row_count(engine.db)
    second = deliver(engine, dict(body, txn_id="refund:INV-1001"), "evt-refund-2")

    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert ledger_row_count(engine.db) == rows_after_first


# ---------------------------------------------------------------------------
# Ledger invariants
# ---------------------------------------------------------------------------


def test_every_journal_balances_after_a_mixed_day(engine: BillingEngine) -> None:
    """Sales, a riel renewal, a failure and a refund all leave balanced books."""

    deliver(engine, paid_payload(), "evt-mix-1")
    deliver(
        engine,
        paid_payload(currency="KHR", amount=60000, period="semester", ref="INV-MIX-2"),
        "evt-mix-2",
    )
    deliver(
        engine,
        paid_payload(plan="GROUP_PLUS", scope_type="group", scope_id=GROUP_ID, ref="INV-MIX-3"),
        "evt-mix-3",
    )
    deliver(engine, paid_payload(event="payment.failed"), "evt-mix-4")
    deliver(
        engine,
        {"type": "refund", "scope_type": "user", "scope_id": USER_ID, "ref": "INV-1001"},
        "evt-mix-5",
    )

    txn_ids = engine.txn_ids()
    assert len(txn_ids) == 4
    assert all(engine.assert_ledger_balanced(txn_id) for txn_id in txn_ids)


def test_assert_ledger_balanced_is_false_for_unknown_journals(
    engine: BillingEngine,
) -> None:
    """The invariant checker is honest about empty or missing journals."""

    assert engine.assert_ledger_balanced("txn:does-not-exist") is False
    assert engine.assert_ledger_balanced("") is False
    assert engine.assert_ledger_balanced(None) is False


def test_ledger_is_append_only(engine: BillingEngine) -> None:
    """No public engine method rewrites or removes a ledger row."""

    deliver(engine, paid_payload(), "evt-append")
    before = ledger_row_count(engine.db)

    forbidden = {"update", "delete", "remove", "amend", "rewrite", "void"}
    exposed = {
        name
        for name in dir(engine)
        if not name.startswith("_") and callable(getattr(engine, name))
    }
    assert not {name for name in exposed if name.split("_")[0] in forbidden}

    engine.handle_webhook(
        PROVIDER,
        "evt-append-2",
        paid_payload(ref="INV-1002"),
        True,
    )
    assert ledger_row_count(engine.db) > before


# ---------------------------------------------------------------------------
# Trials
# ---------------------------------------------------------------------------


def test_expire_trials_moves_finished_trials_to_free(
    engine: BillingEngine,
) -> None:
    """A trial that has run out reverts to ``FREE`` limits and status expired."""

    started = engine.start_trial("user", USER_ID, "PRO_STUDENT", now=NOW, days=14)
    assert started is not None
    assert started["status"] == "trial"
    assert started["trial_end"] == "2026-12-19T03:00:00+00:00"
    assert engine.entitlement("user", USER_ID)["ai_questions_per_day"] == (
        PLAN_FEATURES["PRO_STUDENT"]["ai_questions_per_day"]
    )

    assert engine.expire_trials(NOW + timedelta(days=7)) == 0
    assert engine.expire_trials(NOW + timedelta(days=15)) == 1

    trial = engine.subscription("user", USER_ID)
    assert trial["status"] == "expired"
    assert trial["plan_code"] == "FREE"
    assert engine.entitlement("user", USER_ID)["ai_questions_per_day"] == (
        PLAN_FEATURES["FREE"]["ai_questions_per_day"]
    )


def test_expire_trials_ignores_free_and_invalid_plans(
    engine: BillingEngine,
) -> None:
    """A free plan and an unknown plan cannot start a trial."""

    assert engine.start_trial("user", USER_ID, "FREE", now=NOW) is None
    assert engine.start_trial("user", USER_ID, "NOPE", now=NOW) is None
    assert engine.start_trial("user", USER_ID, "PRO_STUDENT", now=NOW, days=0) is None
    assert engine.subscription("user", USER_ID) is None


# ---------------------------------------------------------------------------
# Scope isolation
# ---------------------------------------------------------------------------


def test_scopes_do_not_share_subscriptions_or_entitlements(
    engine: BillingEngine,
) -> None:
    """Paying for one group must never unlock another group or a student."""

    deliver(
        engine,
        paid_payload(scope_type="group", scope_id=GROUP_ID, plan="GROUP_PLUS", ref="INV-G1"),
        "evt-group-1",
    )

    paid_group = engine.subscription("group", GROUP_ID)
    other_group = engine.subscription("group", OTHER_GROUP_ID)
    student = engine.subscription("user", GROUP_ID)

    assert paid_group["plan_code"] == "GROUP_PLUS"
    assert other_group is None
    assert student is None
    assert engine.entitlement("group", OTHER_GROUP_ID)["group_seats"] == (
        PLAN_FEATURES["FREE"]["group_seats"]
    )
    assert engine.entitlement("group", GROUP_ID)["group_seats"] == (
        PLAN_FEATURES["GROUP_PLUS"]["group_seats"]
    )


def test_scope_aliases_resolve_to_the_same_scope(engine: BillingEngine) -> None:
    """``chat`` and ``group`` name one billing scope; ids normalise to ints."""

    deliver(
        engine,
        paid_payload(scope_type="group", scope_id=GROUP_ID, plan="GROUP_PLUS"),
        "evt-alias",
    )

    via_alias = engine.subscription("chat", GROUP_ID)
    assert via_alias is not None
    assert via_alias["scope_type"] == "group"
    assert via_alias["scope_id"] == GROUP_ID


def test_unknown_scopes_yield_the_free_floor(engine: BillingEngine) -> None:
    """An unknown scope type never looks paid and never raises."""

    assert engine.subscription("planets", 1) is None
    assert engine.entitlement("planets", 1) == PLAN_FEATURES["FREE"]
    assert engine.entitlement("user", None) == PLAN_FEATURES["FREE"]


# ---------------------------------------------------------------------------
# Handlers: pricing and subscribe
# ---------------------------------------------------------------------------


class FakeBot:
    """Async recorder standing in for ``context.bot``."""

    def __init__(self, admin: bool = False) -> None:
        self.messages: list[tuple[int, str]] = []
        self.admin = admin

    async def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))

    async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
        status = "administrator" if self.admin else "member"
        return type("Member", (), {"status": status})()

    @property
    def text(self) -> str:
        return "\n".join(text for _, text in self.messages)


class FakeServices:
    """Minimal services object: database, settings and a shared engine."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.billing = BillingEngine(db, settings)

    async def call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)


def make_update(
    *,
    chat_id: int = USER_ID,
    chat_type: str = "private",
    user_id: int = USER_ID,
    username: str = "student",
) -> Any:
    """Return a stand-in Telegram update with the ids the handlers read."""

    chat = type("Chat", (), {"id": chat_id, "type": chat_type, "title": "CS101"})()
    user = type("User", (), {"id": user_id, "username": username})()
    return type("Update", (), {"effective_chat": chat, "effective_user": user})()


def make_context(services: FakeServices, *, args: list[str] | None = None, admin: bool = False) -> Any:
    """Return a stand-in Telegram context bound to ``services``."""

    return type(
        "Context",
        (),
        {"bot": FakeBot(admin=admin), "bot_data": {"services": services}, "args": list(args or [])},
    )()


def run_handler(handler: Any, update: Any, context: Any) -> None:
    """Drive an async handler without pytest-asyncio."""

    asyncio.run(handler(update, context))


def test_cmd_pricing_lists_both_currencies_and_a_deep_link(
    db: Database, settings: Settings
) -> None:
    """``/pricing`` quotes USD and riel and links the pricing page."""

    from src.payment_handlers import cmd_pricing

    services = FakeServices(db, settings)
    context = make_context(services)

    run_handler(cmd_pricing, make_update(), context)

    text = context.bot.text
    assert "$1.99" in text
    assert "8,000៛" in text
    assert "$14.99/semester" in text
    assert "60,000៛/semester" in text
    assert "$4.99" in text
    assert "20,000៛" in text
    assert "/subscribe PRO_STUDENT" in text
    assert "/pricing" in text


def test_build_pricing_text_mentions_every_plan(engine: BillingEngine) -> None:
    """The shared renderer names all four plans and the local payment rails."""

    text = build_pricing_text(engine)

    for code in PLAN_CODES:
        assert code in text
    assert "ABA PayWay" in text or "ABA" in text
    assert "KHQR" in text


def test_cmd_subscribe_returns_a_checkout_url_for_the_private_user(
    db: Database, settings: Settings
) -> None:
    """A private ``/subscribe`` bills the sender, not the chat."""

    from src.payment_handlers import cmd_subscribe

    services = FakeServices(db, settings)
    context = make_context(services, args=["PRO_STUDENT"])

    run_handler(cmd_subscribe, make_update(), context)

    text = context.bot.text
    assert "https://pay.aba-payway.com/purchase?" in text
    assert "plan=PRO_STUDENT" in text
    assert "scope=user%3A500" in text
    subscription = services.billing.subscription("user", USER_ID)
    assert subscription is None  # checkout alone must never activate a plan


def test_cmd_subscribe_reuses_the_same_url_on_retry(
    db: Database, settings: Settings
) -> None:
    """Repeating ``/subscribe`` shows the one pending invoice, not a new one."""

    from src.payment_handlers import cmd_subscribe

    services = FakeServices(db, settings)
    first = make_context(services, args=["pro-student"])
    second = make_context(services, args=["PRO_STUDENT"])

    run_handler(cmd_subscribe, make_update(), first)
    run_handler(cmd_subscribe, make_update(), second)

    urls = [
        line
        for line in first.bot.text.splitlines()
        if line.startswith("https://pay.aba-payway.com/purchase?")
    ]
    assert len(urls) == 1
    assert first.bot.text == second.bot.text


def test_cmd_subscribe_from_a_group_admin_bills_the_group(
    db: Database, settings: Settings
) -> None:
    """A group administrator's checkout covers the whole class group."""

    from src.payment_handlers import cmd_subscribe

    services = FakeServices(db, settings)
    context = make_context(services, args=["GROUP_PLUS"], admin=True)

    run_handler(
        cmd_subscribe,
        make_update(chat_id=GROUP_ID, chat_type="supergroup"),
        context,
    )

    text = context.bot.text
    assert "plan=GROUP_PLUS" in text
    assert f"scope=group%3A{GROUP_ID}" in text
    assert "this group" in text


def test_cmd_subscribe_from_a_plain_member_bills_the_member(
    db: Database, settings: Settings
) -> None:
    """A non-admin in a group cannot spend the group's money."""

    from src.payment_handlers import cmd_subscribe

    services = FakeServices(db, settings)
    context = make_context(services, args=["GROUP_PLUS"], admin=False)

    run_handler(
        cmd_subscribe,
        make_update(chat_id=GROUP_ID, chat_type="supergroup", user_id=777),
        context,
    )

    assert "scope=user%3A777" in context.bot.text


def test_cmd_subscribe_explains_usage_and_unknown_plans(
    db: Database, settings: Settings
) -> None:
    """Bad arguments are answered with guidance, never an exception."""

    from src.payment_handlers import cmd_subscribe

    services = FakeServices(db, settings)

    empty = make_context(services)
    run_handler(cmd_subscribe, make_update(), empty)
    assert "Usage: /subscribe <plan>" in empty.bot.text

    unknown = make_context(services, args=["DIAMOND"])
    run_handler(cmd_subscribe, make_update(), unknown)
    assert "Unknown plan" in unknown.bot.text

    free = make_context(services, args=["FREE"])
    run_handler(cmd_subscribe, make_update(), free)
    assert "Free plan needs no payment" in free.bot.text
    assert "https://" not in free.bot.text


# ---------------------------------------------------------------------------
# Handlers: signed webhook adapter
# ---------------------------------------------------------------------------


def signed_body(payload: dict[str, Any]) -> bytes:
    """Return ``payload`` as the exact bytes a provider would sign."""

    return json.dumps(
        {"provider": PROVIDER, "event_id": "evt-signed", **payload}
    ).encode("utf-8")


def test_signed_webhook_accepts_and_applies_the_event(engine: BillingEngine) -> None:
    """A correctly signed callback returns 200 and activates the plan."""

    handler = billing_webhook_handler(SECRET, engine)
    body = signed_body(paid_payload())
    headers = {SIGNATURE_HEADER: sign_payload(body, SECRET)}

    status, payload = asyncio.run(handler(body, headers))

    assert status == 200
    assert payload["ok"] is True
    assert payload["duplicate"] is False
    assert engine.subscription("user", USER_ID)["plan_code"] == "PRO_STUDENT"

    replay = asyncio.run(handler(body, headers))
    assert replay[0] == 200
    assert replay[1]["duplicate"] is True


def test_unsigned_or_wrongly_signed_webhook_is_rejected(
    engine: BillingEngine,
) -> None:
    """A missing or wrong signature yields 401 and leaves billing untouched."""

    handler = billing_webhook_handler(SECRET, engine)
    body = signed_body(paid_payload())

    for headers in ({}, {SIGNATURE_HEADER: "deadbeef"}, {"x-payway-signature": ""}):
        status, payload = asyncio.run(handler(body, headers))
        assert status == 401
        assert payload["error"] == "invalid_signature"

    assert engine.subscription("user", USER_ID) is None
    assert ledger_row_count(engine.db) == 0


def test_webhook_accepts_header_pairs_and_rejects_decoded_objects(
    engine: BillingEngine,
) -> None:
    """Headers may be pairs; a decoded body has no signed byte form."""

    handler = billing_webhook_handler(SECRET, engine)
    body = signed_body(paid_payload())
    headers = [("x-payway-signature", sign_payload(body, SECRET))]

    status, payload = asyncio.run(handler(body, headers))

    assert status == 200
    assert payload["ok"] is True

    decoded = asyncio.run(
        handler(
            paid_payload(ref="INV-OBJECT"),
            {SIGNATURE_HEADER: sign_payload(body, SECRET)},
        )
    )
    assert decoded == (400, {"ok": False, "error": "raw_body_required"})


def test_webhook_returns_400_for_broken_json(engine: BillingEngine) -> None:
    """Authentic but unparsable bodies are reported, not raised."""

    handler = billing_webhook_handler(SECRET, engine)
    body = b"{not json"
    headers = {SIGNATURE_HEADER: sign_payload(body, SECRET)}

    status, payload = asyncio.run(handler(body, headers))

    assert status == 400
    assert payload["error"] == "invalid_json"


def test_webhook_returns_422_for_unsupported_events(engine: BillingEngine) -> None:
    """A signed event of an unknown type stays retryable instead of 200."""

    handler = billing_webhook_handler(SECRET, engine)
    body = json.dumps(
        {"provider": PROVIDER, "event_id": "evt-x", "event": "nope"}
    ).encode()
    headers = {SIGNATURE_HEADER: sign_payload(body, SECRET)}

    status, payload = asyncio.run(handler(body, headers))

    assert status == 422
    assert payload["error"] == "unsupported_event"


def test_webhook_handler_can_be_built_from_the_secret_alone(
    engine: BillingEngine,
) -> None:
    """``billing_webhook_handler(secret)`` authenticates before any storage.

    Without an engine a correctly signed event must not be acknowledged, so
    the provider retries instead of the sale being silently lost.
    """

    unconfigured = billing_webhook_handler(SECRET)
    body = signed_body(paid_payload())
    good = {SIGNATURE_HEADER: sign_payload(body, SECRET)}

    assert asyncio.run(unconfigured(body, {})) == (
        401,
        {"ok": False, "error": "invalid_signature"},
    )
    assert asyncio.run(unconfigured(body, good)) == (
        503,
        {"ok": False, "error": "billing_not_configured"},
    )

    wired = billing_webhook_handler(SECRET, engine)
    status, payload = asyncio.run(wired(body, good))
    assert status == 200
    assert payload["ok"] is True


def test_verify_signature_rejects_empty_inputs() -> None:
    """An empty secret or signature never verifies, even for an empty body."""

    assert verify_signature(b"", "", SECRET) is False
    assert verify_signature(b"", "abc", "") is False
    assert verify_signature(b"body", sign_payload(b"body", SECRET), SECRET) is True
    assert verify_signature(b"body", sign_payload(b"other", SECRET), SECRET) is False


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_payment_webhook_secret_defaults_to_empty() -> None:
    """The secret is opt-in: an unset environment yields an empty string."""

    assert Settings().payment_webhook_secret == ""


def test_payment_webhook_secret_reads_the_environment() -> None:
    """``PAYMENT_WEBHOOK_SECRET`` is the one new configuration key."""

    settings = load_settings({"PAYMENT_WEBHOOK_SECRET": "  from-env  "})

    assert settings.payment_webhook_secret == "from-env"


def test_make_settings_helper_matches_the_new_field() -> None:
    """The local settings helper carries the secret without touching others."""

    settings = make_settings()

    assert settings.payment_webhook_secret == SECRET
    assert settings.bot_username == "testbot"
