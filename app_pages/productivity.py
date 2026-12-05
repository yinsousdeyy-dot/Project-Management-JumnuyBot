"""Student productivity hub: live F03 deadlines, candidate capture, and reminders."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pandas as pd
import streamlit as st

from app_core.workspace import (
    DEMO_GROUPS,
    DEMO_STUDENT_ID,
    ICT,
    extract_deadline_candidates,
    format_ict,
    get_workspace,
    now_ict,
)

ws = get_workspace()

st.title("Student productivity hub")
st.caption(
    "Interactive preview of **F03 (Assignment & Deadline Manager)** wired directly to JumnuyBot's "
    "real `assignments` and `reminders` SQLite tables in `src/config.py`, operating in Cambodia "
    "local time (`Asia/Phnom_Penh`, UTC+7)."
)

all_assignments = ws.db.list_assignments()
all_reminders = ws.db.list_reminders()

candidates = [a for a in all_assignments if a["status"] == "candidate"]
confirmed = [a for a in all_assignments if a["status"] == "confirmed"]
done = [a for a in all_assignments if a["status"] == "done"]
pending_reminders = [r for r in all_reminders if not r["sent"]]

# KPI row
with st.container(horizontal=True):
    st.metric("Tracked deadlines", len(all_assignments), border=True)
    st.metric(
        "Needs confirmation",
        len(candidates),
        delta="Human-in-the-loop review" if candidates else "All reviewed",
        delta_color="off",
        border=True,
    )
    st.metric("Confirmed upcoming", len(confirmed), border=True)
    st.metric(
        "Completed",
        len(done),
        delta=f"{len(pending_reminders)} reminders queued",
        delta_color="normal",
        border=True,
    )

# Section 1: Add deadline form + candidate extraction from group messages
left_col, right_col = st.columns([1.15, 1])

with left_col:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/add_task: Add assignment & schedule reminder")
        with st.form("add_assignment_form", border=False):
            title = st.text_input(
                "Assignment or exam title",
                placeholder="e.g., CS301 Sprint 5 Bug-Fix PR submission",
            )
            c1, c2 = st.columns(2)
            with c1:
                due_day = st.date_input(
                    "Due date (Cambodia ICT)",
                    value=(now_ict() + timedelta(days=3)).date(),
                )
            with c2:
                due_time = st.time_input("Due time (ICT)", value=time(23, 59))

            c3, c4 = st.columns(2)
            with c3:
                course_id = st.selectbox(
                    "Course group",
                    options=list(DEMO_GROUPS.keys()),
                    format_func=lambda cid: DEMO_GROUPS[cid]["code"],
                )
            with c4:
                lead_options = {
                    "30 minutes before": 30,
                    "60 minutes before (default)": 60,
                    "3 hours before": 180,
                    "1 day before": 1440,
                }
                lead_label = st.selectbox("Reminder lead time", list(lead_options.keys()), index=1)

            status_choice = st.segmented_control(
                "Initial status",
                options=["confirmed", "candidate"],
                default="confirmed",
            ) or "confirmed"

            if st.form_submit_button(
                "Save deadline & queue reminder",
                icon=":material/notification_add:",
                type="primary",
                width="stretch",
            ):
                if not title.strip():
                    st.warning("Enter an assignment title first.")
                else:
                    due_ict = datetime.combine(due_day, due_time, tzinfo=ICT)
                    due_utc = due_ict.astimezone(timezone.utc)
                    remind_utc = due_utc - timedelta(minutes=lead_options[lead_label])

                    asg_id = ws.db.add_assignment(
                        title=title.strip(),
                        due_date=due_utc.isoformat(timespec="seconds"),
                        source_chat_id=course_id,
                        owner_user_id=DEMO_STUDENT_ID,
                        status=status_choice,
                    )
                    ws.db.add_reminder(
                        assignment_id=asg_id,
                        user_id=DEMO_STUDENT_ID,
                        remind_at=remind_utc.isoformat(timespec="seconds"),
                        sent=0,
                    )
                    st.toast(
                        f"Saved '{title.strip()}' with reminder at {format_ict(remind_utc.isoformat())}.",
                        icon=":material/check_circle:",
                    )
                    st.rerun()

with right_col:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/auto_fix_high: Detected deadlines from class chat")
        st.caption(
            "Scans ingested group announcements for exam/assignment cues so students confirm "
            "candidate tasks before creating reminders."
        )
        cs_messages = ws.db.list_messages(-1002145678901)
        detected = extract_deadline_candidates(cs_messages)
        existing_sources = {
            (a.get("source_chat_id"), a.get("source_message_id")) for a in all_assignments
        }

        if not detected:
            st.caption("No deadline announcements detected in the class feed yet.")
        else:
            with st.container(height=285, border=False):
                for msg in detected:
                    already_tracked = (msg.chat_id, msg.message_id) in existing_sources
                    with st.container(border=True):
                        st.caption(f"{msg.sender_name} · #{msg.message_id} · {format_ict(msg.date)}")
                        st.write(msg.text)
                        if already_tracked:
                            st.badge("Tracked in deadlines", icon=":material/check:", color="green")
                        else:
                            if st.button(
                                "Capture as candidate",
                                key=f"capture_{msg.message_id}",
                                icon=":material/add:",
                                width="content",
                            ):
                                short_title = msg.text.split(".")[0][:72].strip()
                                due_utc = (now_ict() + timedelta(days=4)).astimezone(timezone.utc)
                                asg_id = ws.db.add_assignment(
                                    title=short_title,
                                    due_date=due_utc.isoformat(timespec="seconds"),
                                    source_chat_id=msg.chat_id,
                                    source_message_id=msg.message_id,
                                    owner_user_id=DEMO_STUDENT_ID,
                                    status="candidate",
                                )
                                ws.db.add_reminder(
                                    assignment_id=asg_id,
                                    user_id=DEMO_STUDENT_ID,
                                    remind_at=(due_utc - timedelta(hours=1)).isoformat(timespec="seconds"),
                                    sent=0,
                                )
                                st.toast("Captured candidate deadline.", icon=":material/task_alt:")
                                st.rerun()

# Section 2: Active deadline board with live actions
with st.container(border=True):
    with st.container(horizontal=True, vertical_alignment="center"):
        st.subheader(":material/calendar_month: Assignment & deadline tracker")
        status_filter = (
            st.segmented_control(
                "Filter deadlines",
                options=["All", "Candidate", "Confirmed", "Done"],
                default="All",
                label_visibility="collapsed",
            )
            or "All"
        )

    filtered = [
        a
        for a in all_assignments
        if status_filter == "All" or a["status"].lower() == status_filter.lower()
    ]

    if not filtered:
        st.caption(f"No assignments with status **{status_filter}**.")
    else:
        now_utc = datetime.now(timezone.utc)
        for item in filtered:
            asg_id = int(item["id"])
            status = str(item["status"])
            badge_color = (
                "green" if status == "done" else ("blue" if status == "confirmed" else "orange")
            )

            # Calculate urgency label
            urgency_text = "No due date"
            if item.get("due_date"):
                try:
                    due_dt = datetime.fromisoformat(str(item["due_date"]).replace("Z", "+00:00"))
                    if due_dt.tzinfo is None:
                        due_dt = due_dt.replace(tzinfo=timezone.utc)
                    delta_hours = (due_dt - now_utc).total_seconds() / 3600
                    if status == "done":
                        urgency_text = "Completed"
                    elif delta_hours < 0:
                        urgency_text = f"Overdue by {abs(int(delta_hours))}h"
                    elif delta_hours < 48:
                        urgency_text = f"Due in {int(delta_hours)}h"
                    else:
                        urgency_text = f"Due in {int(delta_hours // 24)} days"
                except ValueError:
                    pass

            with st.container(border=True):
                info_col, action_col = st.columns([2.2, 1.3], vertical_alignment="center")
                with info_col:
                    with st.container(horizontal=True, vertical_alignment="center"):
                        st.markdown(f"**{item['title']}**")
                        st.badge(status.capitalize(), color=badge_color)
                    st.caption(
                        f"Due: **{format_ict(str(item.get('due_date') or ''))}** ({urgency_text}) · "
                        f"ID #{asg_id}"
                    )
                with action_col:
                    with st.container(horizontal=True, horizontal_alignment="right"):
                        if status == "candidate":
                            if st.button("Confirm", key=f"confirm_{asg_id}", icon=":material/check:", type="primary"):
                                ws.db.update_assignment(asg_id, status="confirmed")
                                st.toast("Deadline confirmed.", icon=":material/check_circle:")
                                st.rerun()
                        if status != "done":
                            if st.button("Done", key=f"done_{asg_id}", icon=":material/task_alt:"):
                                ws.db.update_assignment(asg_id, status="done")
                                st.toast("Marked complete!", icon=":material/celebration:")
                                st.rerun()
                            if st.button("+1d", key=f"push_{asg_id}", help="Reschedule due date by +1 day"):
                                try:
                                    old_dt = datetime.fromisoformat(
                                        str(item["due_date"]).replace("Z", "+00:00")
                                    )
                                    new_dt = old_dt + timedelta(days=1)
                                    ws.db.update_assignment(
                                        asg_id, due_date=new_dt.isoformat(timespec="seconds")
                                    )
                                    st.toast("Rescheduled +1 day.", icon=":material/update:")
                                    st.rerun()
                                except Exception:
                                    pass
                        if st.button("Delete", key=f"del_{asg_id}", icon=":material/delete:"):
                            ws.db.delete_assignment(asg_id)
                            st.toast("Assignment removed.", icon=":material/delete:")
                            st.rerun()

# Section 3: Workload chart + Reminder dispatch preview
chart_col, rem_col = st.columns([1, 1.35])

with chart_col:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/bar_chart: Workload by status")
        status_df = pd.DataFrame(
            {
                "Status": ["Candidate", "Confirmed", "Done"],
                "Count": [len(candidates), len(confirmed), len(done)],
            }
        )
        st.bar_chart(status_df, x="Status", y="Count", horizontal=True)
        total_active = len(candidates) + len(confirmed)
        completion_pct = int((len(done) / len(all_assignments)) * 100) if all_assignments else 0
        st.progress(completion_pct / 100, text=f"Completion rate: {completion_pct}% ({total_active} active)")

with rem_col:
    with st.container(border=True, height="stretch"):
        st.subheader(":material/notifications_active: Scheduled reminder queue")
        st.caption(
            "Stored in SQLite `reminders`. In v0.3.0, Telegram's `JobQueue` polls this table every "
            "60 seconds to deliver timely alerts."
        )
        asg_lookup = {int(a["id"]): a["title"] for a in all_assignments}
        rem_rows = [
            {
                "Assignment": asg_lookup.get(int(r["assignment_id"]), f"Assignment #{r['assignment_id']}"),
                "Remind at (ICT)": format_ict(str(r["remind_at"])),
                "Status": "Sent" if r["sent"] else "Queued",
            }
            for r in all_reminders
            if int(r["assignment_id"]) in asg_lookup
        ]
        if rem_rows:
            st.dataframe(pd.DataFrame(rem_rows), hide_index=True)
        else:
            st.caption("No reminders queued yet. Add a deadline above to schedule one.")
