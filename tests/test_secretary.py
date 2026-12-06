"""Offline tests for the secretary intent router.

Every case is deterministic: ``now`` is injected, storage is an in-memory
database, and no handler or network is involved.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from src import secretary
from src.bot_services import build_services
from src.config import Database, Settings, load_settings

USER = 500
NOW = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)
PHRASE = "remind me to reply to @dara about the lab report by friday"


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings for the secretary modules."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "default_timezone": "UTC",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_services() -> Any:
    """Build BotServices over an isolated in-memory database."""

    return build_services(make_settings(), db=Database(":memory:"))


def intent_for(
    text: str,
    *,
    db: Any = None,
    now: datetime = NOW,
    tz: str = "UTC",
    user_id: int = USER,
) -> secretary.Intent:
    """Run the router with the shared deterministic clock."""

    return secretary.detect_intent(
        text, now=now, tz=tz, user_id=user_id, db=db
    )


# ---------------------------------------------------------------------------
# Intent table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("meeting with Dara tomorrow 3pm", "task"),
        ("remind me to call Sok friday", "reminder"),
        (PHRASE, "follow_up"),
        ("every monday 8am send me this week's deadlines", "automation"),
        ("what's on this week", "list"),
        ("my tasks", "list"),
        ("today's tasks", "list"),
        ("upcoming", "list"),
        ("done", "done"),
        ("finished", "done"),
        ("dismiss", "dismiss"),
        ("reply", "reply"),
        ("snooze 2h", "snooze"),
        ("snooze tomorrow", "snooze"),
        ("what is photosynthesis", "chat"),
        ("ប្រឡងថ្ងៃសុក្រ", "task"),
        ("តើខ្ញុំមានអ្វី", "list"),
        ("hello there", "chat"),
        ("", "chat"),
    ],
)
def test_intent_table(text: str, kind: str) -> None:
    """Each phrase routes to exactly one deterministic intent kind."""

    assert intent_for(text).kind == kind


def test_meeting_carries_due_date_title_and_contact() -> None:
    """A meeting sentence becomes a task with a 3pm due date and a contact."""

    intent = intent_for("meeting with Dara tomorrow 3pm")

    assert intent.kind == "task"
    assert intent.title.lower().startswith("meeting")
    assert intent.due_at is not None
    assert intent.due_at.astimezone(timezone.utc) == NOW + timedelta(days=1, hours=8)
    assert intent.due_label
    assert intent.contact == {"display_name": "Dara"}


def test_reminder_strips_the_remind_me_prefix() -> None:
    """``remind me to`` is removed from the stored title."""

    intent = intent_for("remind me to call Sok friday")

    assert intent.kind == "reminder"
    assert intent.title == "call Sok"
    assert intent.due_at is not None
    assert intent.due_at.astimezone(timezone.utc).date() == datetime(
        2026, 12, 11, tzinfo=timezone.utc
    ).date()
    assert intent.contact == {"display_name": "Sok"}


def test_follow_up_phrase_wins_over_task_parsing() -> None:
    """The reply trigger is detected before the generic deadline parser."""

    intent = intent_for(PHRASE)

    assert intent.kind == "follow_up"
    assert intent.due_at is None


def test_automation_rule_is_parsed() -> None:
    """A recurring sentence carries the parsed rule."""

    intent = intent_for("every monday 8am send me this week's deadlines")

    assert intent.kind == "automation"
    assert isinstance(intent.rule, dict)
    assert intent.rule["trigger_kind"] == "cron"
    assert intent.rule["action_kind"] == "send_deadlines_week"


def test_khmer_exam_resolves_the_khmer_weekday() -> None:
    """Khmer weekday words are normalised before the deadline parser runs."""

    intent = intent_for("ប្រឡងថ្ងៃសុក្រ")

    assert intent.kind == "task"
    assert "ប្រឡង" in intent.title
    assert intent.due_at is not None
    assert intent.due_at.astimezone(timezone.utc).weekday() == 4  # Friday
    assert intent.lang == "km"


def test_khmer_question_is_a_list_request() -> None:
    """``តើខ្ញុំមានអ្វី`` asks what is on the user's plate."""

    intent = intent_for("តើខ្ញុំមានអ្វី")

    assert intent.kind == "list"
    assert intent.lang == "km"


def test_snooze_carries_the_target_instant() -> None:
    """A duration snooze is expressed as ``now + hours`` on the intent."""

    intent = intent_for("snooze 2h")

    assert intent.kind == "snooze"
    assert intent.due_at == NOW + timedelta(hours=2)


def test_snooze_targets_the_newest_active_follow_up() -> None:
    """When a follow-up is open, snooze carries its id."""

    services = make_services()
    manager = secretary.FollowUpManager(services.db, services.settings)
    row = manager.create_from_text(USER, PHRASE, NOW)

    intent = intent_for("snooze 2h", db=services.db)

    assert intent.target_id == row["id"]


def test_english_default_language() -> None:
    """Plain English text reports ``en``."""

    assert intent_for("my tasks").lang == "en"


def test_detector_never_raises_on_broken_input() -> None:
    """A ``None`` text and a junk database still yield an intent."""

    assert intent_for("   ").kind == "chat"
    intent = secretary.detect_intent(
        "hello", now=NOW, tz="UTC", user_id=USER, db=object()
    )
    assert intent.kind == "chat"


# ---------------------------------------------------------------------------
# Settings and per-user preferences
# ---------------------------------------------------------------------------


def test_settings_parse_secretary_environment() -> None:
    """``SECRETARY_MODE`` and ``SECRETARY_LANGUAGE`` are parsed strictly."""

    assert load_settings({"SECRETARY_MODE": "off"}).secretary_mode is False
    assert load_settings({"SECRETARY_MODE": "0"}).secretary_mode is False
    assert load_settings({"SECRETARY_MODE": "1"}).secretary_mode is True
    assert load_settings({}).secretary_mode is True
    assert load_settings({"SECRETARY_LANGUAGE": "km"}).secretary_language == "km"
    assert load_settings({"SECRETARY_LANGUAGE": "EN"}).secretary_language == "en"
    assert load_settings({"SECRETARY_LANGUAGE": "xx"}).secretary_language == "auto"


def test_enabled_prefers_the_user_row_over_the_global_default() -> None:
    """An explicit per-user choice overrides ``SECRETARY_MODE``."""

    services = make_services()

    assert secretary.is_enabled(services.db, USER, services.settings)
    secretary.set_enabled(services.db, USER, False)
    assert not secretary.is_enabled(services.db, USER, services.settings)
    assert not secretary.is_enabled(
        services.db, 999, make_settings(secretary_mode=False)
    )


def test_language_follows_pref_then_global_then_detection() -> None:
    """Language resolution is deterministic and owner-scoped."""

    services = make_services()
    settings = make_settings()

    assert secretary.language_for(services.db, USER, "hello", settings) == "en"
    assert secretary.language_for(services.db, USER, "ប្រឡង", settings) == "km"
    assert (
        secretary.language_for(
            services.db, USER, "hello", make_settings(secretary_language="km")
        )
        == "km"
    )

    secretary._ensure_table(services.db)
    services.db.execute(
        "INSERT INTO secretary_prefs (user_id, enabled, language, updated_at)"
        " VALUES (?, 1, 'en', ?)",
        (USER, NOW.isoformat()),
    )
    assert (
        secretary.language_for(
            services.db, USER, "ប្រឡង", make_settings(secretary_language="km")
        )
        == "en"
    )
