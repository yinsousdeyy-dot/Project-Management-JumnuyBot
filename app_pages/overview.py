"""Overview page: product vision, verified metrics, architecture, and live store state."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from app_core.workspace import (
    GITHUB_REPO_URL,
    get_verified_project_catalog,
    get_workspace,
)

ws = get_workspace()
catalog = get_verified_project_catalog()

# Hero header
with st.container(border=True):
    with st.container(horizontal=True, vertical_alignment="center"):
        st.badge("v0.1.0 · Sprint 4 baseline", icon=":material/verified:", color="blue")
        st.badge("235 / 235 tests passing", icon=":material/check_circle:", color="green")
        st.badge("Consent-first privacy", icon=":material/lock:", color="violet")
        st.badge("Cambodia UTC+7 target", icon=":material/schedule:", color="orange")

    st.title("JumnuyBot — university class-group assistant")
    st.write(
        "Important announcements, exam dates, and lecturer instructions get buried in busy "
        "university Telegram groups. **JumnuyBot** reads a class group only with explicit admin "
        "consent, makes announcements searchable, generates cited daily digests, and powers an "
        "upcoming assignment deadline and reminder engine."
    )

    with st.container(horizontal=True):
        if st.button("Try live bot sandbox", icon=":material/forum:", type="primary"):
            st.switch_page("app_pages/bot_sandbox.py")
        if st.button("Open productivity hub", icon=":material/task_alt:"):
            st.switch_page("app_pages/productivity.py")
        if st.button("Explore future roadmap", icon=":material/rocket_launch:"):
            st.switch_page("app_pages/roadmap.py")
        st.link_button("GitHub repo", GITHUB_REPO_URL, icon=":material/open_in_new:")

# Verified KPI row
with st.container(horizontal=True):
    st.metric(
        label="Automated tests passing",
        value="235 / 235",
        delta="100% offline · Py 3.11 & 3.12 CI",
        delta_color="normal",
        border=True,
    )
    st.metric(
        label="Core source footprint",
        value="3,462 LOC",
        delta="12 feature modules + entrypoints",
        delta_color="off",
        border=True,
    )
    st.metric(
        label="SQLite storage schema",
        value="5 tables",
        delta="3 active · 2 F03 ready",
        delta_color="off",
        border=True,
    )
    st.metric(
        label="Telegram bot commands",
        value="6 commands",
        delta="+ inline Approve button",
        delta_color="off",
        border=True,
    )

# Two-column product explanation + honest feature completion matrix
col_left, col_right = st.columns([1, 1.35])

with col_left:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/hub: How JumnuyBot works")
        st.markdown(
            """
1. **Explicit admin consent (`/authorize`)** — Adding the bot never reads messages automatically. Unauthorized groups are blocked at the storage layer.
2. **Duplicate-safe ingestion** — Authorized group updates are normalized into SQLite keyed by `(chat_id, message_id)`.
3. **Intent search & cited summaries (`/ask`, `/today`)** — Synonym expansion (e.g., *quiz* finds *exam/midterm*) and Rayu AI summarization with deterministic extractive fallback.
4. **Verifiable evidence** — Every answer includes clickable `t.me` message links and flags conflicting dates instead of guessing.
            """
        )
        st.caption(
            "Honest deployment note: This Streamlit Cloud portal runs JumnuyBot's live Python "
            "modules interactively in an isolated session database. The Telegram long-polling "
            "worker (`python -m src.main_bot`) is currently local-only ahead of the v0.3.0 pilot."
        )

with col_right:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/checklist: Honest feature completion (F01–F05)")
        features_df = pd.DataFrame(catalog["features"])
        st.dataframe(
            features_df,
            column_config={
                "Feature": st.column_config.TextColumn("Feature area", width="medium"),
                "Status": st.column_config.TextColumn("Baseline status"),
                "Completion": st.column_config.ProgressColumn(
                    "Progress",
                    min_value=0,
                    max_value=100,
                    format="%d%%",
                ),
                "Next milestone": st.column_config.TextColumn("Next release"),
                "Modules / Tables": None,
            },
            hide_index=True,
        )
        st.caption(
            "F01 is functional with three pilot-blocking bugs queued for v0.2.0; F03 storage is "
            "complete and demonstrated live on the Productivity hub while the Telegram reminder "
            "scheduler is slated for v0.3.0."
        )

# Architecture & live session SQLite inspector
arch_col, db_col = st.columns([1.25, 1])

with arch_col:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/architecture: System architecture & tech stack")
        st.code(
            "Telegram Groups (Long Polling)\n"
            "   │\n"
            "   ▼\n"
            "bot_handlers.py  ──►  AccessController + GroupConnector (Consent Gate)\n"
            "   │\n"
            "   ▼\n"
            "MessageIngestor  ──►  SQLite 5-Table Store + TTLCache (300s)\n"
            "   │\n"
            "   ▼\n"
            "MessageSearch / AnnouncementSummarizer ──► Rayu AI Gateway (512-tok cap)\n"
            "                                           └─► Extractive Fallback + Citations",
            language="text",
        )
        with st.container(horizontal=True):
            st.badge("Python 3.11 / 3.12", color="blue")
            st.badge("python-telegram-bot 22.5", color="blue")
            st.badge("sqlite3 (zero external DB)", color="green")
            st.badge("Rayu AI gateway", color="violet")
            st.badge("GitHub Actions CI", color="gray")

with db_col:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/database: Live SQLite 5-table store")
        st.caption("Real row counts queried from `src.config.Database` in your current session:")

        table_rows = [
            {
                "Table": "users",
                "Rows": ws.db.query("SELECT COUNT(*) AS n FROM users")[0]["n"],
                "Role": "Student & admin profiles, timezone, lead time",
            },
            {
                "Table": "groups",
                "Rows": ws.db.query("SELECT COUNT(*) AS n FROM groups")[0]["n"],
                "Role": "Class groups and explicit consent flags",
            },
            {
                "Table": "messages",
                "Rows": ws.db.query("SELECT COUNT(*) AS n FROM messages")[0]["n"],
                "Role": "Deduplicated class announcements & history",
            },
            {
                "Table": "assignments",
                "Rows": ws.db.query("SELECT COUNT(*) AS n FROM assignments")[0]["n"],
                "Role": "F03 candidate, confirmed & done deadlines",
            },
            {
                "Table": "reminders",
                "Rows": ws.db.query("SELECT COUNT(*) AS n FROM reminders")[0]["n"],
                "Role": "F03 scheduled reminder dispatch queue",
            },
        ]
        st.dataframe(
            pd.DataFrame(table_rows),
            column_config={
                "Table": st.column_config.TextColumn("Table", width="small"),
                "Rows": st.column_config.NumberColumn("Live rows", format="%d"),
                "Role": st.column_config.TextColumn("Purpose"),
            },
            hide_index=True,
        )
