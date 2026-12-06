"""Usage page: AI metering and call activity from stored rows only."""

from __future__ import annotations

import streamlit as st

from admin_app import context, store, ui
from src.config import Settings

__all__ = ["render"]


def render(db: object, settings: Settings) -> None:
    """Render AI usage per day and the call activity recorded on tasks."""

    del settings  # uniform page signature

    st.header(":material/insights: Usage & calls")

    st.subheader(":material/auto_awesome: AI usage")
    days = st.slider(
        "Window (days)",
        min_value=1,
        max_value=90,
        value=7,
        key="admin_usage_days",
    )
    data = store.usage(db, days=int(days))
    totals = data["totals"]

    with st.container(horizontal=True):
        st.metric("Events", totals["events"], border=True)
        st.metric("Tokens in", f"{totals['tokens_in']:,}", border=True)
        st.metric("Tokens out", f"{totals['tokens_out']:,}", border=True)
        st.metric("Cost", ui.minor_units(totals["cost_minor"]), border=True)

    present = [row for row in data["by_day"] if row["events"]]
    if present:
        st.bar_chart(
            {"day": [row["day"] for row in present],
             "events": [row["events"] for row in present]},
            x="day",
            y="events",
            x_label="UTC day",
            y_label="Events",
            height=220,
        )
    else:
        ui.empty_state("No AI usage events in this window.")

    ui.table(data["by_day"], "No AI usage events in this window.", height=280)
    ui.caption_note(
        f"Window {data['start']} to {data['end']} (UTC). Days with no events are "
        "listed as zero, not omitted. Costs are stored in minor units and no "
        "currency is recorded, so no currency symbol is shown."
    )
    if not totals["events"]:
        ui.caption_note(
            "`usage_events` is created by the metering module on first use, so a "
            "missing table on a fresh database is expected and reads as zero."
        )

    st.subheader(":material/call: Call activity")
    st.caption(
        "Calls are recorded on the task row (`call_placed`, `last_call_at`), so this "
        "reports task-level call activity rather than a call log."
    )
    called = [row for row in store.tasks(db) if int(row.get("call_placed") or 0)]
    with st.container(horizontal=True):
        st.metric("Tasks called", len(called), border=True)
        st.metric(
            "With a call time",
            sum(1 for row in called if str(row.get("last_call_at") or "")),
            border=True,
        )
    ui.table(
        [
            {
                "id": row["id"],
                "title": row["title"],
                "status": row["status"],
                "last_call_at": row["last_call_at"],
                "due_date": row["due_date"],
            }
            for row in called
        ],
        "No task has had a call placed.",
    )


context.run(render)
