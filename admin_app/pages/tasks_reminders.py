"""Tasks and reminders page: what the bot tracks and what it will send next."""

from __future__ import annotations

from datetime import datetime, timezone

import streamlit as st

from admin_app import context, store, ui
from src.config import Settings

__all__ = ["render"]


def _now_iso() -> str:
    """Return the current UTC instant as a second-precision ISO-8601 string."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def render(db: object, settings: Settings) -> None:
    """Render task and reminder tables with status/chat/window filters."""

    del settings  # uniform page signature

    st.header(":material/task_alt: Tasks & reminders")

    st.subheader(":material/filter_list: Tasks")
    with st.container(horizontal=True):
        status = st.selectbox(
            "Status",
            ["(all)", *store.ASSIGNMENT_STATUSES],
            index=0,
            key="admin_task_status",
        )
        chat_id = st.number_input(
            "Source chat id (0 = any)",
            value=0,
            step=1,
            format="%d",
            key="admin_task_chat",
        )

    rows = store.tasks(
        db,
        status=None if status == "(all)" else status,
        chat_id=int(chat_id) or None,
    )
    with st.container(horizontal=True):
        st.metric("Matching tasks", len(rows), border=True)
        st.metric(
            "Urgent",
            sum(1 for row in rows if int(row.get("urgent") or 0)),
            border=True,
        )
        st.metric(
            "Called",
            sum(1 for row in rows if int(row.get("call_placed") or 0)),
            border=True,
        )

    ui.table(rows, "No task matches these filters.")
    ui.caption_note("Ordered urgent first, then earliest due date, then id.")

    st.subheader(":material/notifications_active: Unsent reminders")
    hours = st.slider(
        "Due within (hours)",
        min_value=1,
        max_value=168,
        value=24,
        key="admin_reminder_window",
    )
    due = store.reminders(db, due_within_hours=int(hours))
    now = _now_iso()
    with st.container(horizontal=True):
        st.metric("Unsent in window", len(due), border=True)
        st.metric(
            "Already overdue",
            sum(1 for row in due if str(row.get("remind_at") or "") < now),
            border=True,
        )
    ui.table(due, "No unsent reminder falls in this window.")
    ui.caption_note(
        "Only unsent rows are listed. The reminder engine also flags cancelled "
        "reminders as sent, so this is the true pending queue."
    )


context.run(render)
