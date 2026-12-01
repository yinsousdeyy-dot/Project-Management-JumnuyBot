"""Tests for the optional Twilio call escalation (personal assistant).

Every test injects a fake transport, so nothing here opens a socket or needs
real Twilio credentials.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from src.call_escalation import CallEscalator, CallResult, build_call_message
from src.config import Settings

#: Obvious placeholders with the full Twilio shape so ``enabled()`` is true.
CONFIGURED = Settings(
    twilio_account_sid="AC00000000000000000000000000000000",
    twilio_auth_token="test-auth-token",
    twilio_from_number="+15550001111",
    owner_phone_number="+15550002222",
)


class FakeTransport:
    """Records calls and returns a canned ``(status, payload)`` tuple."""

    def __init__(
        self,
        status: int = 201,
        payload: Any = None,
        error: Exception | None = None,
    ) -> None:
        self.status = status
        self.payload = {"sid": "CA123"} if payload is None else payload
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        url: str,
        auth: tuple[str, str],
        data: dict[str, str],
        timeout: int,
    ) -> tuple[int, Any]:
        self.calls.append(
            {"url": url, "auth": auth, "data": data, "timeout": timeout}
        )
        if self.error is not None:
            raise self.error
        return self.status, self.payload


# ---------------------------------------------------------------------------
# Configuration gating
# ---------------------------------------------------------------------------


def test_default_settings_are_not_enabled() -> None:
    assert CallEscalator(Settings()).enabled() is False


@pytest.mark.parametrize(
    "missing",
    [
        "twilio_account_sid",
        "twilio_auth_token",
        "twilio_from_number",
        "owner_phone_number",
    ],
)
def test_each_missing_value_disables_calls(missing: str) -> None:
    values = {
        "twilio_account_sid": CONFIGURED.twilio_account_sid,
        "twilio_auth_token": CONFIGURED.twilio_auth_token,
        "twilio_from_number": CONFIGURED.twilio_from_number,
        "owner_phone_number": CONFIGURED.owner_phone_number,
    }
    values[missing] = ""

    assert CallEscalator(Settings(**values)).enabled() is False


def test_whitespace_only_value_disables_calls() -> None:
    settings = Settings(
        twilio_account_sid="   ",
        twilio_auth_token="token",
        twilio_from_number="+15550001111",
        owner_phone_number="+15550002222",
    )

    assert CallEscalator(settings).enabled() is False


def test_fully_configured_is_enabled() -> None:
    assert CallEscalator(CONFIGURED).enabled() is True


# ---------------------------------------------------------------------------
# Dry run
# ---------------------------------------------------------------------------


def test_unconfigured_call_is_a_dry_run_without_network() -> None:
    transport = FakeTransport()
    escalator = CallEscalator(Settings(), transport=transport)

    result = escalator.place_call("Please check your tasks")

    assert result == CallResult(
        placed=False,
        provider="dry-run",
        detail="call escalation is not configured",
    )
    assert transport.calls == []


# ---------------------------------------------------------------------------
# Successful call
# ---------------------------------------------------------------------------


def test_configured_call_posts_to_twilio() -> None:
    transport = FakeTransport(status=201, payload={"sid": "CA999"})
    escalator = CallEscalator(CONFIGURED, transport=transport)

    result = escalator.place_call("Dinner is burning")

    assert result.placed is True
    assert result.provider == "twilio"
    assert result.call_sid == "CA999"
    assert result.detail == "call queued"

    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == (
        "https://api.twilio.com/2010-04-01/Accounts/"
        f"{CONFIGURED.twilio_account_sid}/Calls.json"
    )
    assert call["auth"] == (
        CONFIGURED.twilio_account_sid,
        CONFIGURED.twilio_auth_token,
    )
    assert call["timeout"] == 15
    assert call["data"]["To"] == CONFIGURED.owner_phone_number
    assert call["data"]["From"] == CONFIGURED.twilio_from_number
    assert call["data"]["Twiml"].startswith("<Response><Say>")
    assert call["data"]["Twiml"].endswith("</Say></Response>")


def test_to_number_override_is_used() -> None:
    transport = FakeTransport()
    escalator = CallEscalator(CONFIGURED, transport=transport)

    escalator.place_call("hello", to_number="+15550003333")

    assert transport.calls[0]["data"]["To"] == "+15550003333"


def test_twiml_content_is_xml_escaped() -> None:
    transport = FakeTransport()
    escalator = CallEscalator(CONFIGURED, transport=transport)

    escalator.place_call("Tom & Jerry <3")

    twiml = transport.calls[0]["data"]["Twiml"]
    assert "&amp;" in twiml
    assert "&lt;" in twiml
    assert "Tom & Jerry" not in twiml


def test_missing_sid_in_payload_is_tolerated() -> None:
    transport = FakeTransport(status=200, payload={"status": "queued"})
    escalator = CallEscalator(CONFIGURED, transport=transport)

    result = escalator.place_call("hello")

    assert result.placed is True
    assert result.call_sid == ""


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 429, 500])
def test_non_2xx_response_is_not_placed(status: int) -> None:
    transport = FakeTransport(status=status, payload={"message": "nope"})
    escalator = CallEscalator(CONFIGURED, transport=transport)

    result = escalator.place_call("hello")

    assert result.placed is False
    assert result.provider == "twilio"
    assert result.call_sid == ""
    assert str(status) in result.detail


def test_rejection_detail_leaks_no_secrets() -> None:
    transport = FakeTransport(
        status=401,
        payload={
            "message": f"bad token {CONFIGURED.twilio_auth_token}",
        },
    )
    escalator = CallEscalator(CONFIGURED, transport=transport)

    result = escalator.place_call("hello")

    assert CONFIGURED.twilio_auth_token not in result.detail
    assert CONFIGURED.twilio_account_sid not in result.detail
    assert "api.twilio.com" not in result.detail


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ConnectionError("refused"), "call failed: ConnectionError"),
        (TimeoutError("slow"), "call failed: TimeoutError"),
        (ValueError("bad"), "call failed: ValueError"),
    ],
)
def test_transport_exception_is_reported_by_type(
    error: Exception, expected: str
) -> None:
    escalator = CallEscalator(CONFIGURED, transport=FakeTransport(error=error))

    result = escalator.place_call("hello")

    assert result.placed is False
    assert result.provider == "twilio"
    assert result.detail == expected


def test_non_dict_payload_with_success_status() -> None:
    transport = FakeTransport(status=201, payload="<xml/>")
    escalator = CallEscalator(CONFIGURED, transport=transport)

    result = escalator.place_call("hello")

    assert result.placed is True
    assert result.call_sid == ""


# ---------------------------------------------------------------------------
# build_call_message
# ---------------------------------------------------------------------------


def test_build_call_message_from_mapping() -> None:
    message = build_call_message(
        {"title": "Submit the essay", "due_date": "2026-12-04 17:00"}
    )

    assert "Submit the essay" in message
    assert "2026-12-04 17:00" in message
    assert "<" not in message


def test_build_call_message_from_plain_string() -> None:
    message = build_call_message("Pay the tuition fee")

    assert "Pay the tuition fee" in message


def test_build_call_message_includes_verdict_reason() -> None:
    class Verdict:
        reason = "deadline within 6 hours"

    message = build_call_message({"title": "Quiz"}, verdict=Verdict())

    assert "deadline within 6 hours" in message


def test_build_call_message_escapes_xml() -> None:
    message = build_call_message({"title": "A & B <urgent>"})

    assert "&amp;" in message
    assert "&lt;urgent&gt;" in message


def test_build_call_message_is_truncated() -> None:
    message = build_call_message("x" * 5000)

    assert len(message) <= 600


def test_build_call_message_handles_empty_title() -> None:
    message = build_call_message({})

    assert "a task" in message


def test_call_result_is_frozen() -> None:
    result = CallResult(placed=False, provider="dry-run", detail="x")

    assert dataclasses.fields(result)[0].name == "placed"
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.placed = True  # type: ignore[misc]
