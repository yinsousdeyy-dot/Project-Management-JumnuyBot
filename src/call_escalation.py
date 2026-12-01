"""Optional phone call escalation for critical tasks (personal assistant).

When a task is genuinely critical and the owner has configured Twilio, the
assistant can ring them instead of waiting for the next chat message. The
module is conservative by design:

* without the four Twilio/owner values it returns a ``dry-run`` result and
  never touches the network, which keeps tests and fresh installs offline;
* only a single ``POST`` to Twilio's Calls endpoint is ever made, through an
  injectable ``transport`` so the whole path is testable without sockets;
* failure details never contain the account SID, auth token or any URL, so a
  log line cannot leak credentials.

This module does not decide *whether* a call is warranted. That is the
:class:`~src.urgency.UrgencyAnalyzer` verdict's job.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable
from xml.sax.saxutils import escape

import requests

from src.config import Settings

__all__ = ["CallEscalator", "CallResult", "build_call_message"]

#: Twilio's call creation endpoint template.
_TWILIO_CALLS_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json"

#: Upper bound on the spoken text embedded in TwiML.
_MAX_SPOKEN_CHARS = 600

#: Per-request timeout in seconds.
_TIMEOUT_SECONDS = 15

#: Transport signature: ``(url, auth, data, timeout) -> (status, payload)``.
Transport = Callable[[str, tuple[str, str], dict[str, str], int], tuple[int, Any]]


@dataclass(frozen=True)
class CallResult:
    """Outcome of a call escalation attempt.

    Attributes:
        placed: Whether the provider accepted the call.
        provider: ``"twilio"`` for a real attempt, ``"dry-run"`` when the
            integration is not configured.
        detail: Short human-readable explanation. Never contains secrets.
        call_sid: Provider call identifier when one was returned.
    """

    placed: bool
    provider: str
    detail: str
    call_sid: str = ""


def _xml_escape(text: str) -> str:
    """Escape ``text`` for safe inclusion in TwiML."""

    return escape(str(text))


def _spoken_text(text: str) -> str:
    """Collapse whitespace in ``text`` for speech."""

    return " ".join(str(text or "").split())


def _truncate(text: str, limit: int = _MAX_SPOKEN_CHARS) -> str:
    """Return ``text`` capped at ``limit`` characters with an ellipsis."""

    if len(text) <= limit:
        return text
    return text[: max(limit - 3, 0)].rstrip() + "..."


def build_call_message(task: Any, verdict: Any | None = None) -> str:
    """Build a short spoken sentence describing a task.

    Args:
        task: Task mapping (an assignment row) or any object with ``title``,
            ``due_date`` and ``owner_user_id`` attributes. A plain string is
            used as the title.
        verdict: Optional :class:`~src.urgency.UrgencyVerdict`, whose reason is
            appended when present.

    Returns:
        A single-sentence TwiML-safe string capped at 600 characters.
    """

    if isinstance(task, str):
        title = task
        due_date = ""
    elif isinstance(task, dict):
        title = str(task.get("title") or "")
        due_date = str(task.get("due_date") or "")
    else:
        title = str(getattr(task, "title", "") or "")
        due_date = str(getattr(task, "due_date", "") or "")

    title = _spoken_text(title) or "a task"
    parts = [f"This is JumnuyBot with a critical reminder about {title}."]
    if due_date:
        parts.append(f"It is due {_spoken_text(due_date)}.")
    reason = ""
    if verdict is not None:
        reason = _spoken_text(getattr(verdict, "reason", "") or "")
    if reason:
        parts.append(f"Reason: {reason}.")
    parts.append("Please check your Telegram messages.")
    return _xml_escape(_truncate(" ".join(parts)))


def _default_transport(
    url: str,
    auth: tuple[str, str],
    data: dict[str, str],
    timeout: int,
) -> tuple[int, Any]:
    """POST ``data`` to ``url`` with basic auth, returning status and payload.

    The payload is decoded JSON when possible and otherwise the raw text. This
    function is only reached when the integration is fully configured.
    """

    response = requests.post(url, auth=auth, data=data, timeout=timeout)
    try:
        payload: Any = response.json()
    except ValueError:
        payload = response.text
    return response.status_code, payload


class CallEscalator:
    """Place an outbound Twilio call for a critical task.

    Args:
        settings: Runtime settings supplying the Twilio credentials, the
            caller id and the owner's number.
        transport: Optional callable matching :data:`Transport`. Injected in
            tests so no socket is ever opened.
        now: Optional fixed reference instant, mainly for tests.
    """

    def __init__(
        self,
        settings: Settings,
        transport: Transport | None = None,
        now: datetime | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport if transport is not None else _default_transport
        self.now = now

    def enabled(self) -> bool:
        """Return whether every credential needed for a call is configured."""

        return all(
            str(getattr(self.settings, name, "") or "").strip()
            for name in (
                "twilio_account_sid",
                "twilio_auth_token",
                "twilio_from_number",
                "owner_phone_number",
            )
        )

    def place_call(
        self, message: str, to_number: str | None = None
    ) -> CallResult:
        """Speak ``message`` to the owner over the phone.

        Args:
            message: Speech text. It is XML-escaped and truncated for TwiML.
            to_number: Optional override for the destination number.

        Returns:
            A :class:`CallResult`. An unconfigured escalator returns a dry-run
            result without any network access. Provider or network failures
            return ``placed=False`` with a secret-free detail.
        """

        if not self.enabled():
            return CallResult(
                placed=False,
                provider="dry-run",
                detail="call escalation is not configured",
            )

        destination = str(to_number or self.settings.owner_phone_number).strip()
        spoken = _xml_escape(_truncate(_spoken_text(message)))
        twiml = f"<Response><Say>{spoken}</Say></Response>"
        url = _TWILIO_CALLS_URL.format(sid=self.settings.twilio_account_sid)
        auth = (self.settings.twilio_account_sid, self.settings.twilio_auth_token)
        data = {
            "To": destination,
            "From": self.settings.twilio_from_number,
            "Twiml": twiml,
        }

        try:
            status, payload = self.transport(url, auth, data, _TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - any transport failure is safe
            return CallResult(
                placed=False,
                provider="twilio",
                detail=f"call failed: {type(exc).__name__}",
            )

        call_sid = ""
        if isinstance(payload, dict):
            sid = payload.get("sid")
            call_sid = sid if isinstance(sid, str) else ""

        try:
            status_code = int(status)
        except (TypeError, ValueError):
            status_code = 0

        if not 200 <= status_code < 300:
            # Deliberately generic: provider bodies may echo request details.
            return CallResult(
                placed=False,
                provider="twilio",
                detail=f"twilio rejected the call (HTTP {status_code})",
            )

        return CallResult(
            placed=True,
            provider="twilio",
            detail="call queued",
            call_sid=call_sid,
        )
