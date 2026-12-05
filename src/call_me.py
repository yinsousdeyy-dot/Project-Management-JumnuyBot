"""Per-user opt-in phone numbers with one-time-code verification (SCRUM-47).

The bot used to dial one globally configured ``OWNER_PHONE_NUMBER`` for every
task. That is wrong for a shared class bot: it leaks one person's number into
every reply, and nobody else can opt in. This module replaces it with an
explicit, per-user, verified opt-in flow:

* ``/callme <phone>`` -- validate and normalise the number, store it
  **unverified**, and send a six-digit one-time code;
* ``/verify <code>`` -- confirm the code within ten minutes and mark the
  number verified (only verified numbers are ever dialled);
* ``/stopcalls`` -- delete the stored row, which also removes consent.

The module is deliberately free of Telegram imports so it is fully testable
offline. Handlers translate updates into the plain functions below and send
whatever ``reply`` text comes back. Nothing here touches the network: in a real
deployment the OTP would be delivered by SMS, so for now the code is returned
to the caller and a masked hint is logged instead.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from src.config import Database, Settings

__all__ = [
    "OTP_TABLE_SQL",
    "OTP_TTL_MINUTES",
    "ensure_otp_table",
    "handle_callme",
    "handle_stopcalls",
    "handle_verify",
    "mask_phone",
    "normalize_phone",
]

logger = logging.getLogger(__name__)

#: How long a generated one-time code stays valid.
OTP_TTL_MINUTES = 10

#: Accepted country codes. The pilot serves Cambodian and US/Canada numbers;
#: anything else is rejected rather than dialled blind.
_ALLOWED_PREFIXES: tuple[str, ...] = ("+855", "+1")

#: E.164: ``+``, a non-zero country code and 7-15 digits in total.
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")

#: One-time codes live beside the phone table. Created lazily rather than in
#: ``TABLE_SCHEMA`` because the flow owns it and it holds no long-lived state.
OTP_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS phone_otps (
        user_id INTEGER PRIMARY KEY,
        code TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
"""


def _utc_now() -> datetime:
    """Return the current instant as an aware UTC datetime."""

    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    """Return ``moment`` as a second-precision ISO-8601 UTC string."""

    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def ensure_otp_table(db: Database) -> None:
    """Create the ``phone_otps`` table when it does not exist yet."""

    db.execute(OTP_TABLE_SQL)


def normalize_phone(phone_text: Any) -> str:
    """Return ``phone_text`` as an E.164 string, or ``""`` when invalid.

    Spaces, dashes, dots and parentheses are stripped so ``+855 12 345 678``
    and ``+855-12-345-678`` both normalise to ``+85512345678``. A leading
    ``00`` is treated as the international prefix. Numbers must start with an
    allowed country code and match E.164's 7-15 digit shape.
    """

    raw = str(phone_text or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[\s\-().]", "", raw)
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        # A bare national number is ambiguous across countries, so it needs an
        # explicit country code rather than a guess.
        return ""
    if not _E164_RE.match(cleaned):
        return ""
    if not cleaned.startswith(_ALLOWED_PREFIXES):
        return ""
    return cleaned


def mask_phone(phone_e164: str) -> str:
    """Return a private-by-default rendering such as ``+8551****678``."""

    text = str(phone_e164 or "")
    if len(text) <= 6:
        return text
    return f"{text[:5]}****{text[-3:]}"


def _reply(text: str, **extra: Any) -> dict[str, Any]:
    """Build a result mapping with ``ok`` defaulting to ``False``."""

    payload: dict[str, Any] = {"ok": extra.pop("ok", False), "reply": text}
    payload.update(extra)
    return payload


def _generate_code() -> str:
    """Return a cryptographically random six-digit code."""

    return f"{secrets.randbelow(1_000_000):06d}"


def handle_callme(
    user_id: int,
    phone_text: Any,
    db: Database,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Store an opt-in number unverified and issue a one-time code.

    Args:
        user_id: Telegram id of the user opting in.
        phone_text: Raw text after ``/callme``; spaces and dashes are accepted.
        db: Shared storage; the phone table and OTP table live there.
        settings: Unused today, accepted so handlers can pass their settings
            without a special case (and for future SMS configuration).

    Returns:
        ``{"ok": bool, "reply": str, "phone": str|None, "code": str|None}``.
        The code is included so tests (and, for now, a log hint) can complete
        verification without an SMS gateway.
    """

    del settings  # reserved for a future SMS provider configuration
    phone = normalize_phone(phone_text)
    if not phone:
        return _reply(
            "That does not look like a phone number. Send /callme +85512345678 "
            "(E.164: a +, country code and 7-15 digits).",
            phone=None,
            code=None,
        )

    db.set_user_phone(int(user_id), phone, verified=False)
    ensure_otp_table(db)
    code = _generate_code()
    expires_at = _iso(_utc_now() + timedelta(minutes=OTP_TTL_MINUTES))
    db.execute(
        """
        INSERT INTO phone_otps (user_id, code, expires_at)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            code = excluded.code,
            expires_at = excluded.expires_at
        """,
        (int(user_id), code, expires_at),
    )

    logger.info("Verification code issued for %s", mask_phone(phone))
    return _reply(
        f"Reply /verify {code} to confirm.",
        ok=True,
        phone=phone,
        code=code,
    )


def handle_verify(user_id: int, code: Any, db: Database) -> dict[str, Any]:
    """Mark the stored number verified when ``code`` matches and is fresh.

    Args:
        user_id: Telegram id of the user confirming.
        code: The six-digit code the user sent after ``/verify``.
        db: Shared storage.

    Returns:
        ``{"ok": bool, "reply": str}``. An expired or mismatched code leaves
        the number unverified and explains what to do next.
    """

    row = db.get_user_phone(int(user_id))
    if row is None or not str(row.get("phone_e164") or "").strip():
        return _reply(
            "No number to verify. Send /callme <phone> first.",
        )

    if not row.get("verified_at") and not _otp_matches(db, int(user_id), code):
        return _reply("That code is wrong or expired. Send /callme again.")

    db.verify_user_phone(int(user_id))
    db.execute("DELETE FROM phone_otps WHERE user_id = ?", (int(user_id),))
    return _reply(
        f"Number verified: {mask_phone(str(row.get('phone_e164') or ''))}. "
        "Critical tasks can now call you.",
        ok=True,
        phone=str(row.get("phone_e164") or ""),
    )


def _otp_matches(db: Database, user_id: int, code: Any) -> bool:
    """Return whether ``code`` is the live, unexpired code for ``user_id``."""

    text = str(code or "").strip()
    if not text:
        return False
    ensure_otp_table(db)
    rows = db.query(
        "SELECT code, expires_at FROM phone_otps WHERE user_id = ?", (user_id,)
    )
    if not rows:
        return False
    stored = str(rows[0].get("code") or "")
    expires_at = str(rows[0].get("expires_at") or "")
    if not stored or not secrets.compare_digest(stored, text):
        return False
    try:
        expiry = datetime.fromisoformat(expires_at)
    except (TypeError, ValueError):
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return _utc_now() <= expiry


def handle_stopcalls(user_id: int, db: Database) -> dict[str, Any]:
    """Delete a user's number and consent, returning a confirmation reply."""

    removed = db.delete_user_phone(int(user_id))
    ensure_otp_table(db)
    db.execute("DELETE FROM phone_otps WHERE user_id = ?", (int(user_id),))
    if not removed:
        return _reply(
            "No number was stored, so calls are already off.",
            ok=True,
            removed=False,
        )
    return _reply(
        "Your number was removed and call escalation is off. "
        "Use /callme <phone> to opt in again.",
        ok=True,
        removed=True,
    )
