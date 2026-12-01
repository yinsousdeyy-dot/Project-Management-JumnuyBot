"""Tests for urgency scoring and the AI second opinion (personal assistant).

All AI interaction goes through a fake client, so every test is offline and
deterministic.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from src.config import Settings
from src.deadline_parser import ParsedDeadline
from src.urgency import UrgencyAnalyzer, UrgencyVerdict, parse_ai_verdict

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)


class FakeClient:
    """Stand-in for :class:`~src.announcement_summary.RayuClient`.

    Records prompts and returns a canned reply, or raises when ``error`` is
    set, which is how the fallback path is exercised.
    """

    def __init__(self, reply: str = "", error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.reply


def _offline_settings(**overrides: object) -> Settings:
    """Return settings with no API key unless a test overrides it."""

    return Settings(**overrides)  # type: ignore[arg-type]


def _analyzer(client: object | None = None, **overrides: object) -> UrgencyAnalyzer:
    """Build an analyzer with a fixed reference instant."""

    return UrgencyAnalyzer(_offline_settings(**overrides), client=client, now=NOW)


# ---------------------------------------------------------------------------
# Heuristic: deadlines
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("offset", "expected_priority", "expected_score"),
    [
        (timedelta(hours=1), "critical", 3.0),
        (timedelta(hours=6), "critical", 3.0),
        (timedelta(hours=12), "high", 2.0),
        (timedelta(hours=24), "high", 2.0),
        (timedelta(hours=48), "normal", 1.0),
        (timedelta(hours=72), "normal", 1.0),
        (timedelta(days=7), "low", 0.0),
    ],
)
def test_deadline_windows_map_to_priorities(
    offset: timedelta, expected_priority: str, expected_score: float
) -> None:
    verdict = _analyzer().analyze("Essay", deadline=NOW + offset)

    assert verdict.priority == expected_priority
    assert verdict.score == expected_score
    assert verdict.used_ai is False


def test_overdue_deadline_is_critical() -> None:
    verdict = _analyzer().analyze("Essay", deadline=NOW - timedelta(hours=2))

    assert verdict.priority == "critical"
    assert verdict.urgent is True
    assert verdict.should_call is True


def test_deadline_accepts_parsed_deadline_and_iso_string() -> None:
    parsed = ParsedDeadline(
        due_at=NOW + timedelta(hours=2),
        label="2026-11-30 12:00",
        has_time=True,
        confidence="high",
        source_text="today 12:00",
    )
    iso = (NOW + timedelta(hours=2)).isoformat()

    from_parsed = _analyzer().analyze("Essay", deadline=parsed)
    from_iso = _analyzer().analyze("Essay", deadline=iso)

    assert from_parsed.priority == from_iso.priority == "critical"
    assert from_parsed.score == from_iso.score


def test_unparseable_deadline_string_is_ignored() -> None:
    verdict = _analyzer().analyze("Essay", deadline="not-a-date")

    assert verdict.priority == "low"
    assert verdict.reason == "no urgency signals"


# ---------------------------------------------------------------------------
# Heuristic: keywords and flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "asap please",
        "do it immediately",
        "this is an emergency",
        "cannot wait",
        "can't wait any longer",
        "due today",
        "last chance",
        "final call",
        "!!!",
    ],
)
def test_urgency_keywords_raise_the_score(text: str) -> None:
    verdict = _analyzer().analyze("Task", text=text)

    assert verdict.score >= 1.5
    assert "urgency words" in verdict.reason


def test_important_keywords_are_a_weaker_signal() -> None:
    verdict = _analyzer().analyze("Interview", text="bring your CV")

    assert verdict.score > 0
    assert "importance words" in verdict.reason


def test_urgent_flag_reaches_high_without_deadline() -> None:
    verdict = _analyzer().analyze("Something", urgent_flag=True)

    assert verdict.priority == "high"
    assert verdict.urgent is True
    assert verdict.should_call is False


def test_urgent_flag_plus_tight_deadline_is_call_worthy() -> None:
    verdict = _analyzer().analyze(
        "Something", deadline=NOW + timedelta(hours=3), urgent_flag=True
    )

    assert verdict.priority == "critical"
    assert verdict.should_call is True


def test_important_flag_adds_a_small_score() -> None:
    plain = _analyzer().analyze("Task")
    flagged = _analyzer().analyze("Task", important_flag=True)

    assert flagged.score > plain.score
    assert "flagged important" in flagged.reason


def test_combined_signals_are_capped() -> None:
    verdict = _analyzer().analyze(
        "urgent asap emergency now today !!!",
        text="important must exam quiz interview payment deadline submit presentation",
        deadline=NOW - timedelta(hours=1),
        urgent_flag=True,
        important_flag=True,
    )

    assert verdict.priority == "critical"
    assert verdict.score <= 10.0


# ---------------------------------------------------------------------------
# should_call gating
# ---------------------------------------------------------------------------


def test_should_call_requires_escalation_enabled() -> None:
    verdict = _analyzer(call_escalation_enabled=False).analyze(
        "Essay", deadline=NOW + timedelta(hours=1)
    )

    assert verdict.priority == "critical"
    assert verdict.should_call is False


def test_should_call_false_for_high_priority() -> None:
    verdict = _analyzer().analyze("Essay", deadline=NOW + timedelta(hours=12))

    assert verdict.priority == "high"
    assert verdict.should_call is False


# ---------------------------------------------------------------------------
# AI opinion
# ---------------------------------------------------------------------------


def test_ai_verdict_is_used_when_available() -> None:
    client = FakeClient('{"priority": "critical", "urgent": true, "reason": "exam"}')
    verdict = _analyzer(client).analyze("Quiz")

    assert verdict.used_ai is True
    assert verdict.priority == "critical"
    assert verdict.reason == "exam"
    assert len(client.prompts) == 1


def test_ai_reply_with_code_fences_is_tolerated() -> None:
    client = FakeClient(
        '```json\n{"priority": "high", "urgent": true, "reason": "soon"}\n```'
    )
    verdict = _analyzer(client).analyze("Task")

    assert verdict.used_ai is True
    assert verdict.priority == "high"


def test_ai_reply_with_leading_prose_is_tolerated() -> None:
    client = FakeClient('Sure: {"priority": "high", "urgent": false, "reason": "ok"}')
    verdict = _analyzer(client).analyze("Task")

    assert verdict.used_ai is True
    assert verdict.priority == "high"


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "no json at all",
        "{not valid json}",
        '{"priority": "unknown", "urgent": true}',
        '{"urgent": true}',
        "[]",
    ],
)
def test_unusable_ai_reply_falls_back_to_heuristic(reply: str) -> None:
    verdict = _analyzer(FakeClient(reply)).analyze(
        "Essay", deadline=NOW + timedelta(hours=12)
    )

    assert verdict.used_ai is False
    assert verdict.priority == "high"


def test_ai_exception_falls_back_to_heuristic() -> None:
    client = FakeClient(error=RuntimeError("gateway down"))
    verdict = _analyzer(client).analyze("Essay", deadline=NOW + timedelta(hours=1))

    assert verdict.used_ai is False
    assert verdict.priority == "critical"


def test_ai_can_escalate_but_not_downgrade() -> None:
    downgrade = FakeClient('{"priority": "low", "urgent": false, "reason": "meh"}')
    escalation = FakeClient('{"priority": "critical", "urgent": true, "reason": "go"}')

    assertive = _analyzer().analyze("Essay", deadline=NOW + timedelta(hours=3))
    talked_down = _analyzer(downgrade).analyze(
        "Essay", deadline=NOW + timedelta(hours=3)
    )
    pushed_up = _analyzer(escalation).analyze("Errand")

    assert assertive.priority == "critical"
    assert talked_down.priority == "critical"
    assert talked_down.reason == "deadline within 6 hours"
    assert pushed_up.priority == "critical"


def test_ai_cannot_downgrade_explicit_urgent_flag() -> None:
    downgrade = FakeClient('{"priority": "low", "urgent": false, "reason": "relax"}')
    verdict = _analyzer(downgrade).analyze("Task", urgent_flag=True)

    assert verdict.used_ai is True
    assert verdict.priority in {"critical", "high"}
    assert verdict.urgent is True


def test_ai_is_skipped_without_an_api_key() -> None:
    verdict = _analyzer(client=None).analyze("Task")

    assert verdict.used_ai is False


def test_analyzer_builds_a_client_when_key_present(monkeypatch) -> None:
    created: list[dict[str, object]] = []

    class RecordingClient:
        def __init__(self, api_key: str, base_url: str, model: str) -> None:
            created.append(
                {"api_key": api_key, "base_url": base_url, "model": model}
            )

        def complete(self, prompt: str) -> str:
            return '{"priority": "high", "urgent": false, "reason": "ok"}'

    import src.announcement_summary as summary

    monkeypatch.setattr(summary, "RayuClient", RecordingClient)
    analyzer = UrgencyAnalyzer(
        Settings(rayu_api_key="test-key", rayu_model="test-model"), now=NOW
    )

    verdict = analyzer.analyze("Task")

    assert created == [
        {
            "api_key": "test-key",
            "base_url": "https://gateway.rayucode.com/v1",
            "model": "test-model",
        }
    ]
    assert verdict.used_ai is True


def test_prompt_contains_task_details() -> None:
    client = FakeClient('{"priority": "normal", "urgent": false, "reason": "fine"}')
    _analyzer(client).analyze(
        "Lab report",
        text="submit the lab report",
        deadline=NOW + timedelta(days=4),
        urgent_flag=False,
    )

    prompt = client.prompts[0]
    assert "Lab report" in prompt
    assert "submit the lab report" in prompt
    assert "2026-12-04" in prompt


# ---------------------------------------------------------------------------
# parse_ai_verdict helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            '{"priority": "CRITICAL", "urgent": true, "reason": "now"}',
            ("critical", True, "now"),
        ),
        (
            '{"priority": "low", "urgent": "yes", "reason": "later"}',
            ("low", True, "later"),
        ),
        (
            '{"priority": "normal", "urgent": 0}',
            ("normal", False, ""),
        ),
    ],
)
def test_parse_ai_verdict_accepts_variants(
    reply: str, expected: tuple[str, bool, str]
) -> None:
    assert parse_ai_verdict(reply) == expected


def test_parse_ai_verdict_rejects_non_json() -> None:
    assert parse_ai_verdict("plain text") is None
    assert parse_ai_verdict(None) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Verdict dataclass
# ---------------------------------------------------------------------------


def test_verdict_is_frozen_with_expected_fields() -> None:
    verdict = _analyzer().analyze("Task")

    assert isinstance(verdict, UrgencyVerdict)
    assert set(field.name for field in dataclasses.fields(verdict)) == {
        "urgent",
        "priority",
        "score",
        "reason",
        "should_call",
        "used_ai",
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        verdict.priority = "low"  # type: ignore[misc]
