# JumnuyBot

JumnuyBot is a Telegram student assistant. It connects to course groups (with
explicit admin consent), ingests messages, makes announcements searchable,
summarizes them with the Rayu AI gateway, digests a whole conversation over a
period, and keeps track of assignment deadlines and reminders.

Sprint 3 (SCRUM-31--38) delivers the shared foundation and the feature modules
around it:

| Area | Purpose |
| --- | --- |
| Foundation (SCRUM-38) | `Settings`, five-table SQLite storage, shared models, offline wiring |
| Group connection | Bot-added consent flow and admin-only authorization |
| Message ingestion | Duplicate-safe message capture, including photos and documents |
| Search | Keyword search with a TTL cache |
| Summary | Announcement summaries with cited sources and AI fallback |
| Conversation digest | Deterministic per-period digests with stats, speakers, topics and sources |
| Access control | Admin and authorized-group checks |
| Source references | Telegram message links and citation rendering |
| Personal assistant | Reply keyboard, urgency triage, call escalation, recap and reminders |
| Follow-up memory | "Remind me to reply to …" cards with nudges and explicit acknowledgement |
| Phone calls | Per-user verified numbers, a monthly call budget and the legacy fallback |
| Automations | One-sentence rules: recurring reminders and group event alerts |
| Billing | Free / Pro Student / Group Plus / University, quoted in USD and KHR |
| Operations | Health endpoint, JSON logs, hot backups and the retention policy |
| Reliability | Consistent behavior across the modules above |

## Architecture

```text
Telegram  ->  bot modules  ->  SQLite store + TTL cache  ->  Rayu AI gateway
```

The storage layer is plain `sqlite3` from the standard library. Five foundation tables —
users, groups, messages, assignments and reminders — plus the phone tables `user_phones`
and `call_log` are created by `Database.initialize()`. Module-owned tables
(`study_documents`, `message_edits`, `follow_ups`, `contacts`, `automations`, the billing
tables and others) are created by each module on construction, so an existing database
gains them without a migration step. No external database is required.

Search ranks with a bilingual tokenizer: Khmer, which is written without word spaces, is
split into syllable-ish chunks plus overlapping two-chunk shingles so a long run never
becomes one unusable token. `MessageSearch.enable_fts` may add an FTS5 table as a candidate
accelerator; a SQLite build without FTS5 silently keeps the Python scorer.

The AI path is lock-free. A blocking gateway call runs in a worker thread without holding
the shared database lock, is bounded by `AI_TIMEOUT_SECONDS`, and returns `None` on timeout
so the caller degrades to its offline path instead of stalling other chats.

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
the SQLite tables and makes no Telegram or AI calls.

### Commands

| Command | Purpose |
| --- | --- |
| `/start` | Greet the chat, show the assistant keyboard in private chats |
| `/menu` | Re-show the assistant keyboard and its usage hint |
| `/help` | Print the command reference |
| `/ask <question>` | Search ingested messages and reply with cited sources |
| `/today [period]` | Digest the conversation for today (or another period) with cited sources |
| `/week [period]` | Digest the conversation for the last 7 days |
| `/month [period]` | Digest the conversation for the last 30 days |
| `/urgent <task>` | Store a task, triage its urgency, escalate critical ones by phone |
| `/important <task>` | Store a task that matters without raising an alert |
| `/search <query>` | Find stored messages, photos and files with links |
| `/recap` | Summarize the recent window plus open tasks and deadlines |
| `/schedule <task with deadline>` | Create a task and its reminders |
| `/tasks` | List open tasks ordered by urgency then deadline |
| `/assignments [status]` (`/deadlines`) | List tracked deadlines, filtered by `candidate`, `confirmed`, `done`, `dismissed` or `all` |
| `/confirm <id>` | Confirm a detected deadline and schedule its reminder |
| `/done <id>` | Mark one of your tasks as done |
| `/remind <id> [minutes]` | Schedule a reminder; `/remind lead <minutes>` sets your default lead time |
| `/explain <topic>` | Explain a concept from uploaded study notes and stored messages |
| `/quiz [topic]` | Generate practice questions from the same material |
| `/flashcards [topic]` | Create revision flashcards from the same material |
| `/decisions` | Summarize team decisions and action items from the chat |
| `/assign <id> [user_id]` | Assign a deadline to a team member |
| `/mytasks` | List the tasks assigned to you |
| `/callme <phone>` | Add a number (E.164) and receive a six-digit code |
| `/verify <code>` | Confirm the code; only verified numbers are dialled |
| `/stopcalls` | Delete your number and its consent |
| `/automation <rule>` | Create one automation from a sentence |
| `/automations` | List your rules with Pause/Resume and Delete buttons |
| `/pricing` | Show the plans in USD and KHR |
| `/subscribe <plan>` | Create an ABA PayWay / KHQR checkout link for a plan |
| `/authorize` | Admin-only: approve the group so the bot may read it |
| `/revoke` | Admin-only: revoke the group's authorization |
| `/purge` | Delete stored content: a group admin purges group history, a private user their own archive after a confirmation tap |

Most replies carry inline buttons rather than a second command. A detected deadline
prompt has `✅ Confirm`, `✏️ Edit` and `❌ Dismiss`: Confirm sets the owner and schedules a
reminder, Dismiss closes the candidate, and Edit only explains how to set a new date — it
opens no editor. A follow-up card has `🔗 Open chat`, `✅ Replied` and `⏰ Snooze 1d`. An
`/automations` row has `Pause`/`Resume` and `Delete`, and a private `/purge` asks
`Delete everything` / `Cancel`. `/automation`, `/automations`, `/pricing`, `/subscribe` and
`/deadlines` are registered handlers but are deliberately absent from Telegram's native
command menu.

The bot must be added to a group and approved by a group admin before it
reads or answers anything. In groups, plain questions are only answered when
the bot is `@mention`ed or addressed with `/ask`.

An addressed group question is answered by the AI from that authorized group's
stored messages only — never another group's history and never anyone's private
archive or tasks — with up to three `t.me` source links listed beneath the
answer. Without an AI key the group gets the deterministic keyword hits from
that same group, links included. The number of archived messages in the context
is the shared `CHAT_CONTEXT_MESSAGES` setting; nothing extra to configure.

Typing `@jumnuybot` in a group shows a shortcut menu (Search, Ask, Today, Deadlines,
Summary); keep typing after the mention for a live search preview. A typed
`@jumnuybot ask <question>` (or `search`, `today`, `deadlines`, `summary`, `mytasks`)
runs that command instead of a plain search, in English or Khmer. The picker only
quotes chats you can read, and it can be disabled with `INLINE_SHORTCUTS=0`.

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
| `📋 My Tasks` | Lists the tasks assigned to you (`/mytasks`) |

A button press either acts immediately (`⚡ Urgent submit report tomorrow 5pm`)
or asks for the details first. Plain private text is also routed: a question is
searched, text containing a date is scheduled, and anything else returns a
short hint. Your own private messages, photos and documents are stored in your
archive so search and recap can use them; that archive is scoped to your chat
id and never merged into a group.

Slow AI answers show a `⏳ Thinking…` placeholder that is edited in place once
the answer is ready, so the reader sees one message rather than a deleted and
re-sent one. If Telegram rejects that edit, the answer is sent as a new message
and the placeholder is removed. Answers that finish in under 400 ms skip the
placeholder entirely. Set `THINKING_INDICATOR=0` to turn the placeholder off;
group ingestion never triggers it.

### Urgent messages to another person

`/urgent @sassdah the server is down` replies with that person's availability
and three buttons: `📞 Call now`, `⏰ Schedule`, `✉️ Send as message`. Calls only
dial a number the recipient verified through `/callme` and `/verify`, and never
a number typed by the sender; an unverified recipient gets the call refusal and
the message instead. Senders are limited to three urgent messages an hour, each
call still counts against `CALL_BUDGET_MONTHLY`, and `/urgent off|on|status`
lets the recipient mute calls while scheduled texts keep arriving. The keyboard
exists only in the bot's private chat: Telegram does not let a bot add buttons to
another user's chat. Set `REPLY_KEYBOARD=0` to omit it, and
`URGENT_REQUIRE_VERIFIED=0` to hide the call button for unverified recipients
(the call is still refused).

### Urgency and phone escalation

The urgency analyzer combines a deterministic heuristic (deadline proximity,
urgency and importance keywords) with the Rayu model when `RAYU_API_KEY` is set.
The model may escalate a verdict but can never talk one down below an explicit
urgent flag. A call is only placed when the verdict is `critical`,
`CALL_ESCALATION_ENABLED` is true, and every Twilio value is present. Calls are
rate limited by `CALL_RATE_LIMIT_PER_HOUR` and are recorded once per task so a
repeating reminder never calls twice. Without credentials the assistant reports
a dry run and makes no network request at all.

Reminder delivery needs `python-telegram-bot[job-queue]`. Without it the reminder
and retention schedulers each log one notice at startup and the rest of the
assistant keeps working.

### Deadlines

The deadline parser accepts shapes such as `2026-12-04`, `2026-12-04 17:00`,
`04/12/2026`, `4 Dec 2026`, `4 December`, `tomorrow`, `tonight`, `in 3 hours` and
`Friday 5pm`. A date without a time means 23:59 in `DEFAULT_TIMEZONE`; `tonight`
means 20:00. Slash dates are read day-first (`04/12/2026` is 4 December), matching
local convention; there is no month-first fallback, so `12/25/2026` is not a date.

Detection is live in groups. A freshly stored message in an authorized group is scanned and
any candidate deadline is posted with `✅ Confirm`, `✏️ Edit` and `❌ Dismiss`. Prompts are
limited to messages Telegram delivered in the last 10 minutes, so a backfill is recorded
silently instead of flooding the group.

### Secretary mode

One private sentence is routed deterministically (`src/secretary.py`): `meeting with Dara
tomorrow 3pm` and `remind me to call Sok friday` create a candidate task card, `remind me to
reply to @dara about the lab report by friday` creates a follow-up, `every monday 8am send me
this week's deadlines` creates an automation, and `what's on this week` lists your tasks. Bare
`reply`, `done`, `dismiss` and `snooze 2h` act on the newest open item; anything else still
reaches the assistant unchanged. A capture is never confirmed for you: it stores a
`candidate` and waits for the `✅ Confirm` button.

`/sec on|off|status` (alias `/secretary`) toggles the router per user, and `/sec en|km|auto`
sets the reply language. `SECRETARY_MODE=0` turns the router off deployment-wide and
`SECRETARY_LANGUAGE` (`auto`, `en` or `km`) picks the default when a user has no preference.

### Free-form chat

Text that is not a button, a question or a dated task is still answered: the bot
replies from your own private archive (the last `CHAT_CONTEXT_MESSAGES` messages
from 30 days), your top search hits and your open tasks, with due dates in your
timezone. A document is downloaded and its text added as context; photos are
refused in words because vision is not implemented (`CHAT_VISION` is reserved).
Set `CHAT_FREE_TEXT=0` to restore the old button hint, and `CHAT_DOC_TEXT_LIMIT`
to cap document text (default 6000 characters). Answers still respect
`AI_DAILY_QUOTA_PER_USER`; without a `RAYU_API_KEY` the bot quotes your search
hits instead.

A private message with no open thread opens one, so threads carry ids like `Task1`
and every reply inside a thread is prefixed `[TaskN] `. Follow-ups route by
replying to one of the bot's messages or by sharing a word with the topic; an
ambiguous match asks back with buttons (`✚ New task` plus one per thread) instead
of guessing. `tasks` lists open threads, `done TaskN` closes one, and five stay open.

## Conversation digests

`/today`, `/week` and `/month` (and natural requests such as
`conversation of today` or `summary for this week`) build a conversation digest
from the messages stored for the chat. The engine in `src/conversation_digest.py`
is deterministic and fully offline: counts, per-day activity, top speakers and
topics are computed from the stored messages alone. When `RAYU_API_KEY` is set
the configured summarizer may replace the summary text, but the numbers never
depend on it, and a summarizer failure silently falls back to the deterministic
summary.

Windows are calendar based in `DEFAULT_TIMEZONE`. `today` and `yesterday` cover
one local day, `week` the last 7 days and `month` the last 30 days (both
including today), and `all` covers every stored message. Free text such as
`3 days` or `2 weeks` produces a custom window. A command argument overrides the
command's own period only when it names one, so `/week 2 weeks` widens the window
to 14 days while `/week` alone stays on the last 7 days. A bare `day` is
deliberately not a period, and unparseable or missing period text defaults to
today.

A digest reply reports the message, participant, file, photo, media and link
counts, the busiest day, up to eight top topics, up to five top speakers, recent
messages and cited sources. When the window mentions conflicting dates the reply
ends with the shared uncertainty note. The whole reply is capped below Telegram's
4096-character limit, dropping recent-message lines first. Digests read only
messages the bot may see: groups must be authorized, and a private chat digests
only that user's own archive. In a group, a natural digest request must be
addressed to the bot (`@mention` or a reply) just like any other question.

The digest describes what a chat talked about over a period; the `📝 Summary`
button (`/recap`) stays the personal recap of recent activity plus your own open
tasks and deadlines.

## Follow-up memory (private chat)

Private sentences such as `remind me to reply to @dara about the lab report by Friday`,
`get back to …`, `follow up with …`, `reply to this later` and `I owe … an answer` — or a
forwarded message — create a follow-up card.

Two module-owned tables, `follow_ups` and `contacts`, store the contact, the subject, the
due date and the source chat and message id; the Telegram link is recomputed from those ids
on every render because a saved `t.me` link rots when a message is deleted. Each card has
`🔗 Open chat`, `✅ Replied` and `⏰ Snooze 1d`; nudges land 24 hours and 2 hours before the
deadline and at the deadline, never between 21:00 and 09:00 local, and the follow-up expires
7 days after its deadline.

Telegram exposes no read receipts, so "seen" is not observable and is never used as evidence.
Acknowledgement is explicit: only `✅ Replied`, a post by you in the source chat after the
stored message (where the bot is a member), or a caller of the manager closes a follow-up.

## Phone calls

`/callme +85512345678` normalises the number, stores it **unverified** and replies with a
six-digit code valid for 10 minutes; `/verify <code>` marks it verified. Only verified
numbers are ever dialled, the number is one row per user, and `/stopcalls` deletes the row
together with its consent. Accepted prefixes are `+855` and `+1`; anything else is rejected
rather than dialled blind.

Calls are per user and metered per calendar month by `CALL_BUDGET_MONTHLY` (default `2`;
`0` disables calls). The hourly limiter still applies, and a task is called at most once
however often its reminder repeats.

`OWNER_PHONE_NUMBER` is a **legacy fallback only**: it is used when the user has stored no
number at all, and the reply labels it as legacy and points at `/callme`. An unverified
number never yields a destination. No SMS provider is wired yet, so the one-time code is
returned to the caller and logged masked — the flow is opt-in bookkeeping, not proof that
the number is reachable.

## Automations

One sentence creates a rule; `/automations` lists your rules with `Pause`/`Resume` and
`Delete` buttons, at most 20 per owner.

```text
/automation every monday 8am send me this week's deadlines
/automation when a lecturer posts a PDF in this group tell me
```

Recognised schedules are `every <weekday> [at <time>]`, `every day [at <time>]`,
`every <N> <hours|days>`, `in <N> <hours|days>` and `when <keyword|pdf|document>
[in <group>]`. A five-minute tick delivers due rules, event rules read group traffic before
the normal handlers, and a rule can never create another rule.

## Billing

Plans are seeded per database and quoted in both currencies students actually use — US
dollars for ABA transfers, riel for cash and KHQR. Riel prices include VAT.

| Plan | Price |
| --- | --- |
| Free | Free forever |
| Pro Student | $1.99/mo · 8,000៛/mo, or $14.99/semester · 60,000៛/semester |
| Group Plus | $4.99/mo · 20,000៛/mo, or $15.00/semester |
| University | from $250.00/year, custom quote, invoiced |

`/pricing` renders that list; `/subscribe <plan>` (for example `/subscribe PRO_STUDENT`)
returns a deterministic ABA PayWay / KHQR checkout URL and makes no network call. A group
admin's subscription bills the group, everyone else's bills the person.

The provider webhook is framework-agnostic and needs the **raw request body** plus the
`X-Payway-Signature` header: the body is hashed with HMAC-SHA256 under
`PAYMENT_WEBHOOK_SECRET` and compared with `hmac.compare_digest`. A decoded object is
answered `400 raw_body_required`, a wrong signature `401 invalid_signature`, and a
correctly signed event is applied at most once because `provider_events` is unique on
`(provider, event_id)`. A blank secret rejects every event, so no webhook can
activate a plan; trials are granted by calling `start_trial` directly.

## Admin console

A separate, read-only Streamlit app over the live SQLite file — not the public demo portal:

```bash
JUMNUY_ADMIN_ENABLED=1 \
ADMIN_USERNAME=admin \
ADMIN_PASSWORD_HASH="$(python -m admin_app.pbkdf2 'your-password')" \
streamlit run admin_app/main.py
```

It needs **Python 3.11 or 3.12** (Streamlit ships no wheel for 3.14) and renders "Admin
console disabled" unless `JUMNUY_ADMIN_ENABLED` is exactly `1`. It opens the database with
`mode=ro`, fails closed when `ADMIN_PASSWORD_HASH` is missing, and expires the session after
15 idle minutes. Details: `admin_app/README.md`.

## Website

`site/` is a static marketing site and scripted demo: plain HTML, one stylesheet, no build
step, no CDN and no third-party runtime requests. Open it directly (`open site/index.html`) or
serve it (`cd site && python3 -m http.server 8000`).

Set `window.JUMNUY_BOT_USERNAME` in `site/config.js` (no `@`, no URL) before launch; every
Telegram link's target is built from it at load time. The visible `@jumnuybot` copy is separate
— button labels, footers, `site/i18n/en.json`, `site/i18n/km.json` and the `FALLBACK` object in
`site/site.js` all spell the handle out and must be updated too. Deploy by
pointing **GitHub Pages** at branch `main`, folder `/site`, or by publishing `site/` on
**Netlify** with no build command. All links are relative, so no base URL is needed.

`site/README.md` has the site's own pre-launch checklist.

## Operations

| Concern | How |
| --- | --- |
| Health | `HEALTH_PORT` (unset or `0` disables the server) serves `GET /health/live` — 200 while the process serves — and `GET /health/ready`, which answers 503 while the database or scheduler is unhealthy |
| Logs | `JSON_LOGS=1` emits one JSON object per line with keys `ts`, `level`, `name` and `message`; Telegram tokens and `rayu_sk_…` keys are redacted to `***` in both JSON and plain text, including tracebacks of logged exceptions. A fatal uncaught exception at startup bypasses the formatter and prints a raw traceback to stderr |
| Backups | `python scripts/backup_sqlite.py --db jumnuybot.db --out backups` takes a consistent `VACUUM INTO` copy while the bot keeps running; `--keep 14` prunes older files |
| Restore check | `python scripts/restore_check.py backups/jumnuybot-<stamp>.db` runs `PRAGMA integrity_check` and exits non-zero when the file is not a healthy database |
| Container | `docker compose up -d bot` builds on `python:3.12-slim`, runs as uid 10001, keeps the database in `./data` and health-checks `/health/live` |
| Supervisor (macOS) | `scripts/install_launchd.sh` renders `deploy/jumnuybot.launchd.plist` into `~/Library/LaunchAgents/` so launchd restarts the bot after a crash and at login; the script does not load the job itself — `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/jumnuybot.plist` does. It defaults to `.venv/bin/python`, because the framework Python beside the checkout has no APScheduler: the bot would still poll and answer while every reminder, follow-up, automation and retention job silently never ran. `--python PATH` overrides it |
| Process control | With a supervisor in charge, never use a pidfile: launchd owns the process, so identify it with `launchctl print gui/$(id -u)/com.jumnuybot.bot` or `pgrep -f src.main_bot` and stop it with `launchctl bootout gui/$(id -u)/com.jumnuybot.bot`. Probe `/health/ready`, not `/health/live`: live is 200 whenever the process serves, while ready is 503 when the scheduler or database is unhealthy |

Retention is an explicit policy. A daily job deletes messages older than `RETENTION_DAYS`
(180 by default); `/purge` deletes on demand (a group admin for the group, a private user
for their own archive after a confirmation tap); and `/revoke` keeps stored rows but records
a purge horizon, so consent withdrawal deletes them **30 days** later.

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
| `CALL_BUDGET_MONTHLY` | `2` | Per-user cap on escalation calls per calendar month; `0` disables calls |
| `AI_TIMEOUT_SECONDS` | `45` | Timeout for one Rayu gateway request; on expiry the caller uses its offline path |
| `AI_DAILY_QUOTA_PER_USER` | `60` | Per-user daily cap on hosted-model calls; `0` disables the cap |
| `RETENTION_DAYS` | `180` | Days of stored messages kept before the daily purge |
| `PAYMENT_WEBHOOK_SECRET` | empty | HMAC secret checked against `X-Payway-Signature`; blank rejects every webhook event (secret) |
| `HEALTH_PORT` | unset | Port for `/health/live` and `/health/ready`; unset or `0` disables the server |
| `JSON_LOGS` | unset | `1` emits one JSON object per log line, otherwise plain text |
| `JUMNUY_ADMIN_ENABLED` | unset | `1` allows the separate admin console to start |
| `CHAT_FREE_TEXT` | `true` | Answer unrecognised private text from your own archive and tasks |
| `CHAT_CONTEXT_MESSAGES` | `12` | Archived messages included in the free-form chat context |
| `CHAT_DOC_TEXT_LIMIT` | `6000` | Character cap on document text sent to the free-form chat |
| `CHAT_VISION` | unset | Reserved; vision in free-form chat is not implemented yet |
| `TASK_MAX_OPEN` | `5` | Open multi-task threads allowed per user in private chat |
| `TASK_MANAGER_ENABLED` | `true` | Route private free-form text to numbered tasks like `Task1` |

`.env.example` lists `HEALTH_PORT=8080` and `JSON_LOGS=1` as example values; the code defaults above are what apply when they are unset.

Digest windows themselves take no extra variables; `DEFAULT_TIMEZONE` decides
where each local day starts.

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

Tests are offline and use in-memory or temporary-file SQLite databases.

```bash
python -m pytest -q
```

The suite collects 1023 tests. CI runs the same command on Python 3.11 and 3.12 behind
three gates: `python -m ruff check src tests main.py`,
`python -m mypy src --ignore-missing-imports --no-strict-optional`, and
`python -m pytest -q --cov=src --cov-report=term-missing --cov-fail-under=80`.

`tests/test_conversation_digest.py` covers the digest engine (period parsing,
window boundaries, stats, rendering and the uncertainty note), and
`tests/test_digest_handlers.py` covers the handler wiring: the three commands,
the optional period argument, the authorization gate, the uncertainty note and
natural-language digest phrases in groups and private chats.

## Notes

- `.env` and the `docx/` directory are private and must never be committed;
  both are covered by `.gitignore`.
- All timestamps are timezone-aware ISO-8601 strings.
