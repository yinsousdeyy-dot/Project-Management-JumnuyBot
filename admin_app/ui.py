"""Shared Streamlit helpers for the admin console pages.

Only this package's Streamlit modules (``main`` and ``pages/*``) import Streamlit
at module level; :mod:`admin_app.store` and :mod:`admin_app.pbkdf2` stay plain
Python.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Sequence

import streamlit as st

from src.config import Settings

__all__ = [
    "absolute_path",
    "caption_note",
    "empty_state",
    "minor_units",
    "render_banner",
    "render_sidebar",
    "table",
]


def absolute_path(path: str) -> str:
    """Return ``path`` resolved against the current working directory.

    The console shows absolute paths because operators need to know exactly
    which file is live, not which relative name was typed.
    """

    text = str(path or "")
    if not text:
        return "(not configured)"
    if text == ":memory:":
        return ":memory:"
    return str(Path(text).expanduser().resolve(strict=False))


def render_banner(settings: Settings) -> None:
    """Show the non-dismissible warning that live data is on screen."""

    st.error(
        "INTERNAL — connected to LIVE database: " + absolute_path(settings.database_path),
        icon=":material/database:",
    )


def render_sidebar(settings: Settings, user: str) -> bool:
    """Draw environment, database, session and logout blocks in the sidebar.

    Args:
        settings: Runtime settings supplying the database path.
        user: Logged-in operator name.

    Returns:
        ``True`` when the operator pressed sign out this run.
    """

    from admin_app import auth

    with st.sidebar:
        st.markdown("### :material/shield_person: Admin console")
        environment = str(os.environ.get("JUMNUY_ENV", "local")).strip()
        st.badge(environment or "local", icon=":material/dns:", color="red")

        st.caption("Database")
        st.code(absolute_path(settings.database_path), language="text")
        st.caption("Signed in as")
        st.write(user or "(none)")
        st.caption(f"Idle timeout: {auth.IDLE_TIMEOUT_MINUTES} minutes")

        st.divider()
        logged_out = auth.render_logout_button()
        if logged_out:
            st.rerun()
    return logged_out


def empty_state(message: str) -> None:
    """Show a neutral, explicit "no rows" message instead of a blank table."""

    st.info(message, icon=":material/info:")


def caption_note(message: str) -> None:
    """Show a small explanatory note below a section."""

    st.caption(message)


def _valid_height(value: Any) -> bool:
    """Return whether ``value`` is a height Streamlit accepts.

    Streamlit rejects ``None`` (and anything but a positive pixel count or the
    ``"stretch"``/``"content"`` keywords), so callers relying on the default
    must have the argument omitted entirely rather than forwarded as ``None``.
    """

    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 0
    return isinstance(value, str) and value in ("stretch", "content")


def table(
    rows: Sequence[dict[str, Any]],
    empty_message: str,
    height: int | str | None = None,
) -> None:
    """Render rows as a dataframe, or an empty state when there is nothing.

    Args:
        rows: Rows as plain mappings (already produced by :mod:`admin_app.store`).
        empty_message: Text shown when ``rows`` is empty.
        height: Optional fixed height in pixels, or ``"stretch"``/``"content"``.
            Omitted from the underlying call unless it is a valid value.
    """

    if not rows:
        empty_state(empty_message)
        return
    kwargs: dict[str, Any] = {"hide_index": True, "width": "stretch"}
    if _valid_height(height):
        kwargs["height"] = height
    st.dataframe(list(rows), **kwargs)


def minor_units(value: int | None) -> str:
    """Format a cost in minor currency units without inventing a currency code.

    The provider reports cost in minor units and no currency is stored, so the
    console shows the raw integer with a clear label rather than guessing.
    """

    try:
        return f"{int(value or 0):,} minor units"
    except (TypeError, ValueError):
        return "0 minor units"
