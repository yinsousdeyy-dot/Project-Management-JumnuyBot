"""Live bot sandbox: real JumnuyBot consent, ingestion, /ask, /today, and citations."""

from __future__ import annotations

from datetime import datetime, timezone

import streamlit as st

from app_core.workspace import (
    DEMO_ADMIN_ID,
    DEMO_GROUPS,
    DEMO_STUDENT_ID,
    format_ict,
    get_workspace,
)
from src.source_references import message_link, render_sources

ws = get_workspace()

st.title("Live bot sandbox")
st.caption(
    "Interact directly with JumnuyBot's real `src/` modules (`GroupConnector`, `AccessController`, "
    "`MessageIngestor`, `MessageSearch`, `AnnouncementSummarizer`, and `source_references`)."
)

# Group selector & consent gate bar
with st.container(border=True):
    group_ids = list(DEMO_GROUPS.keys())
    selected_chat_id = st.selectbox(
        "Active class group",
        options=group_ids,
        index=group_ids.index(st.session_state.active_group_id),
        format_func=lambda cid: DEMO_GROUPS[cid]["title"],
    )
    if selected_chat_id != st.session_state.active_group_id:
        st.session_state.active_group_id = selected_chat_id
        st.session_state.sandbox_chat_history = []
        st.rerun()

    is_authorized = ws.access.is_authorized_group(selected_chat_id)

    with st.container(horizontal=True, vertical_alignment="center"):
        if is_authorized:
            st.badge("Group authorized", icon=":material/check_circle:", color="green")
        else:
            st.badge("Consent required", icon=":material/lock:", color="orange")

        if st.button(
            "Run /authorize (admin)",
            icon=":material/verified_user:",
            type="primary" if not is_authorized else "secondary",
            disabled=is_authorized,
        ):
            res = ws.groups.on_authorize(selected_chat_id, DEMO_ADMIN_ID)
            st.toast(str(res["message"]), icon=":material/check_circle:")
            st.rerun()

        if st.button(
            "Run /revoke (admin)",
            icon=":material/block:",
            disabled=not is_authorized,
        ):
            res = ws.groups.on_revoke(selected_chat_id, DEMO_ADMIN_ID)
            st.toast(str(res["message"]), icon=":material/info:")
            st.rerun()

        if st.button("Clear chat", icon=":material/delete_sweep:"):
            st.session_state.sandbox_chat_history = []
            st.rerun()

    if not is_authorized:
        st.warning(ws.groups.consent_prompt(selected_chat_id), icon=":material/privacy_tip:")

# Main 2-column interactive sandbox
chat_col, feed_col = st.columns([1.2, 1])

SUGGESTIONS = {
    ":blue[:material/event:] When is the midterm exam?": "When is the midterm exam?",
    ":green[:material/assignment:] Lab 4 assignment deadline": "What is the Lab 4 assignment deadline?",
    ":orange[:material/summarize:] /today digest": "/today",
    ":gray[:material/search_off:] Empty state test": "cafeteria basketball schedule",
}


def _run_bot_query(user_text: str, chat_id: int) -> dict[str, object]:
    """Execute a real JumnuyBot /ask or /today call against the session workspace."""

    allowed, reason = ws.access.check_query(DEMO_STUDENT_ID, chat_id)
    if not allowed:
        return {
            "mode": "blocked",
            "reply": f"**Access denied:** {reason}\n\nClick **Run /authorize (admin)** above to grant consent first.",
            "sources": [],
            "uncertain": False,
        }

    cleaned = user_text.strip()
    if cleaned.lower().startswith("/today"):
        result = ws.summarizer.summarize_today(chat_id)
        summary = str(result.get("summary") or "")
        sources = result.get("sources") or []
        rendered = render_sources(sources)
        used_ai = bool(result.get("used_ai"))
        uncertain = bool(result.get("uncertain"))

        parts = [summary]
        if rendered:
            parts.append(f"**Cited sources:**\n{rendered}")
        if uncertain:
            parts.append(
                ":orange-badge[Uncertainty notice] Conflicting dates were detected across "
                "messages (e.g., Dec 08 vs. Dec 10). Verify against the linked original messages."
            )
        engine_label = "Rayu AI" if used_ai else "Extractive fallback (offline)"
        return {
            "mode": f"/today · {engine_label}",
            "reply": "\n\n".join(parts),
            "sources": sources,
            "uncertain": uncertain,
        }

    query = cleaned[4:].strip() if cleaned.lower().startswith("/ask") else cleaned
    hits = ws.search.search(query, chat_id=chat_id, limit=5)
    if not hits:
        note = ""
        if any("\u1780" <= ch <= "\u17ff" for ch in query):
            note = (
                "\n\n:red-badge[Known BUG-02 demonstrated] `src/message_search.py` currently uses "
                "ASCII `[a-z0-9]+`, so Khmer-only queries return 0 matches. Scheduled for fix in **v0.2.0** "
                "using SQLite FTS5 `trigram`."
            )
        return {
            "mode": "/ask · 0 hits",
            "reply": f"No matching messages found for **{query}**.{note}",
            "sources": [],
            "uncertain": False,
        }

    lines = [f"Top matches for **“{query}”**:"]
    for idx, hit in enumerate(hits, start=1):
        msg = hit.message
        link = message_link(msg.chat_id, msg.message_id)
        lines.append(
            f"{idx}. **{msg.sender_name or 'Member'}** ({format_ict(msg.date)}) · "
            f"`score {hit.score:.2f}`\n"
            f"   > {msg.text}\n"
            f"   Source: [{link}]({link})"
        )
    return {
        "mode": f"/ask · {len(hits)} hit(s)",
        "reply": "\n\n".join(lines),
        "sources": hits,
        "uncertain": False,
    }


with chat_col:
    with st.container(border=True):
        st.subheader(":material/chat: Test `/ask` and `/today`")
        st.caption(
            "Ask a natural question, run `/today`, or try a Khmer query like `ប្រឡង` to see "
            "both working MVP behavior and live BUG-02 verification."
        )

        # Render existing chat history
        for entry in st.session_state.sandbox_chat_history:
            with st.chat_message(entry["role"]):
                if entry.get("mode"):
                    st.caption(entry["mode"])
                st.markdown(entry["content"])

        prompt = st.chat_input("Ask JumnuyBot a question or type /today...")

        if not st.session_state.sandbox_chat_history:
            suggestion_slot = st.empty()
            picked = suggestion_slot.pills(
                "Quick prompts",
                options=list(SUGGESTIONS.keys()),
                label_visibility="collapsed",
            )
            if picked:
                prompt = SUGGESTIONS[picked]
            if prompt:
                suggestion_slot.empty()

        if prompt:
            st.session_state.sandbox_chat_history.append(
                {"role": "user", "content": prompt}
            )
            with st.chat_message("user"):
                st.markdown(prompt)

            outcome = _run_bot_query(prompt, selected_chat_id)
            st.session_state.sandbox_chat_history.append(
                {
                    "role": "assistant",
                    "content": outcome["reply"],
                    "mode": outcome["mode"],
                }
            )
            with st.chat_message("assistant"):
                st.caption(str(outcome["mode"]))
                st.markdown(str(outcome["reply"]))
            st.rerun()

with feed_col:
    with st.container(border=True):
        st.subheader(":material/add_comment: Post a class message")
        st.caption(
            "Simulate a lecturer or class rep posting in the group. Ingestion refuses unauthorized "
            "groups and invalidates cached searches automatically."
        )
        with st.form("ingest_message_form", border=False):
            sender_name = st.text_input("Sender", value="Dr. Sokha")
            new_text = st.text_area(
                "Message text",
                placeholder="e.g., Quiz 2 moved to Friday Dec 14 at 10:00 AM in Room A102.",
                height=82,
            )
            submitted = st.form_submit_button(
                "Send to group",
                icon=":material/send:",
                type="primary",
                width="stretch",
            )
            if submitted:
                if not new_text.strip():
                    st.warning("Enter a non-empty message first.")
                else:
                    ws.next_message_id += 1
                    stored = ws.ingestor.ingest(
                        chat_id=selected_chat_id,
                        message_id=ws.next_message_id,
                        text=new_text.strip(),
                        date=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        user_id=DEMO_ADMIN_ID,
                        sender_name=sender_name.strip() or "Lecturer",
                    )
                    if stored is None:
                        st.error(
                            "Message refused by `MessageIngestor` — this group is not authorized yet.",
                            icon=":material/lock:",
                        )
                    else:
                        st.toast(
                            f"Stored message #{stored.message_id} and invalidated search cache.",
                            icon=":material/check_circle:",
                        )
                        st.rerun()

    with st.container(border=True):
        messages = ws.db.list_messages(selected_chat_id)
        st.subheader(f":material/history: Stored group messages ({len(messages)})")
        if not messages:
            st.caption(
                "No messages stored for this group yet. Authorize the group and post an "
                "announcement above to see it indexed immediately."
            )
        else:
            with st.container(height=360, border=False):
                for msg in reversed(messages):
                    with st.container(border=True):
                        with st.container(horizontal=True, vertical_alignment="center"):
                            st.markdown(f"**{msg.sender_name or 'Unknown'}**")
                            st.caption(f"#{msg.message_id} · {format_ict(msg.date)}")
                        st.write(msg.text)
