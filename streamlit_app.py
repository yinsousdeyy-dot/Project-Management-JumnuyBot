"""JumnuyBot — Streamlit Community Cloud interactive portal and productivity hub.

Run locally:
    streamlit run streamlit_app.py

Deploy on Streamlit Community Cloud:
    Main file path: streamlit_app.py
    Python version: 3.11 or 3.12
    Optional secrets: RAYU_API_KEY, RAYU_MODEL, BOT_USERNAME
"""

from __future__ import annotations

import streamlit as st

from app_core.workspace import (
    GITHUB_REPO_URL,
    get_workspace,
    reset_workspace,
)

st.set_page_config(
    page_title="JumnuyBot — Student assistant & productivity hub",
    page_icon=":material/school:",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Initialize isolated per-session JumnuyBot SQLite workspace backed by src/
ws = get_workspace()

overview_page = st.Page(
    "app_pages/overview.py",
    title="Overview",
    icon=":material/dashboard:",
    default=True,
)
sandbox_page = st.Page(
    "app_pages/bot_sandbox.py",
    title="Live bot sandbox",
    icon=":material/forum:",
)
productivity_page = st.Page(
    "app_pages/productivity.py",
    title="Productivity hub",
    icon=":material/task_alt:",
)
roadmap_page = st.Page(
    "app_pages/roadmap.py",
    title="Future features & roadmap",
    icon=":material/rocket_launch:",
)

current_page = st.navigation(
    [overview_page, sandbox_page, productivity_page, roadmap_page],
    position="top",
)

# Keep sidebar minimal: app status, repository link, and demo session reset
with st.sidebar:
    st.markdown("### :material/school: JumnuyBot")
    st.caption("Consent-first Telegram assistant for university class groups.")

    ai_mode = "Rayu AI live" if ws.settings.rayu_api_key else "Extractive fallback (offline)"
    st.badge("v0.1.0 · main @ 2626c22", icon=":material/verified:", color="blue")
    st.badge(ai_mode, icon=":material/auto_awesome:", color="green" if ws.settings.rayu_api_key else "gray")

    st.space("small")
    st.caption("Session workspace")
    msg_count = len(ws.db.list_messages())
    asg_count = len(ws.db.list_assignments())
    rem_count = len(ws.db.list_reminders())
    st.write(f"Messages: **{msg_count}** · Deadlines: **{asg_count}** · Reminders: **{rem_count}**")

    if st.button("Reset demo workspace", icon=":material/refresh:", width="stretch"):
        reset_workspace()
        st.toast("Demo workspace reset to initial class state.", icon=":material/check_circle:")
        st.rerun()

    st.space("small")
    st.link_button(
        "View GitHub repository",
        GITHUB_REPO_URL,
        icon=":material/code:",
        width="stretch",
    )

current_page.run()
