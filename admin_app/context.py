"""Per-page runtime context for the admin console.

Streamlit executes each page file as its own script, so pages cannot receive
arguments from the entrypoint. This module supplies the two things every page
needs -- the live :class:`~src.config.Settings` and a read-only database handle
-- and re-checks the safety gates on every render, so a page can never show data
without the console being enabled and the operator being authenticated.

Streamlit is imported at module level here, which is why this is a separate
module from :mod:`admin_app.store` and :mod:`admin_app.pbkdf2`.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Callable, Protocol

import streamlit as st

from admin_app import auth, store, ui
from src.config import Settings, load_settings

__all__ = ["PageRenderer", "get_settings", "run"]

_SETTINGS_KEY = "admin_settings"


class PageRenderer(Protocol):
    """Callable shape every page module implements."""

    def __call__(self, db: Any, settings: Settings) -> None:  # pragma: no cover
        ...


def get_settings() -> Settings:
    """Return runtime settings, loaded once per browser session."""

    cached = st.session_state.get(_SETTINGS_KEY)
    if isinstance(cached, Settings):
        return cached
    settings = load_settings()
    st.session_state[_SETTINGS_KEY] = settings
    return settings


def run(render: Callable[[Any, Settings], None]) -> None:
    """Execute a page body against the live database, read-only.

    Gates are enforced here as well as in the entrypoint: a page rendered
    without the feature flag or without a session is stopped immediately.
    """

    if not auth.enabled():
        st.error(
            "Admin console disabled. Set `JUMNUY_ADMIN_ENABLED=1` to start it.",
            icon=":material/block:",
        )
        st.stop()

    auth.require_login()
    settings = get_settings()

    try:
        db = store.readonly_database(settings.database_path)
    except sqlite3.Error as exc:
        st.error(
            "Cannot open the live database at "
            f"{ui.absolute_path(settings.database_path)}: "
            f"{type(exc).__name__}: {exc}",
            icon=":material/dangerous:",
        )
        st.stop()

    try:
        render(db, settings)
    finally:
        db.close()
