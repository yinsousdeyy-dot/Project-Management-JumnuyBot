"""Telegram-facing pricing, subscription and webhook adapters (SCRUM-47).

This module is the thin edge between Telegram users and
:class:`~src.billing.BillingEngine`. It owns three things:

* **A price list** shown in both currencies Cambodians actually think in --
  US dollars for ABA transfers and riel for cash and KHQR -- including the
  cheaper per-semester price a student pays for a whole term.
* **A checkout link** that opens the mock KHQR / ABA PayWay hosted page. No
  network call is made here either: the URL is rendered synchronously by the
  engine.
* **A framework-agnostic webhook callable** so the provider's callback can be
  served by FastAPI, Flask, a Lambda or a test double without this package
  depending on any of them.

Signature verification is the only security boundary the module owns: the raw
request body is hashed with HMAC-SHA256 under the shared secret and compared to
the ``X-Payway-Signature`` header with :func:`hmac.compare_digest`, so a
mismatch cannot be distinguished from a wrong key by timing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any, Awaitable, Callable

from src.billing import PLAN_CODES, BillingEngine
from src.config import Settings

__all__ = [
    "PRICING_PATH",
    "SIGNATURE_HEADER",
    "build_pricing_text",
    "billing_webhook_handler",
    "cmd_pricing",
    "cmd_subscribe",
    "headers_provider",
    "pricing_page_url",
    "sign_payload",
    "subscription_scope",
    "verify_signature",
]

#: Path of the public pricing page linked from ``/pricing``.
PRICING_PATH = "/pricing"

#: Header carrying the provider's HMAC signature.
SIGNATURE_HEADER = "X-Payway-Signature"

#: Fallback pricing page when the settings carry no public base URL.
_DEFAULT_PRICING_BASE = "https://jumnuybot.example"

#: Human labels for the billing periods JumnuyBot sells.
_PERIOD_LABELS: dict[str, str] = {
    "month": "month",
    "semester": "semester (5 months)",
    "year": "year",
}

#: Extra copy shown under each plan on the pricing page.
_PLAN_BLURBS: dict[str, str] = {
    "FREE": "Search, daily summaries and 3 study documents.",
    "PRO_STUDENT": "Unlimited-feeling quotas for one student, exam season included.",
    "GROUP_PLUS": "One class group: shared search, digests and 200 seats.",
    "UNIVERSITY": "Whole-institution licence. Priced per faculty, invoiced yearly.",
}

def _usd(amount_cents: int) -> str:
    """Render integer cents as a US dollar string (``199`` -> ``$1.99``)."""

    cents = max(0, int(amount_cents))
    return f"${cents // 100}.{cents % 100:02d}"


def _khr(amount: int) -> str:
    """Render a riel amount with thousands separators (``8000`` -> ``8,000៛``)."""

    return f"{max(0, int(amount)):,}៛"


def _price_lines(plan: dict[str, Any]) -> list[str]:
    """Return the price lines for ``plan`` in both currencies and periods."""

    included = plan.get("included") or {}
    period = str(plan.get("period") or "month")
    period_label = _PERIOD_LABELS.get(period, period)
    usd_cents = int(plan.get("price_usd_cents") or 0)
    khr = int(plan.get("price_khr") or 0)

    if included.get("custom"):
        minimum = int(included.get("min_usd_cents") or usd_cents)
        return [f"  from {_usd(minimum)}/year (custom quote, invoiced)"]

    if usd_cents == 0 and khr == 0:
        return ["  Free forever"]

    lines = [f"  {_usd(usd_cents)}/mo  ·  {_khr(khr)}/mo" if period == "month"
             else f"  {_usd(usd_cents)}/{period_label}  ·  {_khr(khr)}/{period_label}"]
    semester_usd = included.get("semester_price_usd_cents")
    semester_khr = included.get("semester_price_khr")
    if semester_usd is not None:
        if semester_khr is not None:
            lines.append(
                f"  or {_usd(semester_usd)}/semester  ·  {_khr(semester_khr)}/semester"
            )
        else:
            lines.append(f"  or {_usd(semester_usd)}/semester")
    return lines


def build_pricing_text(engine: BillingEngine) -> str:
    """Render the plan table shared by ``/pricing`` and the pricing page.

    Args:
        engine: Billing engine holding the seeded plans.

    Returns:
        A plain-text price list quoting USD and KHR for every paid plan.
    """

    lines = [
        "JumnuyBot pricing",
        "Pay by ABA PayWay or KHQR. Riel prices are for local transfers; "
        "prices include VAT.",
        "",
    ]
    for plan in engine.plans():
        code = str(plan["code"])
        lines.append(f"{plan['name']} ({code})")
        lines.extend(_price_lines(plan))
        blurb = _PLAN_BLURBS.get(code)
        if blurb:
            lines.append(f"  {blurb}")
        lines.append("")
    lines.append("Subscribe with /subscribe <plan>, e.g. /subscribe PRO_STUDENT.")
    return "\n".join(lines).rstrip()


def pricing_page_url(settings: Settings) -> str:
    """Return the public pricing-page deep link for the bot's site."""

    base = str(getattr(settings, "rayu_base_url", "") or "").strip()
    if "rayucode.com" in base:
        # The AI gateway is not a marketing site; fall back to the bot site.
        base = _DEFAULT_PRICING_BASE
    if not base:
        base = _DEFAULT_PRICING_BASE
    return f"{base.rstrip('/')}{PRICING_PATH}"


def subscription_scope(update: Any, is_group_admin: bool) -> tuple[str, int] | None:
    """Return the billing scope for one command.

    A group-admin call bills the group so one payment covers every member; any
    other call bills the private user, because a student subscription follows
    the person, not the chat they happened to type in.

    Args:
        update: Telegram update with an effective chat and sender.
        is_group_admin: Whether the sender administers the current group.

    Returns:
        ``("group", chat_id)``, ``("user", user_id)`` or ``None`` when the ids
        are unavailable or malformed.
    """

    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    chat_id = getattr(chat, "id", None)
    user_id = getattr(user, "id", None)
    chat_type = str(getattr(getattr(chat, "type", ""), "value", getattr(chat, "type", "")))

    if (
        is_group_admin
        and isinstance(chat_id, int)
        and not isinstance(chat_id, bool)
        and chat_type.lower() in {"group", "supergroup"}
    ):
        return "group", chat_id
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        return "user", user_id
    if isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id > 0:
        return "user", chat_id
    return None


def _idempotency_key(scope_type: str, scope_id: int, plan_code: str) -> str:
    """Return the deterministic checkout key for one scope and plan.

    Re-running ``/subscribe`` therefore reuses the same hosted page instead of
    creating a second pending invoice, which is what students expect after a
    dropped connection.
    """

    return f"checkout:{scope_type}:{scope_id}:{plan_code}"


async def _reply(context: Any, target: Any, text: str) -> None:
    """Send ``text`` to the chat behind ``target``, chunked for Telegram."""

    chat = getattr(target, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        return
    # Imported lazily: bot_handlers imports this module, so a module-level
    # import would create a cycle at import time.
    from src.bot_handlers import chunk_text

    for chunk in chunk_text(text):
        await context.bot.send_message(chat_id=chat_id, text=chunk)


def _engine(services: Any) -> BillingEngine:
    """Return the services' billing engine, building and caching it if absent.

    ``BotServices`` may not yet carry a ``billing`` attribute while other
    lanes land, so the engine falls back to the shared database and settings.
    Building is idempotent, and caching keeps one engine per composition root.
    """

    engine = getattr(services, "billing", None)
    if isinstance(engine, BillingEngine):
        return engine
    engine = BillingEngine(services.db, services.settings)
    try:
        services.billing = engine
    except (AttributeError, TypeError):  # pragma: no cover - frozen doubles
        pass
    return engine


async def _resolve_group_admin(update: Any, context: Any) -> bool:
    """Return whether the sender administers the current group.

    Telegram is the source of truth. Every failure (network error, private
    chat, missing ids) is treated as "not a group admin" so the command falls
    back to billing the individual user.
    """

    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    chat_id = getattr(chat, "id", None)
    user_id = getattr(user, "id", None)
    if not isinstance(chat_id, int) or not isinstance(user_id, int):
        return False
    try:
        member = await context.bot.get_chat_member(chat_id=chat_id, user_id=user_id)
    except Exception:  # noqa: BLE001 - any failure means "not an admin"
        return False
    status = str(getattr(member, "status", ""))
    status = str(getattr(status, "value", status)).lower()
    return status in {"creator", "administrator"}


async def cmd_pricing(update: Any, context: Any) -> None:
    """Handle ``/pricing``: list every plan in KHR and USD."""

    services = context.bot_data["services"]
    engine = _engine(services)
    settings: Settings = services.settings
    text = (
        f"{build_pricing_text(engine)}\n\n"
        f"Full comparison: {pricing_page_url(settings)}"
    )
    await _reply(context, update, text)


async def cmd_subscribe(update: Any, context: Any) -> None:
    """Handle ``/subscribe <plan>``: return a hosted checkout link.

    The link bills the private user, or the group when a group administrator
    runs the command there.
    """

    services = context.bot_data["services"]
    engine = _engine(services)
    args = [str(arg).strip() for arg in (context.args or []) if str(arg).strip()]

    if not args:
        plans = ", ".join(PLAN_CODES)
        await _reply(
            context,
            update,
            "Usage: /subscribe <plan>\n"
            f"Plans: {plans}\n"
            "Send /pricing to see prices in USD and riel.",
        )
        return

    requested = args[0].upper().replace("-", "_").replace(" ", "_")
    plan = engine.plan(requested)
    if plan is None:
        await _reply(
            context,
            update,
            f"Unknown plan \"{args[0]}\". Choose one of: {', '.join(PLAN_CODES)}.",
        )
        return
    plan_code = str(plan["code"])
    if plan_code == "FREE":
        await _reply(
            context,
            update,
            "The Free plan needs no payment: keep using JumnuyBot as you do today.",
        )
        return

    scope = subscription_scope(update, await _resolve_group_admin(update, context))
    if scope is None:
        await _reply(context, update, "Could not work out which account to bill.")
        return
    scope_type, scope_id = scope
    key = _idempotency_key(scope_type, scope_id, plan_code)

    url = await services.call(
        engine.checkout_url, scope_type, scope_id, plan_code, key
    )
    if not url:
        await _reply(
            context,
            update,
            "Checkout is not available for that plan right now. "
            "Please try again later or contact your administrator.",
        )
        return

    order = await services.call(engine.subscription, scope_type, scope_id)
    current = ""
    if order is not None:
        current = (
            f"\nCurrent plan: {order.get('plan_code')} "
            f"({order.get('status')}), paid until "
            f"{str(order.get('current_period_end') or '—')[:10]}."
        )
    await _reply(
        context,
        update,
        f"{plan['name']} ({plan_code}) for "
        f"{'this group' if scope_type == 'group' else 'your account'}\n"
        + "\n".join(_price_lines(plan))
        + f"{current}\n\n"
        f"Pay with ABA PayWay or KHQR:\n{url}\n"
        "Keep this link: reopening it shows the same invoice.",
    )


def sign_payload(body: bytes, secret: str) -> str:
    """Return the lowercase hex HMAC-SHA256 of ``body`` under ``secret``."""

    return hmac.new(
        str(secret).encode("utf-8"), bytes(body), hashlib.sha256
    ).hexdigest()


def _header_value(headers: Any, name: str) -> str:
    """Return header ``name`` from a mapping or list of pairs (case-insensitive)."""

    if headers is None:
        return ""
    target = name.lower()
    if hasattr(headers, "items"):
        try:
            for key, value in headers.items():
                if str(key).strip().lower() == target:
                    return str(value).strip()
        except Exception:  # pragma: no cover - exotic header containers
            return ""
        return ""
    try:
        for key, value in headers:
            if str(key).strip().lower() == target:
                return str(value).strip()
    except Exception:  # pragma: no cover - not a pair sequence
        return ""
    return ""


def _as_bytes(body: Any) -> bytes:
    """Return the raw request body as bytes, never raising.

    Only the raw form is used for signature verification: re-serialising a
    decoded object would change the bytes the provider signed.
    """

    if isinstance(body, bytes):
        return body
    if isinstance(body, bytearray):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    return b""


def verify_signature(body: Any, signature: str, secret: str) -> bool:
    """Return whether ``signature`` is the HMAC-SHA256 of ``body``.

    An empty secret, an empty signature or a non-ASCII signature is rejected
    outright so a misconfigured deployment cannot accept unsigned events.
    """

    if not secret or not signature:
        return False
    expected = sign_payload(_as_bytes(body), secret)
    try:
        return hmac.compare_digest(expected, str(signature).strip().lower())
    except (TypeError, ValueError):  # pragma: no cover - non-ASCII signature
        return False


def headers_provider(headers: Any) -> str:
    """Return the provider named by the ``X-Payway-Provider`` header, if any."""

    return _header_value(headers, "X-Payway-Provider")


def billing_webhook_handler(
    secret: str, engine: BillingEngine | None = None
) -> Callable[[Any, Any], Awaitable[tuple[int, dict[str, Any]]]]:
    """Build the provider webhook callable for a billing engine.

    Args:
        secret: Shared HMAC secret (``settings.payment_webhook_secret``).
        engine: Engine that applies the event idempotently. Omitted only when
            the caller verifies signatures before wiring storage; without it
            a correctly signed event is answered ``503`` instead of being
            acknowledged, so the provider retries rather than losing a sale.

    Returns:
        An async ``(request_json, headers) -> (status_code, body)`` callable.
        It is deliberately framework-agnostic: ``request_json`` must be the raw
        request body (``bytes`` or ``str``) the provider signed, and ``headers``
        may be a mapping or a ``(name, value)`` sequence.
    """

    async def handler(request_json: Any, headers: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(request_json, (bytes, bytearray, str)):
            # A decoded object has no signed byte form, so its signature cannot
            # be checked. Frameworks must hand over the raw body.
            return 400, {"ok": False, "error": "raw_body_required"}

        signature = _header_value(headers, SIGNATURE_HEADER)
        if not verify_signature(request_json, signature, secret):
            # Refuse before touching the engine: an unsigned event must not
            # even be recorded as seen, or a valid retry would be swallowed.
            return 401, {"ok": False, "error": "invalid_signature"}

        try:
            payload = json.loads(_as_bytes(request_json).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, {"ok": False, "error": "invalid_json"}
        if not isinstance(payload, Mapping):
            return 400, {"ok": False, "error": "invalid_payload"}

        provider = str(payload.get("provider") or headers_provider(headers)).strip()
        event_id = str(
            payload.get("event_id") or payload.get("id") or ""
        ).strip()
        if not provider or not event_id:
            return 400, {"ok": False, "error": "missing_event_id"}

        if engine is None:
            return 503, {"ok": False, "error": "billing_not_configured"}

        result = engine.handle_webhook(
            provider, event_id, dict(payload), signature_valid=True
        )
        if not result.get("ok"):
            # 422 keeps a malformed-but-authentic event retryable by the
            # provider instead of silently acknowledging it.
            return 422, result
        return 200, result

    return handler
