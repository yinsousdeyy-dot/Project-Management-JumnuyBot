"""Overview page: one-screen health and volume summary of the live database."""

from __future__ import annotations

import streamlit as st

from admin_app import context, store, ui
from src.config import Settings

__all__ = ["render"]


def render(db: object, settings: Settings) -> None:
    """Render the overview page."""

    st.header(":material/dashboard: Overview")
    data = store.overview(db)

    st.caption(f"Counts generated at {data['generated_at']} (UTC).")

    with st.container(horizontal=True):
        st.metric("Users", data["users"], border=True)
        st.metric(
            "Groups",
            data["groups"]["total"],
            delta=f"{data['groups']['authorized']} authorized",
            border=True,
        )
        st.metric(
            "Messages",
            data["messages"]["total"],
            delta=f"{data['messages']['today']} today",
            border=True,
        )
        st.metric(
            "Tasks",
            data["assignments"]["total"],
            delta=f"{data['assignments']['by_status'].get('candidate', 0)} candidates",
            border=True,
        )

    with st.container(horizontal=True):
        st.metric(
            "Reminders unsent",
            data["reminders"]["unsent"],
            delta=f"{data['reminders']['due_24h']} due in 24h",
            border=True,
        )
        st.metric(
            "AI events today",
            data["usage"]["events_today"],
            delta=ui.minor_units(data["usage"]["cost_minor_today"]),
            border=True,
        )
        st.metric(
            "Calls this month",
            data["calls"]["this_month"],
            delta=data["calls"]["month"],
            border=True,
        )
        st.metric(
            "Follow-ups active",
            data["follow_ups"]["active"],
            border=True,
        )

    st.subheader(":material/checklist: Tasks by status")
    ui.table(
        [{"status": status, "count": count}
         for status, count in data["assignments"]["by_status"].items()],
        "No tasks have been recorded yet.",
    )

    st.subheader(":material/monitor_heart: Health")
    report = store.health(db, settings)
    reachable = report["db_reachable"]
    scheduler = report["scheduler"]
    size = report["db_size_bytes"]

    with st.container(horizontal=True):
        st.metric(
            "Database",
            "reachable" if reachable else "unreachable",
            delta=report["db_path"],
            delta_color="normal" if reachable else "inverse",
            border=True,
        )
        st.metric(
            "Size",
            f"{size / 1024 / 1024:.2f} MiB" if size >= 0 else "unknown",
            border=True,
        )
        st.metric(
            "Scheduler",
            scheduler["state"],
            delta="no heartbeat" if scheduler["state"] == "unknown" else "heartbeat found",
            delta_color="off",
            border=True,
        )

    if not reachable:
        st.error(f"Database error: {report['db_error']}")

    missing = [name for name, present in report["tables"].items() if not present]
    if missing:
        ui.caption_note(
            "Not created yet by the bot: "
            + ", ".join(f"`{name}`" for name in missing)
            + ". Their counters read 0 rather than being estimated."
        )
    if scheduler["state"] == "unknown":
        ui.caption_note(
            "No `job_state` heartbeat table exists, so the scheduler last tick is "
            "reported as unknown instead of guessed."
        )


context.run(render)
