"""``upsert_user`` must not reset stored preferences on re-registration.

``/start`` and other registration paths call ``upsert_user(user_id, username)``
without preferences.  Before the fix those calls wrote the column defaults back
over a user's saved timezone and reminder lead time (SCRUM-47).
"""

from __future__ import annotations

from src.config import Database


def test_upsert_without_prefs_preserves_timezone_and_lead(db: Database) -> None:
    db.upsert_user(7, "ann", "Asia/Phnom_Penh", 120)

    db.upsert_user(7, "ann-renamed")

    user = db.get_user(7)
    assert user is not None
    assert user["username"] == "ann-renamed"
    assert user["timezone"] == "Asia/Phnom_Penh"
    assert user["alert_lead_minutes"] == 120


def test_upsert_with_explicit_timezone_still_overwrites(db: Database) -> None:
    db.upsert_user(7, "ann", "Asia/Phnom_Penh", 120)

    db.upsert_user(7, "ann", timezone="Asia/Bangkok")

    user = db.get_user(7)
    assert user is not None
    assert user["timezone"] == "Asia/Bangkok"
    assert user["alert_lead_minutes"] == 120


def test_upsert_with_explicit_lead_still_overwrites(db: Database) -> None:
    db.upsert_user(7, "ann", "Asia/Phnom_Penh", 120)

    db.upsert_user(7, "ann", alert_lead_minutes=15)

    user = db.get_user(7)
    assert user is not None
    assert user["timezone"] == "Asia/Phnom_Penh"
    assert user["alert_lead_minutes"] == 15


def test_upsert_new_user_uses_defaults(db: Database) -> None:
    db.upsert_user(8, "bob")

    user = db.get_user(8)
    assert user is not None
    assert user["username"] == "bob"
    assert user["timezone"] == "UTC"
    assert user["alert_lead_minutes"] == 60
