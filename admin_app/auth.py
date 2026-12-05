"""Streamlit password gate for the admin console.

Streamlit is imported **inside** functions, never at module import time, so
this module (and :mod:`admin_app.pbkdf2`) can be imported by plain Python and
by the test suite without Streamlit installed.

Credentials come from the environment first, then ``st.secrets``:

* ``ADMIN_USERNAME`` -- login name, default ``admin``.
* ``ADMIN_PASSWORD_HASH`` -- ``pbkdf2_sha256$...`` string. Missing means the
  gate fails closed: no password can log in.

Session state after a successful login:

* ``admin_user`` -- the logged-in username.
* ``admin_login_at`` -- ISO-8601 UTC timestamp of the last authenticated
  request. It is refreshed on activity and expires after
  :data:`IDLE_TIMEOUT_MINUTES` of inactivity.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Final

from admin_app.pbkdf2 import verify_password

__all__ = [
    "DEFAULT_USERNAME",
    "IDLE_TIMEOUT_MINUTES",
    "LOGIN_AT_KEY",
    "SESSION_USER_KEY",
    "credentials",
    "current_user",
    "enabled",
    "logout",
    "require_login",
]

#: Session state keys.
SESSION_USER_KEY: Final[str] = "admin_user"
LOGIN_AT_KEY: Final[str] = "admin_login_at"

#: Idle timeout before the console logs an operator out.
IDLE_TIMEOUT_MINUTES: Final[int] = 15

#: Fallback username when ``ADMIN_USERNAME`` is unset (the hash is still required).
DEFAULT_USERNAME: Final[str] = "admin"

#: Environment flag that must equal ``"1"`` for the console to serve at all.
ENABLED_ENV: Final[str] = "JUMNUY_ADMIN_ENABLED"


def enabled() -> bool:
    """Return whether ``JUMNUY_ADMIN_ENABLED`` is exactly ``"1"``.

    The default is disabled so an accidentally exposed deployment cannot show
    live operational data without a deliberate opt-in.
    """

    return str(os.environ.get(ENABLED_ENV, "")).strip() == "1"


def _secret(name: str) -> str:
    """Read ``name`` from the environment, else from ``st.secrets`` if present."""

    value = os.environ.get(name)
    if value is not None and str(value).strip():
        return str(value).strip()
    try:  # Streamlit is optional at import time.
        import streamlit as st
    except ImportError:
        return ""
    try:
        secrets = st.secrets
        value = secrets[name]
    except Exception:  # noqa: BLE001 - missing file, missing key, no secrets
        return ""
    return str(value or "").strip()


def credentials() -> tuple[str, str]:
    """Return ``(username, password_hash)`` from env or Streamlit secrets.

    An empty hash means no password can authenticate; callers must fail closed.
    """

    username = _secret("ADMIN_USERNAME") or DEFAULT_USERNAME
    return username, _secret("ADMIN_PASSWORD_HASH")


def current_user() -> str:
    """Return the logged-in username, or ``""`` when not authenticated.

    Applies the idle timeout as a side effect: an expired session is cleared.
    """

    import streamlit as st

    user = str(st.session_state.get(SESSION_USER_KEY) or "")
    if not user:
        return ""

    last = str(st.session_state.get(LOGIN_AT_KEY) or "")
    if not last:
        logout()
        return ""
    try:
        seen = datetime.fromisoformat(last)
    except ValueError:
        logout()
        return ""
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - seen > timedelta(minutes=IDLE_TIMEOUT_MINUTES):
        logout()
        return ""
    return user


def logout() -> None:
    """Clear the authentication session keys."""

    import streamlit as st

    for key in (SESSION_USER_KEY, LOGIN_AT_KEY):
        st.session_state.pop(key, None)


def _touch() -> None:
    """Refresh the activity timestamp for the current session."""

    import streamlit as st

    st.session_state[LOGIN_AT_KEY] = datetime.now(timezone.utc).isoformat(
        timespec="seconds"
    )


def _render_login() -> None:
    """Draw the login form and stop the current run until it succeeds."""

    import streamlit as st

    configured_user, configured_hash = credentials()
    st.subheader(":material/lock: Operator sign-in")
    if not configured_hash:
        st.error(
            "No admin password hash is configured. Set `ADMIN_PASSWORD_HASH` "
            "(generate one with `python -m admin_app.pbkdf2 'your-password'`) "
            "and restart the console."
        )
        st.stop()

    with st.form("admin_login", clear_on_submit=False):
        username = st.text_input("Username", value=configured_user)
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in", type="primary")

    if not submitted:
        st.stop()

    username = username.strip()
    if username == configured_user and verify_password(password, configured_hash):
        st.session_state[SESSION_USER_KEY] = username
        _touch()
        st.rerun()

    st.error("Invalid username or password.")
    st.stop()


def require_login() -> None:
    """Render the login gate and stop until the operator is authenticated.

    Call this once per run, after ``st.set_page_config`` and before any data
    access. Successful sign-in stores ``admin_user``/``admin_login_at`` in
    session state and reruns the script.
    """

    import streamlit as st

    if current_user():
        _touch()
        return

    _render_login()
    st.stop()


def render_logout_button() -> bool:
    """Draw a sidebar logout button.

    Returns:
        ``True`` when this run handled a logout (the caller may then rerun).
    """

    import streamlit as st

    if not st.sidebar.button("Sign out", icon=":material/logout:", width="stretch"):
        return False
    logout()
    return True


def session_snapshot() -> dict[str, Any]:
    """Return the authentication state as plain data (for sidebar display)."""

    import streamlit as st

    return {
        "user": str(st.session_state.get(SESSION_USER_KEY) or ""),
        "login_at": str(st.session_state.get(LOGIN_AT_KEY) or ""),
        "timeout_minutes": IDLE_TIMEOUT_MINUTES,
    }
