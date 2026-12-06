"""Framework-free health reporting for the live worker (Phase A).

Nothing here imports a web framework: the readiness report is a plain
dictionary, the JSON rendering is :mod:`json`, and the HTTP surface is the
standard library's :class:`http.server`. That keeps the worker image small and
lets the same checks be reused from tests, the admin console or a one-off CLI.

Health model
------------
``status`` is one of:

* ``"ok"`` -- the database answers, the schema exists and the scheduler is
  available (and, when a tick is reported, it is recent);
* ``"degraded"`` -- the database is fine but a background component is
  missing or stale, so user-visible features such as reminders may lag;
* ``"down"`` -- the database cannot be queried or has no schema, so the bot
  cannot serve anyone.

``/health/live`` answers 200 whenever the process is serving. ``/health/ready``
is the honest one: it returns 503 whenever the worker cannot do its job.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from src import __version__
from src.config import load_settings

__all__ = [
    "TICK_STALE_SECONDS",
    "HealthProbe",
    "collect_health",
    "handle_health",
    "last_tick_at",
    "record_tick",
    "render_json",
    "serve_health",
    "start_health_server",
]

logger = logging.getLogger(__name__)

#: A reported scheduler tick older than this marks the worker degraded. The
#: reminder job runs every 60 seconds, so five minutes means several misses.
TICK_STALE_SECONDS = 300

_SCHEMA_QUERY = (
    "SELECT name FROM sqlite_master "
    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
)

#: Latest scheduler tick seen by this process. The JobQueue writes it from the
#: event loop; the health server reads it from its own thread. A single
#: immutable ``datetime`` reference is replaced atomically under CPython, so
#: the lock only keeps the compare-and-set from losing an out-of-order write.
_last_tick: datetime | None = None
_last_tick_lock = threading.Lock()


def record_tick(now: datetime | None = None) -> None:
    """Remember that the scheduler just ran a tick.

    Args:
        now: Tick time; defaults to the current UTC time. A value older than
            the stored one is ignored so two concurrent jobs can never move the
            registry backwards.
    """

    global _last_tick
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    with _last_tick_lock:
        if _last_tick is None or moment > _last_tick:
            _last_tick = moment


def last_tick_at() -> datetime | None:
    """Return the most recent recorded tick, or ``None`` before the first one."""

    with _last_tick_lock:
        return _last_tick


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def _job_queue_available() -> bool:
    """Return whether the APScheduler backend behind PTB's JobQueue is installed.

    ``python-telegram-bot[job-queue]`` pulls APScheduler in, and the worker
    needs it for reminders, follow-ups, automations and retention. A missing
    dependency is reported as degraded rather than crashing the process.
    """

    try:
        return importlib.util.find_spec("apscheduler") is not None
    except (ImportError, ValueError):  # pragma: no cover - defensive
        return False


def _calls_enabled(settings: Any) -> bool:
    """Return whether phone escalation is switched on *and* fully configured.

    Mirrors :meth:`src.call_escalation.CallEscalator.enabled` without importing
    it, so the health module stays dependency-free.
    """

    if not bool(getattr(settings, "call_escalation_enabled", False)):
        return False
    return all(
        str(getattr(settings, name, "") or "").strip()
        for name in (
            "twilio_account_sid",
            "twilio_auth_token",
            "twilio_from_number",
            "owner_phone_number",
        )
    )


def _ai_configured(settings: Any) -> bool:
    """Return whether a Rayu gateway key is present."""

    return bool(str(getattr(settings, "rayu_api_key", "") or "").strip())


def _tick_age_seconds(last_tick_at: datetime | str | None) -> int | None:
    """Return whole seconds since ``last_tick_at``, or ``None`` when unknown.

    Naive datetimes are interpreted as UTC, matching the rest of the codebase.
    Unparseable strings return ``None`` instead of raising.
    """

    if last_tick_at is None:
        return None
    moment: datetime | None
    if isinstance(last_tick_at, str):
        try:
            moment = datetime.fromisoformat(last_tick_at.replace("Z", "+00:00"))
        except ValueError:
            return None
    elif isinstance(last_tick_at, datetime):
        moment = last_tick_at
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - moment).total_seconds()))


def _status_for(
    *,
    db_ok: bool,
    schema_tables: int,
    job_queue: bool,
    last_tick_age_seconds: int | None,
) -> str:
    """Derive the overall status from the individual checks."""

    if not db_ok or schema_tables <= 0:
        return "down"
    if not job_queue:
        return "degraded"
    if last_tick_age_seconds is not None and last_tick_age_seconds > TICK_STALE_SECONDS:
        return "degraded"
    return "ok"


def collect_health(
    db: Any,
    settings: Any,
    *,
    last_tick_at: datetime | str | None = None,
) -> dict[str, Any]:
    """Collect a readiness report without ever raising.

    Args:
        db: A :class:`src.config.Database`-like object exposing ``query(sql)``.
            A closed, missing or corrupt handle yields ``status="down"``.
        settings: Runtime settings, read defensively so partial test doubles
            work too.
        last_tick_at: Optional time of the last scheduler tick, as a
            ``datetime`` or ISO-8601 string. ``None`` means "not reported".

    Returns:
        A dictionary with ``status``, ``checks``, ``version`` and ``timestamp``.
    """

    db_ok = False
    schema_tables = 0
    try:
        schema_tables = len(db.query(_SCHEMA_QUERY))
        db_ok = True
    except Exception:  # noqa: BLE001 - a health check must never raise
        logger.debug("Health check could not query the database", exc_info=True)

    tick_age = _tick_age_seconds(last_tick_at)
    job_queue = _job_queue_available()
    checks: dict[str, Any] = {
        "db": db_ok,
        "schema_tables": schema_tables,
        "job_queue": job_queue,
        "last_tick_age_seconds": tick_age,
        "calls_enabled": _calls_enabled(settings),
        "ai_configured": _ai_configured(settings),
    }
    return {
        "status": _status_for(
            db_ok=db_ok,
            schema_tables=schema_tables,
            job_queue=job_queue,
            last_tick_age_seconds=tick_age,
        ),
        "checks": checks,
        "version": str(__version__),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def render_json(report: dict[str, Any]) -> str:
    """Render ``report`` as a single-line JSON document."""

    return json.dumps(report, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# Read-only probe used by the HTTP runner
# ---------------------------------------------------------------------------


class _ReadOnlyDatabase:
    """Minimal ``Database``-shaped adapter over a read-only SQLite connection.

    The health server must never create or migrate a database, so it opens the
    file with ``mode=ro``. A missing file therefore fails the check instead of
    silently producing an empty schema.
    """

    def __init__(self, path: str) -> None:
        self.path = path

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        if not self.path or self.path == ":memory:":
            raise RuntimeError("No on-disk database to check")
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
        finally:
            conn.close()


def _probe(db_path: str) -> dict[str, Any]:
    """Build a fresh readiness report for ``db_path`` (never raises)."""

    try:
        settings: Any = load_settings()
    except Exception:  # noqa: BLE001 - a malformed environment is not fatal
        settings = None
    return collect_health(
        _ReadOnlyDatabase(db_path), settings, last_tick_at=last_tick_at()
    )


class HealthProbe:
    """Cache one readiness report per database file.

    A readiness probe usually arrives every few seconds, and both Docker's
    ``HEALTHCHECK`` and a load balancer can hit it concurrently. Re-running the
    SQLite check on every request would be wasteful, so the report is reused
    for ``poll_seconds``. Each server owns its own probe, which keeps two
    workers (for example the bot and the admin console) from sharing state.
    """

    def __init__(self, db_path: str = "", poll_seconds: float = 30) -> None:
        self.db_path = str(db_path)
        self.poll_seconds = float(poll_seconds)
        self._lock = threading.Lock()
        self._report: dict[str, Any] | None = None
        self._built_at = 0.0

    def report(self) -> dict[str, Any]:
        """Return the current report, rebuilding it when the cache expired."""

        with self._lock:
            fresh = (
                self._report is not None
                and (time.monotonic() - self._built_at) < self.poll_seconds
            )
            if fresh:
                return dict(self._report)  # type: ignore[arg-type]
            report = _probe(self.db_path)
            self._report = report
            self._built_at = time.monotonic()
            return report


def _live_report() -> dict[str, Any]:
    """Return the liveness body: the process is up by definition."""

    return {
        "status": "ok",
        "checks": {},
        "version": str(__version__),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _request_path(request: Any) -> str:
    """Extract a normalised path from a handler, a URL string or ``None``."""

    raw = getattr(request, "path", request)
    if not isinstance(raw, str):
        return ""
    return urlsplit(raw).path.rstrip("/") or "/"


def handle_health(request: Any) -> tuple[int, str]:
    """Answer one health request without a web framework.

    Args:
        request: An object exposing ``path`` (such as a
            :class:`http.server.BaseHTTPRequestHandler`) or a raw path string.
            When the object also exposes ``server.probe`` that probe supplies
            the readiness report; otherwise the report is built ad hoc.

    Returns:
        ``(status_code, body)`` where body is JSON. ``/health/live`` always
        returns 200, ``/health/ready`` returns 200 for ``ok`` and 503 for
        ``degraded``/``down``, and unknown paths return 404.
    """

    path = _request_path(request)
    if path == "/health/live":
        return 200, render_json(_live_report())
    if path == "/health/ready":
        probe = getattr(getattr(request, "server", None), "probe", None)
        report = probe.report() if probe is not None else _probe("")
        code = 200 if report.get("status") == "ok" else 503
        return code, render_json(report)
    return 404, render_json({"status": "not_found", "path": path})


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


class _HealthHandler(BaseHTTPRequestHandler):
    """Serve ``/health/live`` and ``/health/ready`` over plain HTTP."""

    server_version = "JumnuyBotHealth/1.0"

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        try:
            code, body = handle_health(self)
        except Exception:  # noqa: BLE001 - never let a probe kill the server
            logger.exception("Health request failed")
            code = 503
            body = render_json({"status": "down", "error": "internal error"})
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib name
        """Route access logs through the worker logger at DEBUG level."""

        logger.debug("health: " + format, *args)


class _HealthServer(ThreadingHTTPServer):
    """Threading server that owns one :class:`HealthProbe`."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], probe: HealthProbe) -> None:
        self.probe = probe
        super().__init__(address, _HealthHandler)


def serve_health(
    port: int, db_path: str, poll_seconds: float = 30
) -> ThreadingHTTPServer:
    """Start a health endpoint on ``port`` and return the running server.

    The server runs in a daemon thread, so a failing worker cannot be kept
    alive by it. Reports are cached for ``poll_seconds`` to keep request
    handling cheap and to avoid hammering SQLite from concurrent probes.

    Args:
        port: TCP port to bind on all interfaces (``0`` picks a free port).
        db_path: SQLite file to probe read-only.
        poll_seconds: Maximum age of a cached readiness report.

    Returns:
        The started :class:`ThreadingHTTPServer`; call ``shutdown()`` then
        ``server_close()`` to stop it.
    """

    server = _HealthServer(("0.0.0.0", int(port)), HealthProbe(db_path, poll_seconds))
    threading.Thread(
        target=server.serve_forever,
        name="jumnuybot-health",
        daemon=True,
    ).start()
    return server


def start_health_server(settings: Any) -> ThreadingHTTPServer | None:
    """Start the health endpoint when ``HEALTH_PORT`` asks for one.

    Args:
        settings: Runtime settings; ``database_path`` is the file to probe.

    Returns:
        The running server, or ``None`` when ``HEALTH_PORT`` is unset, blank,
        zero, invalid or the port cannot be bound. A monitoring sidecar must
        never prevent the bot from starting.
    """

    raw = str(os.environ.get("HEALTH_PORT", "")).strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        logger.warning("HEALTH_PORT=%r is not a number; health server disabled", raw)
        return None
    if port <= 0:
        return None
    try:
        server = serve_health(port, str(getattr(settings, "database_path", "")))
    except OSError:
        logger.exception("Could not start the health server on port %s", port)
        return None
    logger.info("Health server listening on port %s", port)
    return server
