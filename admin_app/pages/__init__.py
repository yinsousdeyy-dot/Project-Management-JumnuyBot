"""Admin console pages.

Each module exposes ``render(db, settings)`` and is attached to the navigation
in :mod:`admin_app.main`. The directory name is required by the console layout
but is never auto-discovered: ``main`` calls ``st.navigation`` explicitly, which
disables Streamlit's ``pages/`` convention.
"""

from __future__ import annotations

__all__: list[str] = []
