"""Audit page: an honest placeholder until the audit log exists."""

from __future__ import annotations

import streamlit as st

from admin_app import context
from src.config import Settings

__all__ = ["AUDIT_NOT_AVAILABLE", "render"]

#: The only content this page shows. Deliberately static: inventing audit rows
#: would be worse than showing none, because operators would trust them.
AUDIT_NOT_AVAILABLE = "audit_log arrives in Phase B"


def render(db: object, settings: Settings) -> None:
    """Explain that no audit trail exists yet."""

    del db, settings  # there is nothing to read yet

    st.header(":material/receipt_long: Audit log")
    st.warning(AUDIT_NOT_AVAILABLE, icon=":material/hourglass_top:")
    st.write(
        "Phase A has no `audit_log` table, so this page intentionally shows no "
        "entries. It will list real, append-only operator and bot events once "
        "Phase B adds the table and its writers."
    )

    st.subheader(":material/schedule: What is available today")
    st.markdown(
        "- Consent state with first-seen / last-changed timestamps: **Groups & consent**.\n"
        "- Task row timestamps (`created_at`, `updated_at`, `last_call_at`): "
        "**Tasks & reminders**.\n"
        "- Metered AI events per day: **Usage & calls**.\n"
        "- Nothing is reconstructed into a synthetic audit trail."
    )


context.run(render)
