"""Future features & roadmap: release plan, bugs/debt register, pilot KPIs, and feature votes."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import streamlit as st

from app_core.workspace import get_verified_project_catalog, get_workspace

ws = get_workspace()
catalog = get_verified_project_catalog()

st.title("Future features & engineering roadmap")
st.caption(
    "Phased release plan verified against `main @ 2626c22`: fix classroom trust bugs and scaling "
    "bottlenecks first (v0.2.0), complete the core F03 deadline-reminder promise and pilot "
    "(v0.3.0), then expand into document intelligence (v1.0.0) and deferred epics (v1.1+)."
)

# Guardrail + downloadable Handoff PDF
with st.container(border=True):
    info_col, dl_col = st.columns([2.4, 1], vertical_alignment="center")
    with info_col:
        st.markdown(
            "**Strategic guardrail:** Finish the core promise before adding big epics. "
            "Do not start F02 (PDF parsing), F04 (quizzes/flashcards), or F05 (group coordinator) "
            "until v0.2.0 stability fixes and v0.3.0 F03 reminders are validated in a real student pilot."
        )
    with dl_col:
        handoff_pdf = Path("docs/JumnuyBot_Handoff_Document.pdf")
        if handoff_pdf.exists():
            st.download_button(
                "Download handoff PDF",
                data=handoff_pdf.read_bytes(),
                file_name="JumnuyBot_Handoff_Document.pdf",
                mime="application/pdf",
                icon=":material/download:",
                type="primary",
                width="stretch",
            )
        else:
            st.badge("Handoff baseline: main @ 2626c22", color="blue")

# Phased Release Cards with filter
release_filter = (
    st.segmented_control(
        "Filter release milestone",
        options=["All releases", "v0.2.0", "v0.3.0", "v1.0.0", "v1.1+"],
        default="All releases",
    )
    or "All releases"
)

releases = [
    r
    for r in catalog["roadmap_releases"]
    if release_filter == "All releases" or r["version"] == release_filter
]

for idx in range(0, len(releases), 2):
    pair = releases[idx : idx + 2]
    cols = st.columns(len(pair))
    for col, rel in zip(cols, pair):
        with col:
            with st.container(border=True, height="stretch"):
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.badge(rel["version"], color=rel["color"])
                    st.badge(rel["priority"], color="gray")
                    st.caption(rel["timeline"])
                st.subheader(rel["title"])
                st.write(rel["goal"])
                for bullet in rel["items"]:
                    st.markdown(f"- {bullet}")
                st.caption(f"**Exit gate:** {rel['exit_criteria']}")

# Detailed Tabs: Bugs & Debt Register, Pilot Validation KPIs, Student Feature Voting
tab_debt, tab_kpis, tab_vote = st.tabs(
    [
        ":material/bug_report: Known bugs & technical debt (16)",
        ":material/analytics: Pilot validation KPIs",
        ":material/how_to_vote: Future feature priority poll",
    ]
)

with tab_debt:
    bugs_df = pd.DataFrame(catalog["bugs_and_debt"])

    with st.container(horizontal=True, vertical_alignment="center"):
        selected_severities = st.pills(
            "Severity",
            options=["P0 Critical", "P1 High", "P2 Medium", "P3 Low"],
            default=["P0 Critical", "P1 High", "P2 Medium", "P3 Low"],
            selection_mode="multi",
        )
        type_filter = (
            st.segmented_control(
                "Category",
                options=["All", "Bug", "Tech Debt"],
                default="All",
            )
            or "All"
        )

    filtered_df = bugs_df[
        bugs_df["Severity"].isin(selected_severities or [])
        & ((type_filter == "All") | (bugs_df["Type"] == type_filter))
    ]

    st.dataframe(
        filtered_df,
        column_config={
            "ID": st.column_config.TextColumn("ID", width="small", pinned=True),
            "Type": st.column_config.TextColumn("Type", width="small"),
            "Severity": st.column_config.TextColumn("Severity", width="small"),
            "Release": st.column_config.TextColumn("Target", width="small"),
            "Area": st.column_config.TextColumn("Code location"),
            "Summary": st.column_config.TextColumn("Verified issue", width="large"),
            "Remediation": st.column_config.TextColumn("Recommended fix", width="large"),
        },
        hide_index=True,
    )

with tab_kpis:
    st.write(
        "Consistent with our engineering governance, we avoid inventing vanity numbers before live "
        "usage. The v0.3.0 supervised pilot (2–3 consenting university groups) measures these five "
        "metrics to gate v1.0.0 investment:"
    )
    st.dataframe(pd.DataFrame(catalog["pilot_kpis"]), hide_index=True)

with tab_vote:
    vote_left, vote_right = st.columns([1, 1.35])

    with vote_left:
        with st.container(border=True, height="stretch"):
            st.subheader("Vote on the next feature update")
            st.caption(
                "Help prioritize JumnuyBot's upcoming releases (saved in your current session)."
            )
            choice = st.selectbox(
                "Which capability matters most to your class?",
                options=list(st.session_state.feature_votes.keys()),
            )
            if st.button("Cast vote", icon=":material/thumb_up:", type="primary", width="stretch"):
                st.session_state.feature_votes[choice] += 1
                st.toast(f"Vote recorded for {choice}!", icon=":material/check_circle:")
                st.rerun()

            st.space("small")
            st.caption("Rate the current JumnuyBot demo experience:")
            rating = st.feedback("stars", key="demo_rating")
            if rating is not None:
                st.caption(f"Thank you for rating JumnuyBot {rating + 1} / 5 stars.")

    with vote_right:
        with st.container(border=True, height="stretch"):
            st.subheader("Live feature demand ranking")
            votes_df = pd.DataFrame(
                [
                    {"Feature update": k, "Votes": v}
                    for k, v in sorted(
                        st.session_state.feature_votes.items(),
                        key=lambda kv: kv[1],
                        reverse=True,
                    )
                ]
            )
            st.bar_chart(votes_df, x="Feature update", y="Votes", horizontal=True)
