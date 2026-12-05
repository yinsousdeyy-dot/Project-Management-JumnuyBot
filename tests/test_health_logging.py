"""Tests for the health and logging hardening layer (Phase A).

Everything here is offline and framework-free: in-memory databases, temporary
files and a loopback HTTP server bound to an ephemeral port. No external
network call is made and no real credential is used.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from src import health, logging_setup
from src.config import Database, Settings
from src.logging_setup import configure_logging, redact

_TEST_TOKEN = "987654321:AAHtest-token-that-is-long-enough-to-match"
_TEST_RAYU_KEY = "rayu_sk_live_x"


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """Restore the root logger so this module never leaks global state."""

    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    installed = logging_setup._installed_handler
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in handlers:
                root.removeHandler(handler)
        for handler in handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(level)
        logging_setup._installed_handler = installed


# ---------------------------------------------------------------------------
# collect_health / render_json
# ---------------------------------------------------------------------------


def _get_ok(url: str, timeout: float = 10.0) -> tuple[int, str]:
    """GET ``url`` and return ``(status, body)``; HTTP errors are not raised."""

    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return int(response.status), response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:  # 503 is a normal readiness answer
        return int(exc.code), exc.read().decode("utf-8")


def test_collect_health_on_fresh_database_is_ok(db: Database, settings: Settings) -> None:
    """A freshly initialized in-memory database reports ok with every check."""

    report = health.collect_health(db, settings)

    assert report["status"] == "ok"
    checks = report["checks"]
    assert checks["db"] is True
    assert checks["schema_tables"] >= 5
    assert checks["job_queue"] is True
    assert checks["last_tick_age_seconds"] is None
    assert checks["ai_configured"] is True
    assert isinstance(report["version"], str) and report["version"]
    # The timestamp is ISO-8601 UTC, so it parses back to an aware datetime.
    parsed = datetime.fromisoformat(report["timestamp"])
    assert parsed.tzinfo is not None


def test_collect_health_with_closed_database_is_down(
    db: Database, settings: Settings
) -> None:
    """A closed connection is reported as down instead of raising."""

    db.close()

    report = health.collect_health(db, settings)

    assert report["status"] == "down"
    assert report["checks"]["db"] is False
    assert report["checks"]["schema_tables"] == 0


def test_collect_health_with_stale_tick_is_degraded(
    db: Database, settings: Settings
) -> None:
    """A scheduler tick older than the staleness window degrades the report."""

    stale = datetime.now(timezone.utc) - timedelta(seconds=health.TICK_STALE_SECONDS + 60)

    report = health.collect_health(db, settings, last_tick_at=stale)

    assert report["status"] == "degraded"
    assert report["checks"]["last_tick_age_seconds"] >= health.TICK_STALE_SECONDS


def test_collect_health_accepts_iso_tick_string(db: Database, settings: Settings) -> None:
    """A recent ISO-8601 tick string keeps the report ok."""

    recent = datetime.now(timezone.utc).isoformat(timespec="seconds")

    report = health.collect_health(db, settings, last_tick_at=recent)

    assert report["status"] == "ok"
    assert isinstance(report["checks"]["last_tick_age_seconds"], int)


def test_render_json_round_trips(db: Database, settings: Settings) -> None:
    """render_json produces parseable single-line JSON."""

    rendered = health.render_json(health.collect_health(db, settings))
    parsed = json.loads(rendered)

    assert "\n" not in rendered
    assert parsed["status"] == "ok"
    assert set(parsed) == {"status", "checks", "version", "timestamp"}


def test_handle_health_returns_404_for_unknown_path() -> None:
    """Only the two documented paths are served."""

    code, body = health.handle_health(type("Req", (), {"path": "/nope"})())

    assert code == 404
    assert json.loads(body)["status"] == "not_found"


# ---------------------------------------------------------------------------
# Redaction and logging
# ---------------------------------------------------------------------------


def test_redact_masks_telegram_token_and_rayu_key() -> None:
    """Both secret shapes are replaced with *** while other text survives."""

    text = f"started with {_TEST_TOKEN} and {_TEST_RAYU_KEY} using model test-model"

    masked = redact(text)

    assert _TEST_TOKEN not in masked
    assert _TEST_RAYU_KEY not in masked
    assert "test-model" in masked
    assert masked.count("***") == 2


def test_redact_is_idempotent() -> None:
    """Redacting already-redacted text changes nothing."""

    once = redact(f"token={_TEST_TOKEN}")

    assert redact(once) == once


def test_configure_logging_json_emits_one_json_object_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    """JSON mode writes one parseable object with the documented keys."""

    configure_logging(level="INFO", json_logs=True)
    try:
        logging.getLogger("tests.health").info("hello %s", "world")
        line = capsys.readouterr().err.strip().splitlines()[-1]
        payload = json.loads(line)
    finally:
        configure_logging(level="INFO", json_logs=False)

    assert payload["level"] == "INFO"
    assert payload["name"] == "tests.health"
    assert payload["message"] == "hello world"
    assert set(payload) >= {"ts", "level", "name", "message"}
    assert "chat_id" not in payload
    assert datetime.fromisoformat(payload["ts"]).tzinfo is not None


def test_configure_logging_json_includes_optional_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """request_id / chat_id / user_id appear only when present on the record."""

    configure_logging(level="INFO", json_logs=True)
    try:
        logging.getLogger("tests.health").info(
            "with context", extra={"chat_id": 42, "user_id": 7}
        )
        payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    finally:
        configure_logging(level="INFO", json_logs=False)

    assert payload["chat_id"] == 42
    assert payload["user_id"] == 7
    assert "request_id" not in payload


def test_configure_logging_json_redacts_tokens(capsys: pytest.CaptureFixture[str]) -> None:
    """A token inside the log message never reaches the log stream."""

    configure_logging(level="INFO", json_logs=True)
    try:
        logging.getLogger("tests.health").info("connecting with %s", _TEST_TOKEN)
        payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    finally:
        configure_logging(level="INFO", json_logs=False)

    assert _TEST_TOKEN not in payload["message"]
    assert "***" in payload["message"]


def test_configure_logging_plain_preserves_legacy_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Plain mode keeps the exact pre-Phase-A layout."""

    configure_logging(level="INFO", json_logs=False)
    try:
        logging.getLogger("tests.legacy").info("legacy line")
        line = capsys.readouterr().err.strip().splitlines()[-1]
    finally:
        configure_logging(level="INFO", json_logs=False)

    # ``%(asctime)s %(levelname)s %(name)s: %(message)s`` -- the default
    # asctime is ``YYYY-MM-DD HH:MM:SS,mmm``, so it contains one space itself.
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} INFO tests\.legacy: legacy line",
        line,
    ), line


def test_configure_logging_reads_json_env_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """JSON_LOGS=1 switches to JSON when json_logs is left at None."""

    monkeypatch.setenv("JSON_LOGS", "1")
    configure_logging(level="INFO")
    try:
        logging.getLogger("tests.env").warning("env driven")
        payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    finally:
        monkeypatch.delenv("JSON_LOGS", raising=False)
        configure_logging(level="INFO", json_logs=False)

    assert payload["message"] == "env driven"
    assert payload["level"] == "WARNING"


def test_configure_logging_plain_redacts_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    """The plain formatter masks secrets too, not only the JSON one."""

    configure_logging(level="INFO", json_logs=False)
    try:
        logging.getLogger("tests.plain").info("key %s", _TEST_RAYU_KEY)
        line = capsys.readouterr().err.strip().splitlines()[-1]
    finally:
        configure_logging(level="INFO", json_logs=False)

    assert _TEST_RAYU_KEY not in line
    assert "***" in line


def test_json_formatter_keeps_traceback_in_message() -> None:
    """Exceptions are folded into ``message`` so the key set stays stable."""

    record = logging.LogRecord("tests.exc", logging.ERROR, __file__, 1, "failed", (), None)
    try:
        raise ValueError("boom")
    except ValueError:
        record.exc_info = sys.exc_info()

    payload = json.loads(logging_setup.JsonFormatter().format(record))

    assert "failed" in payload["message"]
    assert "ValueError: boom" in payload["message"]
    assert set(payload) == {"ts", "level", "name", "message"}


def test_json_formatter_redacts_secrets_in_tracebacks() -> None:
    """A token raised inside an exception never reaches the log line."""

    record = logging.LogRecord("tests.exc", logging.ERROR, __file__, 1, "call failed", (), None)
    try:
        raise ValueError(f"bad token {_TEST_TOKEN}")
    except ValueError:
        record.exc_info = sys.exc_info()

    payload = json.loads(logging_setup.JsonFormatter().format(record))

    assert _TEST_TOKEN not in payload["message"]
    assert "***" in payload["message"]


def test_plain_formatter_redacts_secrets_in_tracebacks() -> None:
    """The plain formatter masks a token that only appears in a traceback."""

    configure_logging(level="INFO", json_logs=False)
    record = logging.LogRecord("tests.exc", logging.ERROR, __file__, 1, "call failed", (), None)
    try:
        raise ValueError(f"bad key {_TEST_RAYU_KEY}")
    except ValueError:
        record.exc_info = sys.exc_info()

    formatted = logging.getLogger().handlers[-1].formatter.format(record)

    assert _TEST_RAYU_KEY not in formatted
    assert "***" in formatted
    assert "ValueError: bad key" in formatted


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


def test_start_health_server_returns_none_without_port(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """No HEALTH_PORT means no thread is started."""

    monkeypatch.delenv("HEALTH_PORT", raising=False)

    assert health.start_health_server(settings) is None


def test_start_health_server_returns_none_for_zero_port(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """HEALTH_PORT=0 explicitly disables the server."""

    monkeypatch.setenv("HEALTH_PORT", "0")

    assert health.start_health_server(settings) is None


def test_start_health_server_returns_none_for_invalid_port(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """A non-numeric HEALTH_PORT is ignored rather than fatal."""

    monkeypatch.setenv("HEALTH_PORT", "not-a-port")

    assert health.start_health_server(settings) is None


@pytest.fixture()
def live_servers(
    tmp_path: Any, settings: Settings
) -> Any:
    """Serve health endpoints for an empty file and a real database.

    Yields a pair of ``(server, url)`` tuples so the test can query both the
    degraded and the ok path, then shuts both down.
    """

    empty = tmp_path / "empty.db"
    empty.touch()
    real = tmp_path / "real.db"
    database = Database(str(real))
    database.execute("INSERT INTO users (user_id, timezone, alert_lead_minutes, created_at) VALUES (1, 'UTC', 60, '2026-01-01T00:00:00+00:00')")
    database.close()

    stale = health.serve_health(0, str(empty), poll_seconds=0)
    ready = health.serve_health(0, str(real), poll_seconds=0)
    try:
        yield (
            (stale, f"http://127.0.0.1:{stale.server_address[1]}"),
            (ready, f"http://127.0.0.1:{ready.server_address[1]}"),
        )
    finally:
        stale.shutdown()
        stale.server_close()
        ready.shutdown()
        ready.server_close()


def test_live_server_answers_liveness(live_servers: Any) -> None:
    """``/health/live`` is 200 whenever the process is serving."""

    (stale_server, stale_url), _ = live_servers

    code, body = _get_ok(f"{stale_url}/health/live")

    assert stale_server.daemon_threads is True
    assert code == 200
    assert json.loads(body)["status"] == "ok"


def test_live_server_answers_readiness(live_servers: Any) -> None:
    """``/health/ready`` is 200 for a healthy database and 503 otherwise."""

    (stale_server, stale_url), (ready_server, ready_url) = live_servers

    ready_code, ready_body = _get_ok(f"{ready_url}/health/ready")
    down_code, down_body = _get_ok(f"{stale_url}/health/ready")

    assert (ready_server.server_address[0], stale_server.server_address[0]) == (
        "0.0.0.0",
        "0.0.0.0",
    )
    assert ready_code == 200, ready_body
    assert json.loads(ready_body)["status"] == "ok"
    assert down_code == 503, down_body
    assert json.loads(down_body)["status"] == "down"


def test_serve_health_runs_in_a_daemon_thread(tmp_path: Any) -> None:
    """serve_health returns immediately with a live daemon thread."""

    path = tmp_path / "db.sqlite"
    Database(str(path)).close()

    server = health.serve_health(0, str(path), poll_seconds=1)
    try:
        running = [
            thread
            for thread in threading.enumerate()
            if thread.name == "jumnuybot-health"
        ]
        assert running and all(thread.daemon for thread in running)
        code, _ = _get_ok(f"http://127.0.0.1:{server.server_address[1]}/health/ready")
        assert code == 200
    finally:
        server.shutdown()
        server.server_close()


def test_health_probe_caches_within_its_window(tmp_path: Any) -> None:
    """Two reads inside the window return the same cached report."""

    path = tmp_path / "db.sqlite"
    Database(str(path)).close()
    probe = health.HealthProbe(str(path), poll_seconds=60)

    first = probe.report()
    second = probe.report()

    assert first == second
    assert first["status"] == "ok"


def test_health_probe_refreshes_after_the_window(tmp_path: Any) -> None:
    """A zero-length window rebuilds the report on every read."""

    path = tmp_path / "db.sqlite"
    Database(str(path)).close()
    probe = health.HealthProbe(str(path), poll_seconds=0)

    assert probe.report()["timestamp"] is not None
    assert probe._report is not None  # noqa: SLF001 - cache behaviour under test
    probe.report()
    assert probe._built_at > 0  # noqa: SLF001 - cache behaviour under test


def test_start_health_server_binds_a_real_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, settings: Settings
) -> None:
    """A configured HEALTH_PORT yields a server that answers on that port."""

    path = tmp_path / "db.sqlite"
    Database(str(path)).close()
    monkeypatch.setenv("HEALTH_PORT", "0")  # 0 must stay disabled...
    assert health.start_health_server(settings) is None

    # ...but an explicit free port is bound and served.
    probe = health.serve_health(0, str(path))
    port = int(probe.server_address[1])
    probe.shutdown()
    probe.server_close()
    monkeypatch.setenv("HEALTH_PORT", str(port))
    server = health.start_health_server(
        Settings(database_path=str(path))
    )
    try:
        assert server is not None
        code, body = _get_ok(f"http://127.0.0.1:{port}/health/live")
        assert code == 200, body
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


def test_start_health_server_reports_an_unbindable_port(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """A port already in use disables the server instead of crashing main()."""

    probe = health.serve_health(0, "")
    port = int(probe.server_address[1])
    monkeypatch.setenv("HEALTH_PORT", str(port))
    try:
        assert health.start_health_server(settings) is None
    finally:
        probe.shutdown()
        probe.server_close()
