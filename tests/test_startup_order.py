"""Startup-order and clean-failure tests for the live entrypoint.

These tests pin the two behaviours a live boot exposed:

* a missing ``TELEGRAM_BOT_TOKEN`` must fail *before* the health server binds
  a port, and
* that failure must be one log line plus a non-zero exit code, never a raw
  traceback.

Everything here is offline: no network, no real token, and every entrypoint
call is a recorder.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src import main_bot, telegram_bot
from src.config import Settings
from src.telegram_bot import missing_token_message

_REPO_ROOT = Path(__file__).resolve().parents[1]

#: Obvious non-secret placeholder; deliberately not token-shaped.
_TEST_TOKEN = "test-token-placeholder"


def _settings(token: str = "") -> Settings:
    """Return offline settings carrying ``token`` and an in-memory database."""

    return Settings(telegram_bot_token=token, database_path=":memory:")


class _FakeServer:
    """Health-server stand-in recording its shutdown handshake."""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def shutdown(self) -> None:
        self.events.append("shutdown")

    def server_close(self) -> None:
        self.events.append("server_close")


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the ERROR records captured so far."""

    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_missing_token_message_blank_and_set() -> None:
    """The helper reports a blank token and stays silent for a usable one."""

    assert missing_token_message(_settings()) == telegram_bot._MISSING_TOKEN_MESSAGE
    assert missing_token_message(_settings("   ")) == telegram_bot._MISSING_TOKEN_MESSAGE
    assert missing_token_message(_settings(_TEST_TOKEN)) is None


def test_missing_token_message_never_contains_the_token() -> None:
    """The fixed message names the variable but leaks no secret value."""

    token = "123456789:AAF-placeholder-never-a-real-secret-value"
    message = missing_token_message(_settings())

    assert message is not None
    assert "TELEGRAM_BOT_TOKEN" in message
    assert token not in message
    assert _TEST_TOKEN not in message


def test_missing_token_message_is_exported() -> None:
    """The helper is part of the public module surface."""

    assert "missing_token_message" in telegram_bot.__all__


def test_missing_token_skips_health_server_and_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A blank token exits 2 without binding a port or polling."""

    caplog.set_level(logging.ERROR)
    calls: list[str] = []

    def _health_must_not_start(settings: object) -> None:
        raise AssertionError("start_health_server was called without a token")

    monkeypatch.setattr(main_bot, "load_settings", lambda: _settings())
    monkeypatch.setattr(main_bot, "start_health_server", _health_must_not_start)
    monkeypatch.setattr(main_bot, "run", lambda: calls.append("run"))

    assert main_bot.main() == 2
    assert calls == []

    errors = _errors(caplog)
    assert len(errors) == 1
    assert errors[0].getMessage() == telegram_bot._MISSING_TOKEN_MESSAGE


def test_health_server_starts_before_run_and_stops_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a token, the health server starts first and closes in ``finally``."""

    events: list[str] = []
    server = _FakeServer(events)

    def _start(settings: object) -> _FakeServer:
        events.append("health_start")
        return server

    monkeypatch.setattr(main_bot, "load_settings", lambda: _settings(_TEST_TOKEN))
    monkeypatch.setattr(main_bot, "start_health_server", _start)
    monkeypatch.setattr(main_bot, "run", lambda: events.append("run"))

    assert main_bot.main() == 0
    assert events == ["health_start", "run", "shutdown", "server_close"]


def test_health_server_closes_when_run_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing runner still releases the health server."""

    events: list[str] = []
    server = _FakeServer(events)

    monkeypatch.setattr(main_bot, "load_settings", lambda: _settings(_TEST_TOKEN))
    monkeypatch.setattr(main_bot, "start_health_server", lambda settings: server)

    def _boom() -> None:
        events.append("run")
        raise RuntimeError("x")

    monkeypatch.setattr(main_bot, "run", _boom)

    assert main_bot.main() == 1
    assert events == ["run", "shutdown", "server_close"]


def test_run_exception_logs_one_clean_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected runner failure is one message-only ERROR, not a traceback."""

    caplog.set_level(logging.ERROR)
    monkeypatch.setattr(main_bot, "load_settings", lambda: _settings(_TEST_TOKEN))
    monkeypatch.setattr(main_bot, "start_health_server", lambda settings: None)
    monkeypatch.setattr(
        main_bot, "run", lambda: (_ for _ in ()).throw(RuntimeError("x"))
    )

    assert main_bot.main() == 1

    errors = _errors(caplog)
    assert len(errors) == 1
    assert errors[0].getMessage() == "x"
    assert errors[0].exc_info is None


def test_keyboard_interrupt_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl-C is not swallowed by the clean-error handler."""

    monkeypatch.setattr(main_bot, "load_settings", lambda: _settings(_TEST_TOKEN))
    monkeypatch.setattr(main_bot, "start_health_server", lambda settings: None)

    def _interrupt() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(main_bot, "run", _interrupt)

    with pytest.raises(KeyboardInterrupt):
        main_bot.main()


def test_system_exit_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """``SystemExit`` raised by the runner is passed through untouched."""

    monkeypatch.setattr(main_bot, "load_settings", lambda: _settings(_TEST_TOKEN))
    monkeypatch.setattr(main_bot, "start_health_server", lambda settings: None)

    def _exit() -> None:
        raise SystemExit(7)

    monkeypatch.setattr(main_bot, "run", _exit)

    with pytest.raises(SystemExit) as excinfo:
        main_bot.main()
    assert excinfo.value.code == 7


def test_entrypoint_blank_token_is_one_json_line_with_exit_two() -> None:
    """The real process exits 2 with one JSON line and no traceback or port."""

    env = dict(os.environ)
    # An explicitly blank value wins over .env: load_dotenv does not override.
    env["TELEGRAM_BOT_TOKEN"] = ""
    env["JSON_LOGS"] = "1"
    env["HEALTH_PORT"] = "18099"

    result = subprocess.run(
        [sys.executable, "-m", "src.main_bot"],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 2
    assert "Traceback" not in result.stderr
    assert "Health server listening" not in result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["level"] == "ERROR"
    assert payload["message"] == telegram_bot._MISSING_TOKEN_MESSAGE
