"""JumnuyBot internal admin console — separate Streamlit entrypoint.

Run it from the repository root:

    JUMNUY_ADMIN_ENABLED=1 \\
    ADMIN_USERNAME=admin \\
    ADMIN_PASSWORD_HASH="$(python -m admin_app.pbkdf2 'your-password')" \\
    streamlit run admin_app/main.py

This app is intentionally *not* ``streamlit_app.py``: the public demo portal and
its modules (``app_core/``, ``app_pages/``) are untouched. Everything shown here
is read from the live SQLite database through :mod:`admin_app.store`, and the
connection is opened with SQLite ``mode=ro`` so the console cannot write.

Safety order matters: the feature flag is checked first, then the login gate,
and only then is the database touched. Each page re-checks both gates through
:func:`admin_app.context.run`.
"""

from __future__ import annotations

import sys
from pathlib import Path

# ``streamlit run admin_app/main.py`` puts the *script's* directory on sys.path,
# not the repository root, so ``import admin_app.*`` / ``src.*`` would fail. Add
# the checkout root the same way pytest's ``pythonpath = .`` does.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import streamlit as st  # noqa: E402 - must follow the sys.path bootstrap

from admin_app import auth, context, ui  # noqa: E402

st.set_page_config(
    page_title="JumnuyBot — internal admin console",
    page_icon=":material/shield_person:",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.title(":material/shield_person: JumnuyBot admin console")

# Anything other than exactly "1" keeps the console dark, so a stray deployment
# cannot expose live operational data.
if not auth.enabled():
    st.error(
        "Admin console disabled. Set `JUMNUY_ADMIN_ENABLED=1` to start it.",
        icon=":material/block:",
    )
    st.stop()

# Renders a login form and stops until the operator is authenticated.
auth.require_login()

settings = context.get_settings()
ui.render_sidebar(settings, auth.current_user())
ui.render_banner(settings)

st.navigation(
    [
        st.Page(
            "pages/overview.py",
            title="Overview",
            icon=":material/dashboard:",
            url_path="overview",
            default=True,
        ),
        st.Page(
            "pages/groups.py",
            title="Groups & consent",
            icon=":material/group:",
            url_path="groups",
        ),
        st.Page(
            "pages/tasks_reminders.py",
            title="Tasks & reminders",
            icon=":material/task_alt:",
            url_path="tasks",
        ),
        st.Page(
            "pages/usage_calls.py",
            title="Usage & calls",
            icon=":material/insights:",
            url_path="usage",
        ),
        st.Page(
            "pages/audit.py",
            title="Audit log",
            icon=":material/receipt_long:",
            url_path="audit",
        ),
    ],
    position="sidebar",
).run()
