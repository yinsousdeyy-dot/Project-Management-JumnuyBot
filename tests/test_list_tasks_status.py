"""Offline tests for the status filter in :meth:`Database.list_tasks` (BUG B).

``dismissed`` tasks are closed, exactly like ``done`` ones: they must never
show up in ``/tasks`` or in a recap, which both read ``list_tasks``. An explicit
``status="dismissed"`` filter is still honoured for callers that ask for it.
"""

from __future__ import annotations

from src.config import Database

OWNER = 7
OTHER_USER = 8


def test_list_tasks_hides_dismissed_and_done(db: Database) -> None:
    """A dismissed row is not listed; candidate and confirmed ones are."""

    candidate = db.add_assignment(
        "Candidate", "2026-05-01T00:00:00+00:00", owner_user_id=OWNER
    )
    confirmed = db.add_assignment(
        "Confirmed",
        "2026-05-02T00:00:00+00:00",
        owner_user_id=OWNER,
        status="confirmed",
    )
    dismissed = db.add_assignment(
        "Dismissed",
        "2026-05-03T00:00:00+00:00",
        owner_user_id=OWNER,
        status="dismissed",
    )
    done = db.add_assignment(
        "Done", "2026-05-04T00:00:00+00:00", owner_user_id=OWNER, status="done"
    )
    foreign = db.add_assignment(
        "Foreign dismissed", None, owner_user_id=OTHER_USER, status="dismissed"
    )

    listed = [row["id"] for row in db.list_tasks(user_id=OWNER)]

    assert listed == [candidate, confirmed]
    assert dismissed not in listed
    assert done not in listed
    assert foreign not in listed
    assert dismissed not in [row["id"] for row in db.list_tasks()]


def test_list_tasks_include_done_still_hides_dismissed(db: Database) -> None:
    """``include_done`` un-hides completed work only, never dismissed rows."""

    candidate = db.add_assignment("Candidate", None, owner_user_id=OWNER)
    done = db.add_assignment("Done", None, owner_user_id=OWNER, status="done")
    dismissed = db.add_assignment(
        "Dismissed", None, owner_user_id=OWNER, status="dismissed"
    )

    assert [row["id"] for row in db.list_tasks(user_id=OWNER, include_done=True)] == [
        candidate,
        done,
    ]
    assert dismissed not in [
        row["id"] for row in db.list_tasks(user_id=OWNER, include_done=True)
    ]


def test_list_tasks_explicit_status_filter_still_works(db: Database) -> None:
    """A caller that names ``dismissed`` explicitly still gets those rows."""

    dismissed = db.add_assignment(
        "Dismissed", None, owner_user_id=OWNER, status="dismissed"
    )
    db.add_assignment("Candidate", None, owner_user_id=OWNER)

    assert [row["id"] for row in db.list_tasks(user_id=OWNER, status="dismissed")] == [
        dismissed
    ]
