"""Tests for D-16: username-aware source links in ``/assignments`` output."""

from __future__ import annotations

from src.bot_handlers import _format_assignments

SUPERGROUP = -1001234567890


def make_row() -> dict[str, object]:
    """Return one assignment row with a source message reference."""

    return {
        "id": 7,
        "status": "confirmed",
        "title": "Submit report",
        "due_date": "2026-01-15",
        "source_chat_id": SUPERGROUP,
        "source_message_id": 42,
    }


def test_username_lookup_produces_public_link() -> None:
    """A resolvable username yields a ``t.me/<username>/<id>`` source link."""

    calls: list[int] = []

    def lookup(chat_id: int) -> str:
        calls.append(chat_id)
        return "@jumnuy_public"

    rendered = _format_assignments([make_row()], lookup)

    assert calls == [SUPERGROUP]
    assert "https://t.me/jumnuy_public/42" in rendered
    assert "/c/" not in rendered
    assert rendered.startswith("#7 [confirmed] Submit report\nDue: 2026-01-15\n")


def test_without_lookup_output_is_unchanged() -> None:
    """Omitting the lookup keeps the historical best-effort ``/c/`` link."""

    expected = (
        "#7 [confirmed] Submit report\n"
        "Due: 2026-01-15\n"
        "https://t.me/c/1234567890/42"
    )

    assert _format_assignments([make_row()]) == expected
    assert _format_assignments([make_row()], None) == expected
