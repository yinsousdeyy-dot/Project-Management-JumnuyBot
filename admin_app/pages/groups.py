"""Groups page: consent state for every known Telegram chat."""

from __future__ import annotations

import streamlit as st

from admin_app import context, store, ui
from src.config import Settings

__all__ = ["render"]


def render(db: object, settings: Settings) -> None:
    """Render the groups and consent ledger."""

    del settings  # uniform page signature

    st.header(":material/group: Groups & consent")
    st.caption(
        "Consent is explicit: a group is read only after an admin grants it with "
        "`/authorize`, and revoking consent keeps stored messages."
    )

    rows = store.groups(db)
    authorized = sum(1 for row in rows if int(row.get("authorized") or 0))
    with st.container(horizontal=True):
        st.metric("Groups", len(rows), border=True)
        st.metric("Authorized", authorized, border=True)
        st.metric("Pending consent", len(rows) - authorized, border=True)
        st.metric(
            "Stored messages",
            sum(int(row.get("message_count") or 0) for row in rows),
            border=True,
        )

    st.subheader(":material/table_rows: All groups")
    ui.table(rows, "No group has been seen by the bot yet.")
    ui.caption_note(
        "`message_count` is counted from `messages` on read, not cached, so it is exact."
    )

    st.subheader(":material/policy: Consent ledger")
    ui.table(
        store.consent_ledger(db),
        "No consent has been recorded yet.",
    )
    ui.caption_note(
        "Phase A has no append-only consent-event table. The ledger lists each chat's "
        "current flag plus when it was first seen and last changed. A full consent "
        "history arrives in Phase B."
    )


context.run(render)
