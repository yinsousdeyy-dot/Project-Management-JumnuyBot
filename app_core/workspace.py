"""Shared session workspace wiring JumnuyBot's real `src/` modules to Streamlit.

Each browser session receives an isolated in-memory SQLite `Database` backed by
the exact Sprint 3/4 feature modules (`GroupConnector`, `AccessController`,
`MessageIngestor`, `MessageSearch`, `AnnouncementSummarizer`). No external
database or secret token is required to boot on Streamlit Community Cloud; if
`RAYU_API_KEY` is configured in Streamlit Secrets, live AI summarization is
enabled automatically while keeping deterministic extractive fallback otherwise.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import streamlit as st

from src.access_control import AccessController
from src.announcement_summary import AnnouncementSummarizer
from src.config import Database, Settings
from src.group_connector import GroupConnector
from src.message_ingestion import MessageIngestor
from src.message_search import MessageSearch, TTLCache
from src.models import Message

ICT = timezone(timedelta(hours=7))

DEMO_ADMIN_ID = 900001
DEMO_STUDENT_ID = 900102
GITHUB_REPO_URL = "https://github.com/yinsousdeyy-dot/Project-Management-JumnuyBot"

DEMO_GROUPS: dict[int, dict[str, Any]] = {
    -1002145678901: {
        "title": "CS301 — Software Engineering (Class Group)",
        "code": "CS301",
        "authorized_by_default": True,
    },
    -1002145678902: {
        "title": "MATH202 — Applied Statistics (Class Group)",
        "code": "MATH202",
        "authorized_by_default": False,
    },
}

_DEADLINE_HINT_RE = re.compile(
    r"\b(deadline|due|submit|exam|quiz|midterm|final|assignment|project|lab)\b",
    re.IGNORECASE,
)


@dataclass
class DemoWorkspace:
    """Isolated per-session JumnuyBot runtime built on real `src/` modules."""

    settings: Settings
    db: Database
    cache: TTLCache
    groups: GroupConnector
    access: AccessController
    ingestor: MessageIngestor
    search: MessageSearch
    summarizer: AnnouncementSummarizer
    next_message_id: int = 200


def _read_optional_secret(key: str, default: str = "") -> str:
    """Safely read an optional value from `st.secrets` or environment."""

    try:
        if key in st.secrets:
            val = str(st.secrets[key]).strip()
            if val:
                return val
    except Exception:
        pass
    return os.environ.get(key, default).strip() or default


def now_ict() -> datetime:
    """Return the current timestamp in Cambodia local time (UTC+7)."""

    return datetime.now(ICT)


def format_ict(iso_str: str) -> str:
    """Format an ISO-8601 timestamp into readable Cambodia local time."""

    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ICT).strftime("%b %d, %H:%M ICT")
    except ValueError:
        return iso_str


def build_demo_workspace() -> DemoWorkspace:
    """Create a fresh in-memory JumnuyBot workspace pre-seeded with class data."""

    rayu_api_key = _read_optional_secret("RAYU_API_KEY", "")
    rayu_base_url = _read_optional_secret(
        "RAYU_BASE_URL", "https://gateway.rayucode.com/v1"
    )
    rayu_model = _read_optional_secret(
        "RAYU_MODEL", "deepseek-v4.1-flash-1017-cloud"
    )
    bot_username = _read_optional_secret("BOT_USERNAME", "jumnuybot")

    settings = Settings(
        telegram_bot_token="",
        rayu_api_key=rayu_api_key,
        rayu_base_url=rayu_base_url,
        rayu_model=rayu_model,
        database_path=":memory:",
        cache_ttl_seconds=300,
        default_timezone="Asia/Phnom_Penh",
        reminder_lead_minutes=60,
        admin_user_ids=(DEMO_ADMIN_ID,),
        bot_username=bot_username,
    )

    db = Database(":memory:")
    db.initialize()
    cache = TTLCache(settings.cache_ttl_seconds)
    groups = GroupConnector(db, settings)
    access = AccessController(settings, db)
    ingestor = MessageIngestor(db, cache=cache)
    search = MessageSearch(db, cache=cache, ttl_seconds=settings.cache_ttl_seconds)
    summarizer = AnnouncementSummarizer(settings, db=db)

    ws = DemoWorkspace(
        settings=settings,
        db=db,
        cache=cache,
        groups=groups,
        access=access,
        ingestor=ingestor,
        search=search,
        summarizer=summarizer,
    )
    _seed_workspace(ws)
    return ws


def _seed_workspace(ws: DemoWorkspace) -> None:
    """Populate realistic university class groups, messages, assignments, reminders."""

    ws.db.upsert_user(
        DEMO_ADMIN_ID,
        username="lecturer_sokha",
        timezone="Asia/Phnom_Penh",
        alert_lead_minutes=60,
    )
    ws.db.upsert_user(
        DEMO_STUDENT_ID,
        username="student_dara",
        timezone="Asia/Phnom_Penh",
        alert_lead_minutes=60,
    )

    for chat_id, meta in DEMO_GROUPS.items():
        ws.groups.on_bot_added(chat_id, meta["title"], DEMO_ADMIN_ID)
        if meta["authorized_by_default"]:
            ws.groups.on_authorize(chat_id, DEMO_ADMIN_ID)

    now_utc = datetime.now(timezone.utc)
    today_morning_utc = now_utc.replace(hour=2, minute=15, second=0, microsecond=0)
    today_midday_utc = now_utc.replace(hour=4, minute=30, second=0, microsecond=0)
    today_late_utc = now_utc.replace(hour=6, minute=10, second=0, microsecond=0)
    yesterday_utc = now_utc - timedelta(days=1)
    two_days_ago_utc = now_utc - timedelta(days=2)

    cs_chat = -1002145678901
    seed_messages = [
        (
            101,
            "Announcement: Software Engineering Midterm Exam is scheduled for Dec 12 at 09:00 AM in Room B204. Covers Agile Scrum, Git workflows, and SQLite design.",
            two_days_ago_utc.isoformat(timespec="seconds"),
            DEMO_ADMIN_ID,
            "Dr. Sokha",
        ),
        (
            102,
            "Lab 4 Assignment deadline: please submit your GitHub pull request link and unit test report on LMS before Dec 08 at 23:59 ICT.",
            yesterday_utc.isoformat(timespec="seconds"),
            DEMO_ADMIN_ID,
            "Dr. Sokha",
        ),
        (
            103,
            "Today's lecture update: Session 9/10 Final Project Presentation slides and Handoff PDF are due Dec 05. Each team gets 15 min demo + 15 min Q&A.",
            today_morning_utc.isoformat(timespec="seconds"),
            DEMO_ADMIN_ID,
            "Dr. Sokha",
        ),
        (
            104,
            "Reminder from class rep: Sprint 4 Quiz on CI/CD pipelines and test reliability opens today at 14:00 ICT on LMS (20 minutes, closed book).",
            today_midday_utc.isoformat(timespec="seconds"),
            900205,
            "Class Rep Sophea",
        ),
        (
            105,
            "Update on Lab 4 Assignment: deadline extended from Dec 08 to Dec 10 so teams can finish their final presentation rehearsal first.",
            today_late_utc.isoformat(timespec="seconds"),
            DEMO_ADMIN_ID,
            "Dr. Sokha",
        ),
        (
            106,
            "សេចក្តីជូនដំណឹង: កិច្ចការ Lab 4 (assignment) និងប្រឡង Midterm (exam) ត្រូវពិនិត្យក្នុង LMS ឱ្យបានមុនថ្ងៃកំណត់។",
            today_late_utc.isoformat(timespec="seconds"),
            900205,
            "Class Rep Sophea",
        ),
    ]

    for msg_id, text, ts, uid, sender in seed_messages:
        ws.ingestor.ingest(
            chat_id=cs_chat,
            message_id=msg_id,
            text=text,
            date=ts,
            user_id=uid,
            sender_name=sender,
        )

    # Seed F03 assignments & reminders using real src.config.Database CRUD
    today_ict = now_ict().replace(minute=0, second=0, microsecond=0)
    a1 = ws.db.add_assignment(
        title="Final Project Presentation & Handoff PDF (Session 9/10)",
        due_date=(today_ict + timedelta(days=2, hours=10)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        source_chat_id=cs_chat,
        source_message_id=103,
        owner_user_id=DEMO_STUDENT_ID,
        status="confirmed",
    )
    a2 = ws.db.add_assignment(
        title="Lab 4 GitHub PR & Unit Test Report (extended deadline)",
        due_date=(today_ict + timedelta(days=5, hours=16)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        source_chat_id=cs_chat,
        source_message_id=105,
        owner_user_id=DEMO_STUDENT_ID,
        status="candidate",
    )
    a3 = ws.db.add_assignment(
        title="CS301 Midterm Exam (Room B204, 09:00 ICT)",
        due_date=(today_ict + timedelta(days=8, hours=2)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        source_chat_id=cs_chat,
        source_message_id=101,
        owner_user_id=DEMO_STUDENT_ID,
        status="confirmed",
    )
    ws.db.add_assignment(
        title="Sprint 3 Architecture Review & Release PR",
        due_date=(today_ict - timedelta(days=3)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        source_chat_id=cs_chat,
        source_message_id=101,
        owner_user_id=DEMO_STUDENT_ID,
        status="done",
    )

    # Schedule reminders (60 min and 24h lead previews)
    ws.db.add_reminder(
        assignment_id=a1,
        user_id=DEMO_STUDENT_ID,
        remind_at=(today_ict + timedelta(days=2, hours=9)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        sent=0,
    )
    ws.db.add_reminder(
        assignment_id=a2,
        user_id=DEMO_STUDENT_ID,
        remind_at=(today_ict + timedelta(days=5, hours=15)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        sent=0,
    )
    ws.db.add_reminder(
        assignment_id=a3,
        user_id=DEMO_STUDENT_ID,
        remind_at=(today_ict + timedelta(days=7, hours=2)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        sent=0,
    )


def get_workspace() -> DemoWorkspace:
    """Return or initialize the per-session JumnuyBot workspace."""

    if "jumnuy_ws" not in st.session_state:
        st.session_state.jumnuy_ws = build_demo_workspace()
    if "sandbox_chat_history" not in st.session_state:
        st.session_state.sandbox_chat_history = []
    if "active_group_id" not in st.session_state:
        st.session_state.active_group_id = -1002145678901
    if "feature_votes" not in st.session_state:
        st.session_state.feature_votes = {
            "F03: Automated deadline reminders": 18,
            "v0.2: Khmer search + photo/PDF captions": 16,
            "F02: Lecture PDF & slide Q&A (OCR)": 12,
            "F04: Practice quizzes & flashcards": 7,
            "F05: Group-project task coordinator": 5,
        }
    return st.session_state.jumnuy_ws


def reset_workspace() -> None:
    """Reset the interactive session database and chat history cleanly."""

    st.session_state.jumnuy_ws = build_demo_workspace()
    st.session_state.sandbox_chat_history = []
    st.session_state.active_group_id = -1002145678901


def extract_deadline_candidates(messages: list[Message]) -> list[Message]:
    """Return messages that mention assignment/exam/deadline cues."""

    return [m for m in messages if _DEADLINE_HINT_RE.search(m.text or "")]


@st.cache_data(ttl=3600)
def get_verified_project_catalog() -> dict[str, Any]:
    """Return verified project facts, bugs, technical debt, and roadmap data."""

    features = [
        {
            "Feature": "F01: Class-group memory (MVP)",
            "Status": "Working (with P0 bugs)",
            "Completion": 85,
            "Modules / Tables": "group_connector, access_control, message_ingestion, message_search, announcement_summary, source_references",
            "Next milestone": "v0.2.0 stabilization",
        },
        {
            "Feature": "F03: Assignment & deadline manager",
            "Status": "Storage only (~25%)",
            "Completion": 25,
            "Modules / Tables": "assignments & reminders tables + CRUD in src/config.py (interactive demo on Productivity page)",
            "Next milestone": "v0.3.0 JobQueue + pilot",
        },
        {
            "Feature": "F02: Lecture & document assistant",
            "Status": "Not started",
            "Completion": 0,
            "Modules / Tables": "Planned: PDF/PPTX parser, Khmer/English OCR, hybrid vector search",
            "Next milestone": "v1.0.0 post-pilot",
        },
        {
            "Feature": "F04: Exam preparation",
            "Status": "Not started",
            "Completion": 0,
            "Modules / Tables": "Planned: Grounded quizzes & flashcards (requires F02)",
            "Next milestone": "v1.1+ deferred",
        },
        {
            "Feature": "F05: Group-project coordination",
            "Status": "Not started",
            "Completion": 0,
            "Modules / Tables": "Planned: Task owners, check-ins, meeting recaps",
            "Next milestone": "v1.1+ deferred",
        },
    ]

    bugs_and_debt = [
        {
            "ID": "BUG-01",
            "Type": "Bug",
            "Severity": "P0 Critical",
            "Release": "v0.2.0",
            "Area": "src/bot_handlers.py:717",
            "Summary": "Photo, PDF, and document captions dropped because handler uses filters.TEXT without filters.CAPTION.",
            "Remediation": "Switch filter to (filters.TEXT | filters.CAPTION) & ~filters.COMMAND and add PTB routing E2E tests.",
        },
        {
            "ID": "BUG-02",
            "Type": "Bug",
            "Severity": "P0 Critical",
            "Release": "v0.2.0",
            "Area": "src/message_search.py:43",
            "Summary": "Khmer Unicode text dropped by ASCII-only tokenizer [a-z0-9]+, causing empty search results.",
            "Remediation": "Add Unicode/Khmer tokenization, SQLite FTS5 trigram index, and bilingual Khmer-English intent synonyms.",
        },
        {
            "ID": "BUG-03",
            "Type": "Bug",
            "Severity": "P1 High",
            "Release": "v0.2.0",
            "Area": "src/announcement_summary.py:497",
            "Summary": "/today hardcodes UTC (London 0:00) instead of Cambodia local time (Asia/Phnom_Penh, UTC+7).",
            "Remediation": "Default DEFAULT_TIMEZONE to Asia/Phnom_Penh and query SQL UTC bounds for the local calendar day.",
        },
        {
            "ID": "BUG-04",
            "Type": "Bug",
            "Severity": "P2 Medium",
            "Release": "v0.3.0",
            "Area": "src/source_references.py:107",
            "Summary": "t.me/c/ citation links do not open in basic (non-supergroup) Telegram groups.",
            "Remediation": "Detect non-supergroup IDs (missing -100 prefix), suppress broken links, and reply directly when possible.",
        },
        {
            "ID": "BUG-05",
            "Type": "Bug",
            "Severity": "P2 Medium",
            "Release": "v0.3.0",
            "Area": "src/bot_handlers.py:716",
            "Summary": "Edited lecturer announcements are not updated; INSERT OR IGNORE keeps stale deadlines.",
            "Remediation": "Handle EDITED_MESSAGE updates, add update_message_text(), and invalidate search cache.",
        },
        {
            "ID": "BUG-06",
            "Type": "Bug",
            "Severity": "P2 Medium",
            "Release": "v0.2.0",
            "Area": "src/group_connector.py:52",
            "Summary": "Static ADMIN_USER_IDS allow-list on main requires restarts for new lecturers (PR #29 sits on develop).",
            "Remediation": "Release PR #29 to main for group-admin self-authorization and deduplicate auth helpers.",
        },
        {
            "ID": "BUG-07",
            "Type": "Bug",
            "Severity": "P3 Low",
            "Release": "v0.2.0",
            "Area": "src/message_search.py:86",
            "Summary": "Unbounded TTLCache size and static BOT_USERNAME env dependency for @mention detection.",
            "Remediation": "Add LRU max_entries cap to TTLCache and resolve runtime context.bot.username dynamically.",
        },
        {
            "ID": "TD-01",
            "Type": "Tech Debt",
            "Severity": "P0 Critical",
            "Release": "v0.2.0",
            "Area": "src/bot_services.py:64-87",
            "Summary": "Single global threading.Lock + concurrent_updates(False) + blocking 30s HTTP AI call stalls all groups.",
            "Remediation": "Use async httpx outside DB locks, enable SQLite WAL mode, and set concurrent_updates(True).",
        },
        {
            "ID": "TD-02",
            "Type": "Tech Debt",
            "Severity": "P0 Critical",
            "Release": "v0.2.0",
            "Area": "src/message_search.py:252",
            "Summary": "Full-history list_messages(chat_id) RAM scan degrades linearly after 6 months of semester chat.",
            "Remediation": "Push date bounds into indexed SQL queries and use SQLite FTS5 for sub-10ms top-K retrieval.",
        },
        {
            "ID": "TD-03",
            "Type": "Tech Debt",
            "Severity": "P0 Critical",
            "Release": "v0.3.0",
            "Area": "src/config.py:161-184",
            "Summary": "Orphaned F03 assignments & reminders schema on main with zero scheduler or reminder delivery.",
            "Remediation": "Wire PTB JobQueue (60s dispatch loop) + student confirmation UI for extracted deadlines.",
        },
        {
            "ID": "TD-04",
            "Type": "Tech Debt",
            "Severity": "P2 Medium",
            "Release": "v0.3.0",
            "Area": "src/config.py:253",
            "Summary": "No PRAGMA user_version schema migrations or ON DELETE CASCADE foreign key enforcement.",
            "Remediation": "Add versioned SQL migrations and PRAGMA foreign_keys = ON; defer Postgres until >100 groups.",
        },
        {
            "ID": "TD-05",
            "Type": "Tech Debt",
            "Severity": "P1 High",
            "Release": "v0.3.0",
            "Area": "Deployment & Ops",
            "Summary": "Telegram worker has no Dockerfile, process supervisor, backups, or live error monitoring.",
            "Remediation": "Containerize worker, deploy on managed VPS/PaaS with daily encrypted SQLite backups & telemetry.",
        },
        {
            "ID": "TD-06",
            "Type": "Tech Debt",
            "Severity": "P1 High",
            "Release": "v0.3.0",
            "Area": "src/config.py:418",
            "Summary": "No /purge command, no retention TTL auto-delete, and prior local credential needs rotation.",
            "Remediation": "Add admin /purge + 180-day retention purge, rotate all tokens/keys, update AI consent copy.",
        },
        {
            "ID": "TD-07",
            "Type": "Tech Debt",
            "Severity": "P2 Medium",
            "Release": "v0.3.0",
            "Area": "src/announcement_summary.py:507",
            "Summary": "Prompt-injection exposure, uncapped input characters, and unmeasured Rayu AI token spend.",
            "Remediation": "Separate system/data prompts, cap chars/message, add 60s /today cooldown, log token usage.",
        },
        {
            "ID": "TD-08",
            "Type": "Tech Debt",
            "Severity": "P1 High",
            "Release": "v0.2.0",
            "Area": "Git & Jira Governance",
            "Summary": "4 unstarted epics in backlog, Jira/code drift, 6,310-LOC unmerged SCRUM-47 branch, and dead App.py.",
            "Remediation": "Reconcile Jira with main @ 2626c22, icebox F02/F04/F05, split SCRUM-47, remove App.py.",
        },
        {
            "ID": "TD-09",
            "Type": "Tech Debt",
            "Severity": "P3 Low",
            "Release": "v0.2.0",
            "Area": "tests/ & bot_handlers.py:684",
            "Summary": "No PTB caption-filter routing test, no 25k-message benchmark, and minimal error trace logging.",
            "Remediation": "Add Application.process_update() caption tests, CI latency benchmark, and redacted tracebacks.",
        },
    ]

    roadmap_releases = [
        {
            "version": "v0.2.0",
            "title": "Stabilization, Khmer support & scale patch",
            "timeline": "Sprint 5 · 1–2 weeks",
            "priority": "Pilot blocker",
            "color": "red",
            "goal": "Eliminate silent classroom message loss, enable Khmer search & Cambodia UTC+7, and fix the 6-month scaling cliff.",
            "items": [
                "Ingest photo, PDF, and document captions (BUG-01).",
                "Enable Khmer & bilingual search via SQLite FTS5 trigram + intent synonyms (BUG-02, TD-02).",
                "Switch /today and defaults to Asia/Phnom_Penh (UTC+7) with indexed SQL date bounds (BUG-03).",
                "Enable SQLite WAL mode, async httpx AI calls outside DB locks, and concurrent_updates(True) (TD-01).",
                "Release PR #29 (group-admin self-authorization), clean up App.py & stale branches, and sync Jira (BUG-06, TD-08).",
            ],
            "exit_criteria": "p95 search latency < 150 ms on 25,000 synthetic messages; Khmer & captioned media E2E tests green in CI.",
        },
        {
            "version": "v0.3.0",
            "title": "F03 deadlines & reminders + supervised university pilot",
            "timeline": "Sprints 6–7 · 2–3 weeks",
            "priority": "Core MVP promise",
            "color": "blue",
            "goal": "Deliver automated assignment deadline reminders, harden privacy/hosting, and launch a 2–3 class-group pilot.",
            "items": [
                "Integrate PTB JobQueue scheduler polling due reminders every 60s with idempotent delivery (TD-03).",
                "Ship human-in-the-loop deadline extraction (Khmer + English) with Confirm / Edit / Dismiss buttons.",
                "Add /deadlines, /remind, /timezone, admin /purge, and 180-day automated data retention (TD-06).",
                "Add edited-message updates, supergroup link checks, prompt-injection hardening, and rate limits (BUG-04/05, TD-07).",
                "Deploy containerized worker with rotated keys, daily encrypted SQLite backups, and telemetry (TD-05).",
            ],
            "exit_criteria": "99%+ uptime over a 2-week pilot across 2–3 real class groups with baseline KPI telemetry recorded.",
        },
        {
            "version": "v1.0.0",
            "title": "F02 lecture & document assistant + hybrid semantic search",
            "timeline": "Post-pilot · 4–6 weeks",
            "priority": "Post-pilot expansion",
            "color": "green",
            "goal": "Unlock lecturer-uploaded PDFs, slides, and images once pilot retention and AI unit costs are validated.",
            "items": [
                "Extract searchable text from authorized group PDFs, PPTX/DOCX slides, and schedule images (Khmer + English OCR).",
                "Combine SQLite FTS5 keyword search with multilingual embeddings (e.g., bge-m3 via sqlite-vec / pgvector).",
                "Support Telegram Forum Topics (course channels organized by week) and opt-in /week digests.",
            ],
            "exit_criteria": "Students retrieve page-cited answers from uploaded syllabi & lecture slides in under 3 seconds.",
        },
        {
            "version": "v1.1+",
            "title": "Deferred future epics (F04 exam prep, F05 coordinator & scale)",
            "timeline": "Conditional on v1.0 demand",
            "priority": "Explicitly deferred",
            "color": "gray",
            "goal": "Parked in the post-pilot icebox until F01–F03 prove sustained student adoption and institutional sponsorship.",
            "items": [
                "F04 Exam Preparation: Grounded practice quizzes and flashcards generated strictly from verified F02 materials.",
                "F05 Group-Project Coordinator: Task ownership tracking, check-in nudges, and student meeting recaps.",
                "Institutional Scale: PostgreSQL + webhook architecture (>100 active groups) and Moodle / Google Classroom sync.",
            ],
            "exit_criteria": "Triggered only after v1.0 pilot demonstrates recurring weekly retention and viable per-group unit economics.",
        },
    ]

    pilot_kpis = [
        {
            "Metric": "Time to find information",
            "Measurement": "Median bot response latency + student survey vs. manual Telegram scroll",
            "Gate for v1.0": "Demonstrates measurable time saved over native Telegram search",
        },
        {
            "Metric": "Usable citation rate",
            "Measurement": "% of /ask and /today replies with >=1 valid, clickable source link",
            "Gate for v1.0": "High source verifiability with non-supergroup link gaps resolved",
        },
        {
            "Metric": "Reminder action rate",
            "Measurement": "% of extracted candidate deadlines confirmed and acted on",
            "Gate for v1.0": "Confirms F03 prevents missed deadlines without alert fatigue",
        },
        {
            "Metric": "Weekly return usage",
            "Measurement": "Active unique askers and queries/group across Weeks 1–4",
            "Gate for v1.0": "Proves sustained student trust beyond Week 1 novelty",
        },
        {
            "Metric": "AI cost per active group",
            "Measurement": "Logged Rayu prompt + completion tokens x model price per group/month",
            "Gate for v1.0": "Validates sustainable faculty or institutional pricing",
        },
    ]

    return {
        "features": features,
        "bugs_and_debt": bugs_and_debt,
        "roadmap_releases": roadmap_releases,
        "pilot_kpis": pilot_kpis,
    }
