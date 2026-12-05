# JumnuyBot

JumnuyBot is a Telegram student assistant. It connects to course groups (with
explicit admin consent), ingests messages, makes announcements searchable,
summarizes them with the Rayu AI gateway, and keeps track of assignment
deadlines and reminders.

Sprint 3 (SCRUM-31--38) delivers the shared foundation and the feature modules
around it:

| Area | Purpose |
| --- | --- |
| Foundation (SCRUM-38) | `Settings`, five-table SQLite storage, shared models, offline wiring |
| Group connection | Bot-added consent flow and admin-only authorization |
| Message ingestion | Duplicate-safe message capture, including photos and documents |
| Search | Keyword search with a TTL cache |
| Summary | Announcement summaries with cited sources and AI fallback |
| Access control | Admin and authorized-group checks |
| Source references | Telegram message links and citation rendering |
| Personal assistant | Reply keyboard, urgency triage, call escalation, recap and reminders |
| Reliability | Consistent behavior across the modules above |

## Architecture

```text
Telegram  ->  server (bot modules)  ->  SQLite five-table store + TTL cache  ->  Rayu AI gateway
```

The storage layer is plain `sqlite3` from the standard library: users, groups,
messages, assignments and reminders. No external database is required.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then fill in real values locally
```

`main.py` is offline-safe: it initializes the database and prints a status
report without contacting Telegram or Rayu.

```bash
python main.py
```

## Running the bot

The bot uses long polling, so no webhook or public URL is required.

Install the pinned dependencies, then start the bot with long polling:

```bash
pip install -r requirements.txt
python -m src.main_bot
```

`python -m src.main_bot` requires the `TELEGRAM_BOT_TOKEN` environment
variable. Provide it by exporting it in your shell or by placing it in `.env`
(see `.env.example` for the full list of variables):

```bash
export TELEGRAM_BOT_TOKEN=...   # or set it in .env
```

The token is only needed at run time. Importing the modules and running the
tests needs no token, and `python main.py` remains an offline demo: it creates
the five SQLite tables and makes no Telegram or AI calls.

### Commands

| Command | Purpose |
| --- | --- |
| `/start` | Greet the chat, show the assistant keyboard in private chats |
| `/menu` | Re-show the assistant keyboard and its usage hint |
| `/ask <question>` | Search ingested messages and reply with cited sources |
| `/today` | Summarize today's announcements with cited sources |
| `/urgent <task>` | Store a task, triage its urgency, escalate critical ones by phone |
| `/important <task>` | Store a task that matters without raising an alert |
| `/search <query>` | Find stored messages, photos and files with links |
| `/recap` | Summarize the recent window plus open tasks and deadlines |
| `/schedule <task with deadline>` | Create a task and its reminders |
| `/tasks` | List open tasks ordered by urgency then deadline |
| `/done <id>` | Mark one of your tasks as done |
| `/authorize` | Admin-only: approve the group so the bot may read it |
| `/revoke` | Admin-only: revoke the group's authorization |

The bot must be added to a group and approved by a group admin before it
reads or answers anything. In groups, plain questions are only answered when
the bot is `@mention`ed or addressed with `/ask`.

## Personal assistant (private chat)

In a private chat the bot shows a persistent reply keyboard above the input
field. Each button sends its label as a normal message, and the bot routes it:

| Button | What happens |
| --- | --- |
| `⚡ Urgent` | Parses a deadline, scores urgency, stores the task, schedules reminders, and places a phone call when the verdict is `critical` |
| `⭐ Important` | Same pipeline at a lower tier, never escalates to a call |
| `🔎 Search` | Searches stored text, captions, documents and photos, with `t.me` links |
| `📝 Summary` | One-tap recap of the last `RECAP_HOURS` plus open tasks and what is due soon |
| `📅 Schedule` | Requires a deadline in the text, stores the task and its reminders |

A button press either acts immediately (`⚡ Urgent submit report tomorrow 5pm`)
or asks for the details first. Plain private text is also routed: a question is
searched, text containing a date is scheduled, and anything else returns a
short hint. Your own private messages, photos and documents are stored in your
archive so search and recap can use them; that archive is scoped to your chat
id and never merged into a group.

### Urgency and phone escalation

The urgency analyzer combines a deterministic heuristic (deadline proximity,
urgency and importance keywords) with the Rayu model when `RAYU_API_KEY` is set.
The model may escalate a verdict but can never talk one down below an explicit
urgent flag. A call is only placed when the verdict is `critical`,
`CALL_ESCALATION_ENABLED` is true, and every Twilio value is present. Calls are
rate limited by `CALL_RATE_LIMIT_PER_HOUR` and are recorded once per task so a
repeating reminder never calls twice. Without credentials the assistant reports
a dry run and makes no network request at all.

Reminder delivery needs `python-telegram-bot[job-queue]`. Without it the bot
logs a single notice at startup and the rest of the assistant keeps working.

### Deadlines

The deadline parser accepts shapes such as `2026-12-04`, `2026-12-04 17:00`,
`04/12/2026`, `4 Dec 2026`, `4 December`, `tomorrow`, `tonight`, `in 3 hours` and
`Friday 5pm`. A date without a time means 23:59 in `DEFAULT_TIMEZONE`; `tonight`
means 20:00. Two-digit dates are read as day/month for unambiguous days and
month/day when the first number can only be a month.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | empty | Telegram bot token (secret) |
| `RAYU_API_KEY` | empty | Rayu gateway API key, issued at <https://rayucode.com/dashboard/api-keys> (secret) |
| `RAYU_BASE_URL` | `https://gateway.rayucode.com/v1` | Rayu API endpoint |
| `RAYU_MODEL` | `deepseek-v4.1-flash-1017-cloud` | Rayu model name |
| `DATABASE_PATH` | `jumnuybot.db` | SQLite file path (`:memory:` allowed) |
| `CACHE_TTL_SECONDS` | `300` | Search cache lifetime in seconds |
| `DEFAULT_TIMEZONE` | `UTC` | Timezone used to resolve deadline wall-clock times |
| `REMINDER_LEAD_MINUTES` | `60` | Default reminder lead time |
| `ADMIN_USER_IDS` | empty | Comma-separated Telegram ids allowed to authorize groups |
| `BOT_USERNAME` | `jumnuybot` | Bot username used in message links |
| `TWILIO_ACCOUNT_SID` | empty | Twilio account SID for call escalation (secret) |
| `TWILIO_AUTH_TOKEN` | empty | Twilio auth token (secret) |
| `TWILIO_FROM_NUMBER` | empty | Twilio caller id in E.164 form |
| `OWNER_PHONE_NUMBER` | empty | Destination number for escalation calls |
| `CALL_ESCALATION_ENABLED` | `true` | Master switch for placing calls |
| `CALL_RATE_LIMIT_PER_HOUR` | `3` | Maximum escalation calls per hour |
| `CRITICAL_CALL_WINDOW_HOURS` | `24` | Window inside which a task counts as critical |
| `RECAP_HOURS` | `24` | Default recap window for `📝 Summary` |

## Web portal & Streamlit Community Cloud

JumnuyBot also includes a clean multi-page Streamlit web portal (`streamlit_app.py`)
wired directly to the `src/` modules for live interactive demos, student deadline
productivity (F03), and the engineering roadmap.

Run locally:

```bash
streamlit run streamlit_app.py
```

Deploy on [Streamlit Community Cloud](https://share.streamlit.io/):

1. Connect this GitHub repository and select branch `main`.
2. Set **Main file path** to `streamlit_app.py`.
3. Select **Python 3.11** or **3.12** under Advanced settings.
4. *(Optional)* Add `RAYU_API_KEY` in **App settings → Secrets** to enable live Rayu AI summarization (without secrets, the app runs cleanly using deterministic extractive fallback).

## Tests

Tests are offline and use in-memory SQLite databases only.

```bash
python -m pytest -q
```

## Notes

- `.env` and the `docx/` directory are private and must never be committed;
  both are covered by `.gitignore`.
- All timestamps are timezone-aware ISO-8601 strings.
