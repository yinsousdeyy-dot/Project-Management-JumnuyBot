"""JumnuyBot internal admin console (Phase A).

This package is a *separate* Streamlit application from the public demo portal
(``streamlit_app.py``). It reads the live SQLite database in read-only mode and
is meant for operators only, so the demo experience and its app modules stay
untouched.

Nothing here imports Streamlit at module level: :mod:`admin_app.pbkdf2` and
:mod:`admin_app.store` are plain Python and are covered by the normal test
suite.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
