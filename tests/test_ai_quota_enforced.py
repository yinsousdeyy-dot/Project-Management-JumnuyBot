"""Quota enforcement at the ``BotServices.call`` choke point (D-08).

:meth:`~src.ai_usage.UsageMeter.allow` existed but nothing ever called it, so
one user could run unbounded hosted-model requests. These tests pin the
enforcement contract:

* an AI-bound call under the daily allowance reaches the model;
* at the allowance the call is refused with a user-facing reply and the model
  is never contacted (the client spy stays empty);
* yesterday's events do not count against today (UTC days);
* a quota of ``0`` means unlimited;
* Twilio/phone calls are never quota-limited;
* a refusal is shaped the way each caller already reads its result.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from src.bot_services import BotServices, build_services
from src.config import Database, Settings

#: The user the quota is charged to.
USER_ID = 7001


class SpyClient:
    """A fake hosted model that records every prompt it is asked to answer."""

    def __init__(self, answer: str = "AI answer") -> None:
        self.answer = answer
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answer


@pytest.fixture()
def db() -> Any:
    """Provide an isolated in-memory database."""

    database = Database(":memory:")
    try:
        yield database
    finally:
        database.close()


def _services(
    db: Database, quota: int, client: SpyClient | None = None
) -> BotServices:
    """Build services with a fixed quota and an injected AI client spy."""

    settings = Settings(
        telegram_bot_token="",
        rayu_api_key="",
        database_path=":memory:",
        ai_daily_quota_per_user=quota,
    )
    return build_services(settings, db=db, summarizer_client=client)


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _yesterday() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()


def _seed_events(services: BotServices, day: str, count: int, hour: str = "01:00:00") -> None:
    """Record ``count`` usage events for ``USER_ID`` on ``day``."""

    assert services.usage is not None
    for _ in range(count):
        services.usage.record(
            USER_ID, 0, "study_assistant", occurred_at=f"{day}T{hour}+00:00"
        )


# ---------------------------------------------------------------------------
# (a) under quota -- the model is reached
# ---------------------------------------------------------------------------


def test_under_quota_ai_call_reaches_the_model(db: Database) -> None:
    """A user below the allowance gets a real answer and one metered event."""

    spy = SpyClient()
    services = _services(db, quota=3, client=spy)
    assert services.study is not None

    result = asyncio.run(
        services.call(
            services.study.explain_concept,
            "photosynthesis",
            None,
            owner_user_id=USER_ID,
            user_id=USER_ID,
        )
    )

    assert result == "AI answer"
    assert len(spy.prompts) == 1
    assert services.usage is not None
    assert services.usage.daily_count(USER_ID, _today()) == 1


# ---------------------------------------------------------------------------
# (b) at quota -- refusal without touching the model
# ---------------------------------------------------------------------------


def test_at_quota_ai_call_is_refused_without_touching_the_model(db: Database) -> None:
    """The quota is enforced before dispatch and a refusal is never recorded."""

    spy = SpyClient()
    services = _services(db, quota=2, client=spy)
    assert services.study is not None
    assert services.usage is not None
    _seed_events(services, _today(), 2)

    result = asyncio.run(
        services.call(
            services.study.explain_concept,
            "photosynthesis",
            None,
            owner_user_id=USER_ID,
            user_id=USER_ID,
        )
    )

    assert isinstance(result, str)
    assert "limit" in result.lower()
    assert "/subscribe" in result
    assert spy.prompts == []
    assert services.usage.daily_count(USER_ID, _today()) == 2


# ---------------------------------------------------------------------------
# (c) UTC day boundaries
# ---------------------------------------------------------------------------


def test_yesterdays_usage_does_not_count_against_today(db: Database) -> None:
    """Only events dated today (UTC) consume today's allowance."""

    spy = SpyClient()
    services = _services(db, quota=1, client=spy)
    assert services.study is not None
    _seed_events(services, _yesterday(), 5, hour="23:30:00")

    result = asyncio.run(
        services.call(
            services.study.explain_concept,
            "photosynthesis",
            None,
            owner_user_id=USER_ID,
            user_id=USER_ID,
        )
    )

    assert result == "AI answer"
    assert len(spy.prompts) == 1


# ---------------------------------------------------------------------------
# (d) zero means unlimited
# ---------------------------------------------------------------------------


def test_zero_quota_means_unlimited(db: Database) -> None:
    """A quota of 0 disables the cap entirely, as documented."""

    spy = SpyClient()
    services = _services(db, quota=0, client=spy)
    assert services.study is not None
    assert services.usage is not None
    assert services.usage.quota == 0
    _seed_events(services, _today(), 25)

    result = asyncio.run(
        services.call(
            services.study.explain_concept,
            "photosynthesis",
            None,
            owner_user_id=USER_ID,
            user_id=USER_ID,
        )
    )

    assert result == "AI answer"
    assert len(spy.prompts) == 1


# ---------------------------------------------------------------------------
# (e) non-AI network calls are exempt
# ---------------------------------------------------------------------------


def test_non_ai_network_calls_are_never_quota_limited(db: Database) -> None:
    """Twilio/phone escalation is not an AI feature and is never blocked."""

    services = _services(db, quota=1)
    assert services.calls is not None
    _seed_events(services, _today(), 5)

    result = asyncio.run(
        services.call(services.calls.place_call, "Critical task", None, user_id=USER_ID)
    )

    # Unconfigured Twilio returns a dry-run result; the point is that the call
    # was dispatched instead of being replaced by the quota reply.
    assert getattr(result, "provider", "") == "dry-run"
    assert getattr(result, "placed", True) is False


# ---------------------------------------------------------------------------
# Result shapes every caller already understands
# ---------------------------------------------------------------------------


def test_denied_summarizer_keeps_its_dict_contract(db: Database) -> None:
    """Dict-returning AI callers get ``reply``/``summary`` and no crash."""

    services = _services(db, quota=1)
    assert services.summarizer is not None
    _seed_events(services, _today(), 1)

    result = asyncio.run(
        services.call(services.summarizer.summarize_today, 1, user_id=USER_ID)
    )

    assert isinstance(result, dict)
    assert "limit" in str(result.get("reply")).lower()
    assert "limit" in str(result.get("summary")).lower()
    assert result["used_ai"] is False


def test_owner_user_id_attributes_the_quota_without_an_explicit_user_id(
    db: Database,
) -> None:
    """The private-chat study handlers pass ``owner_user_id``; that is enough."""

    spy = SpyClient()
    services = _services(db, quota=1, client=spy)
    assert services.study is not None
    _seed_events(services, _today(), 1)

    result = asyncio.run(
        services.call(
            services.study.explain_concept, "photosynthesis", None, owner_user_id=USER_ID
        )
    )

    assert isinstance(result, str)
    assert "limit" in result.lower()
    assert spy.prompts == []


def test_missing_user_id_keeps_dispatch_backwards_compatible(db: Database) -> None:
    """Without a user id the choke point cannot charge anyone and still runs."""

    spy = SpyClient()
    services = _services(db, quota=1, client=spy)
    assert services.study is not None
    _seed_events(services, _today(), 5)

    result = asyncio.run(services.call(services.study.explain_concept, "photosynthesis"))

    assert result == "AI answer"
    assert len(spy.prompts) == 1


def test_denied_list_returning_ai_callable_stays_iterable(db: Database) -> None:
    """``/mytasks`` iterates rows, so a refusal must still be a list of dicts."""

    services = _services(db, quota=1)
    assert services.study is not None
    _seed_events(services, _today(), 1)

    result = asyncio.run(
        services.call(services.study.list_my_tasks, USER_ID, user_id=USER_ID)
    )

    # A plain string would make the handler crash on ``row.get``.
    assert isinstance(result, list)
    assert result == []


def test_denied_urgency_verdict_skips_the_model_and_the_gate(db: Database) -> None:
    """The urgency hook is heuristic-only: no ``_ask_ai`` and no quota re-entry."""

    spy = SpyClient()
    services = _services(db, quota=1, client=spy)
    assert services.urgency is not None
    _seed_events(services, _today(), 1)

    verdict = asyncio.run(
        services.call(services.urgency.analyze, "Submit exam now", "", user_id=USER_ID)
    )

    assert verdict.used_ai is False
    # The heuristic still classifies: "exam", "submit" and "now" are hits.
    assert verdict.priority in {"critical", "high"}
    assert verdict.score > 0
    assert spy.prompts == []
