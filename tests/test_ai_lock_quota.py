"""Concurrency and AI-quota coverage for D-05 and D-08.

Two production defects motivated these tests:

* **D-05** -- :meth:`BotServices.call` held one global lock while a network
  call ran, so a slow gateway request stalled every other chat's database and
  search work. The tests below prove that AI/Twilio bound methods bypass the
  lock, that a bounded timeout degrades to ``None``, and that the routing is
  backwards compatible for ordinary callables.
* **D-08** -- hosted-model calls were neither metered nor rate limited. The
  tests cover the ``usage_events`` table, the daily counter, the quota check
  and the ``on_usage`` callback wired into :class:`RayuClient`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
from datetime import datetime, timezone
from typing import Any

import pytest

from src.ai_usage import DEFAULT_AI_DAILY_QUOTA, UsageMeter
from src.announcement_summary import AnnouncementSummarizer, RayuClient
from src.bot_services import BotServices, _is_network, build_services
from src.call_escalation import CallEscalator
from src.config import Database, Settings, load_settings
from src.models import Message
from src.study_assistant import StudyAssistant
from src.urgency import UrgencyAnalyzer

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db() -> Any:
    """Provide an isolated in-memory database."""

    database = Database(":memory:")
    try:
        yield database
    finally:
        database.close()


@pytest.fixture()
def offline_settings() -> Settings:
    """Settings with no API key: building services stays network-free."""

    return Settings(
        telegram_bot_token="",
        rayu_api_key="",
        database_path=":memory:",
        admin_user_ids=(1,),
        bot_username="testbot",
    )


@pytest.fixture()
def services(db: Database, offline_settings: Settings) -> BotServices:
    """Provide a fully wired ``BotServices`` on the isolated database."""

    return build_services(offline_settings, db=db)


# ---------------------------------------------------------------------------
# D-05 -- network calls bypass the database lock
# ---------------------------------------------------------------------------


def test_is_network_detects_ai_and_twilio_bound_methods(services: BotServices) -> None:
    """Only bound methods of the gateway/Twilio services count as network."""

    assert services.urgency is not None
    assert services.calls is not None
    assert services.study is not None

    assert _is_network(services.summarizer.summarize) is True
    assert _is_network(services.urgency.analyze) is True
    assert _is_network(services.study.explain_concept) is True
    assert _is_network(services.calls.place_call) is True

    # Storage/search work keeps the lock: it touches the shared connection.
    assert _is_network(services.db.upsert_user) is False
    assert _is_network(services.search.search) is False
    assert _is_network(lambda: None) is False


def test_call_net_does_not_block_concurrent_database_work(
    services: BotServices,
) -> None:
    """A slow network call must not serialize a concurrent DB call (D-05).

    The fake network function blocks for a quarter second; the database call
    must win the race even though it starts second. Under the old single-lock
    implementation the DB call could only start after the slow call released
    the lock.
    """

    order: list[str] = []

    def slow_network() -> str:
        order.append("network-start")
        time.sleep(0.25)
        order.append("network-end")
        return "gateway-answer"

    async def scenario() -> tuple[str, Any]:
        network_task = asyncio.create_task(services.call_net(slow_network))
        # Yield once so the network task enters its worker thread first.
        await asyncio.sleep(0)
        await services.call(services.db.list_assignments)
        db_finished_while_network_ran = "network-end" not in order
        db_position = "db-early" if db_finished_while_network_ran else "db-late"
        return db_position, await network_task

    db_position, network_result = asyncio.run(scenario())

    assert db_position == "db-early"
    assert network_result == "gateway-answer"
    assert order == ["network-start", "network-end"]


def test_call_routes_ai_bound_methods_to_call_net(
    db: Database, offline_settings: Settings
) -> None:
    """``call`` transparently sends AI service methods through ``call_net``.

    The injected transport raises if it is ever invoked; only the routing and
    the untouched lock matter here. Proving the lock stays untouched is done
    by replacing it with a sentinel that would explode on acquire.
    """

    built = build_services(offline_settings, db=db)
    assert built.urgency is not None

    class ExplodingLock:
        def acquire(self) -> bool:
            raise AssertionError("AI calls must not take the database lock")

        def release(self) -> None:  # pragma: no cover - never reached
            raise AssertionError("AI calls must not take the database lock")

    built.lock = ExplodingLock()  # type: ignore[assignment]

    verdict = asyncio.run(built.call(built.urgency.analyze, "Task title"))

    assert verdict.used_ai is False
    assert verdict.priority in {"critical", "high", "normal", "low"}


def test_call_net_returns_none_on_timeout(
    db: Database, offline_settings: Settings
) -> None:
    """A call exceeding ``ai_timeout_seconds`` yields ``None`` and logs."""

    quick = dataclasses.replace(offline_settings, ai_timeout_seconds=0.05)
    built = build_services(quick, db=db)

    def too_slow() -> str:
        time.sleep(0.4)
        return "late"

    result = asyncio.run(built.call_net(too_slow))

    assert result is None


def test_call_serializes_plain_database_work(
    services: BotServices,
) -> None:
    """Ordinary callables still run under the single connection lock."""

    active = {"now": 0, "peak": 0}
    guard = threading.Lock()

    def tracked() -> int:
        with guard:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        time.sleep(0.02)
        with guard:
            active["now"] -= 1
        return 1

    async def scenario() -> list[int]:
        return await asyncio.gather(
            services.call(tracked),
            services.call(tracked),
            services.call(tracked),
        )

    assert asyncio.run(scenario()) == [1, 1, 1]
    # The threading lock must serialize these, so peak concurrency is one.
    assert active["peak"] == 1


# ---------------------------------------------------------------------------
# D-05 -- configuration
# ---------------------------------------------------------------------------


def test_ai_settings_have_defaults_and_env_loaders() -> None:
    """The AI timeout and quota are configurable via the environment."""

    defaults = load_settings({})
    assert defaults.ai_timeout_seconds == 45
    assert defaults.ai_daily_quota_per_user == 60

    configured = load_settings(
        {"AI_TIMEOUT_SECONDS": "12", "AI_DAILY_QUOTA_PER_USER": "7"}
    )
    assert configured.ai_timeout_seconds == 12
    assert configured.ai_daily_quota_per_user == 7

    # Junk falls back instead of raising.
    broken = load_settings(
        {"AI_TIMEOUT_SECONDS": "soon", "AI_DAILY_QUOTA_PER_USER": "lots"}
    )
    assert broken.ai_timeout_seconds == 45
    assert broken.ai_daily_quota_per_user == 60


def test_build_services_wires_a_usage_meter(services: BotServices) -> None:
    """Composition root exposes the meter and passes it to AI services."""

    assert isinstance(services.usage, UsageMeter)
    assert services.usage.quota == 60
    assert services.summarizer.usage is services.usage
    assert services.urgency is not None
    assert services.urgency.usage is services.usage
    assert services.study is not None
    assert services.study.usage is services.usage


# ---------------------------------------------------------------------------
# D-08 -- usage meter
# ---------------------------------------------------------------------------


def test_usage_meter_creates_table_and_records_events(db: Database) -> None:
    """``record`` persists one row with every metered field."""

    meter = UsageMeter(db, Settings())
    row_id = meter.record(
        42,
        -1001,
        "announcement_summary",
        tokens_in=10,
        tokens_out=20,
        cost_minor=3,
        model="test-model",
        occurred_at="2026-12-05T10:00:00+00:00",
    )

    assert row_id > 0
    rows = meter.events(42, "2026-12-05")
    assert len(rows) == 1
    assert rows[0]["user_id"] == 42
    assert rows[0]["group_id"] == -1001
    assert rows[0]["kind"] == "announcement_summary"
    assert rows[0]["model"] == "test-model"
    assert rows[0]["tokens_in"] == 10
    assert rows[0]["tokens_out"] == 20
    assert rows[0]["cost_minor"] == 3


def test_usage_meter_counts_only_the_requested_day(db: Database) -> None:
    """``daily_count`` is scoped to one user and one calendar date."""

    meter = UsageMeter(db, Settings())
    meter.record(7, 0, "urgency", occurred_at="2026-12-04T23:59:59+00:00")
    meter.record(7, 0, "urgency", occurred_at="2026-12-05T00:00:01+00:00")
    meter.record(7, 0, "urgency", occurred_at="2026-12-05T23:00:00+00:00")
    meter.record(8, 0, "urgency", occurred_at="2026-12-05T12:00:00+00:00")

    assert meter.daily_count(7, "2026-12-05") == 2
    assert meter.daily_count(7, "2026-12-04") == 1
    assert meter.daily_count(8, "2026-12-05") == 1
    assert meter.daily_count(9, "2026-12-05") == 0


def test_usage_meter_enforces_the_daily_quota(db: Database) -> None:
    """``allow`` flips to a reason once the configured quota is consumed."""

    settings = Settings(ai_daily_quota_per_user=2)
    meter = UsageMeter(db, settings)
    now = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
    day = "2026-12-05T09:00:00+00:00"

    assert meter.allow(5, now) == (True, "")

    meter.record(5, 0, "urgency", occurred_at=day)
    assert meter.allow(5, now) == (True, "")

    meter.record(5, 0, "urgency", occurred_at=day)
    allowed, reason = meter.allow(5, now)

    assert allowed is False
    assert "Daily AI limit reached" in reason
    assert "2" in reason
    # Another user keeps their own allowance.
    assert meter.allow(6, now) == (True, "")


def test_usage_meter_non_positive_quota_disables_the_cap(db: Database) -> None:
    """A quota of zero or less means unlimited, for local development."""

    meter = UsageMeter(db, Settings(ai_daily_quota_per_user=0))
    for _ in range(3):
        meter.record(11, 0, "study_assistant")

    assert meter.allow(11) == (True, "")


def test_usage_meter_defaults_quota_without_settings(db: Database) -> None:
    """Omitting settings falls back to the documented default allowance."""

    meter = UsageMeter(db)

    assert meter.quota == DEFAULT_AI_DAILY_QUOTA == 60


# ---------------------------------------------------------------------------
# D-08 -- on_usage wiring
# ---------------------------------------------------------------------------


def test_rayu_client_calls_on_usage_with_token_estimates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful response reports ``len(text) // 4`` for prompt and answer."""

    captured: dict[str, Any] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": "A" * 40}}]}

    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse()

    monkeypatch.setattr("src.announcement_summary.requests.post", fake_post)

    seen: list[tuple[int, int]] = []
    client = RayuClient(
        api_key="secret-key",
        base_url="https://rayu.example.invalid/v1",
        model="test-model",
        on_usage=lambda tokens_in, tokens_out: seen.append((tokens_in, tokens_out)),
    )
    prompt = "P" * 80

    assert client.complete(prompt) == "A" * 40
    assert seen == [(20, 10)]
    assert captured["timeout"] == 30


def test_rayu_client_skips_on_usage_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raised HTTP error must not report usage, and the error propagates."""

    import requests as requests_module

    class ErrorResponse:
        def raise_for_status(self) -> None:
            raise requests_module.HTTPError("500 Server Error")

    monkeypatch.setattr(
        "src.announcement_summary.requests.post",
        lambda *args, **kwargs: ErrorResponse(),
    )

    seen: list[tuple[int, int]] = []
    client = RayuClient(
        "key",
        "https://rayu.example.invalid/v1",
        "test-model",
        on_usage=lambda tokens_in, tokens_out: seen.append((tokens_in, tokens_out)),
    )

    with pytest.raises(requests_module.HTTPError):
        client.complete("prompt")
    assert seen == []


def test_rayu_client_stores_max_retries_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``max_retries`` is reserved state; one attempt is still made."""

    attempts: list[int] = []

    class OkResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": "ok"}}]}

    def fake_post(*args: Any, **kwargs: Any) -> OkResponse:
        attempts.append(1)
        return OkResponse()

    monkeypatch.setattr("src.announcement_summary.requests.post", fake_post)
    client = RayuClient(
        "key", "https://rayu.example.invalid/v1", "test-model", max_retries=3
    )

    assert client.max_retries == 3
    assert client.complete("prompt") == "ok"
    assert len(attempts) == 1


def test_summarizer_usage_hook_records_built_client_calls(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The summarizer's internally built client meters into ``usage_events``."""

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": "AI summary [1]"}}]}

    monkeypatch.setattr(
        "src.announcement_summary.requests.post",
        lambda *args, **kwargs: FakeResponse(),
    )

    settings = Settings(rayu_api_key="test-key", rayu_model="test-model")
    meter = UsageMeter(db, settings)
    summarizer = AnnouncementSummarizer(settings, db, usage=meter)

    result = summarizer.summarize(
        [
            Message(
                chat_id=1,
                message_id=1,
                text="Exam moves to Friday.",
                date="2026-12-05T10:00:00+00:00",
            )
        ]
    )

    assert result["used_ai"] is True
    rows = meter.events(0, datetime.now(timezone.utc).date().isoformat())
    assert len(rows) == 1
    assert rows[0]["kind"] == "announcement_summary"
    assert rows[0]["tokens_in"] > 0


def test_urgency_usage_hook_records_calls(db: Database) -> None:
    """``UrgencyAnalyzer`` meters a successful AI verdict."""

    class FakeClient:
        def complete(self, prompt: str) -> str:
            return '{"priority": "high", "urgent": false, "reason": "soon"}'

    meter = UsageMeter(db, Settings())
    analyzer = UrgencyAnalyzer(Settings(), client=FakeClient(), usage=meter)

    verdict = analyzer.analyze("Lab report", text="submit tomorrow")

    assert verdict.used_ai is True
    rows = meter.events(0, datetime.now(timezone.utc).date().isoformat())
    assert len(rows) == 1
    assert rows[0]["kind"] == "urgency"
    assert rows[0]["tokens_in"] > 0
    assert rows[0]["tokens_out"] > 0


def test_study_assistant_usage_hook_records_calls(db: Database) -> None:
    """``StudyAssistant`` meters a successful AI explanation."""

    class FakeClient:
        def complete(self, prompt: str) -> str:
            return "An AVL tree rebalances itself using rotations."

    settings = Settings(database_path=":memory:")
    meter = UsageMeter(db, settings)
    assistant = StudyAssistant(db, settings, client=FakeClient(), usage=meter)

    answer = assistant.explain_concept("AVL trees")

    assert "AVL" in answer
    rows = meter.events(0, datetime.now(timezone.utc).date().isoformat())
    assert len(rows) == 1
    assert rows[0]["kind"] == "study_assistant"
    assert rows[0]["tokens_in"] > 0


def test_usage_meter_failure_never_breaks_ai_services(db: Database) -> None:
    """A broken meter degrades silently; the user still gets an answer."""

    class BrokenMeter:
        def record(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("storage is down")

    class FakeClient:
        def complete(self, prompt: str) -> str:
            return '{"priority": "normal", "urgent": false, "reason": "fine"}'

    analyzer = UrgencyAnalyzer(Settings(), client=FakeClient(), usage=BrokenMeter())

    verdict = analyzer.analyze("Read chapter 3")

    assert verdict.used_ai is True


def test_existing_constructors_work_without_usage() -> None:
    """Every constructor keeps its previous signature working."""

    settings = Settings(rayu_api_key="")

    assert UrgencyAnalyzer(settings).usage is None
    assert CallEscalator(settings).settings is settings
    assert AnnouncementSummarizer(settings).usage is None
    with Database(":memory:") as database:
        assert StudyAssistant(database, settings).usage is None
