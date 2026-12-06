# JumnuyBot Admin Console (v0)

Internal operations console for the live JumnuyBot SQLite database. It is a
**separate Streamlit app** from the public demo portal (`streamlit_app.py`), so
the demo and its `app_core/` + `app_pages/` modules are untouched.

What it shows, all read straight from the live database:

| Page | Contents |
| --- | --- |
| Overview | users, groups, messages, tasks by status, reminders, AI usage today, calls this month, plus DB/scheduler health |
| Groups & consent | every chat with its consent flag, message count, and the consent ledger |
| Tasks & reminders | assignments with status/chat filters and the unsent reminder queue |
| Usage & calls | metered AI events per UTC day and call activity recorded on tasks |
| Audit log | an honest placeholder: **`audit_log` arrives in Phase B** |

## Safety design

- **Disabled by default.** `JUMNUY_ADMIN_ENABLED` must be exactly `1`, otherwise
  the app renders "Admin console disabled" and stops.
- **Password-gated.** Credentials come from the environment, then `st.secrets`.
  A missing `ADMIN_PASSWORD_HASH` fails closed: no password can log in.
- **Idle timeout.** The session expires after 15 minutes of inactivity.
- **Read-only database.** The console opens SQLite with `mode=ro` and exposes
  no write method, so a bug cannot mutate live data. A missing database file is
  reported, never created.
- **No invented data.** Counters for tables that do not exist yet read `0`, and
  the scheduler last-tick time is reported as `unknown` until a `job_state`
  heartbeat table exists.

## Generate a password hash

```bash
python -m admin_app.pbkdf2 'your-password'   # prints pbkdf2_sha256$...
```

The format is `pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>`
(PBKDF2-HMAC-SHA256, 390,000 iterations, 16-byte random salt).

**Never commit the hash.** Keep it in your shell environment, a local `.env`
that is already gitignored, or `st.secrets`. Rotate it like any other credential.

## Run the console

From the repository root:

```bash
JUMNUY_ADMIN_ENABLED=1 \
ADMIN_USERNAME=admin \
ADMIN_PASSWORD_HASH="$(python -m admin_app.pbkdf2 'your-password')" \
streamlit run admin_app/main.py
```

Optional environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `JUMNUY_ADMIN_ENABLED` | unset (disabled) | must be `1` to serve the console |
| `ADMIN_USERNAME` | `admin` | login name |
| `ADMIN_PASSWORD_HASH` | unset (fail closed) | `pbkdf2_sha256$...` string |
| `JUMNUY_ENV` | `local` | environment label shown in the sidebar |
| `DATABASE_PATH` | `jumnuybot.db` | the live SQLite file to read |

The red banner at the top always shows the absolute path of the database the
console is actually reading.

Prefer not to put the hash in your shell history:

```bash
read -rs ADMIN_PASSWORD_HASH < <(python -m admin_app.pbkdf2 "$(python -c 'import getpass;print(getpass.getpass())')")
export ADMIN_PASSWORD_HASH
```

## Python version

Streamlit has no wheel for Python 3.14, so run the console under **Python 3.11 or
3.12** — the same versions the CI matrix uses:

```bash
python3.12 -m venv .venv-admin
.venv-admin/bin/pip install -r requirements.txt
JUMNUY_ADMIN_ENABLED=1 ADMIN_USERNAME=admin \
ADMIN_PASSWORD_HASH="$(.venv-admin/bin/python -m admin_app.pbkdf2 'your-password')" \
.venv-admin/bin/streamlit run admin_app/main.py
```

The hashing helper and the read-only query layer have no Streamlit dependency,
so they can always be used and tested from the project's Python 3.14 venv.

## Tests

```bash
python -m pytest -q tests/test_admin_app_store.py tests/test_admin_app_pbkdf2.py
```

Both suites import no Streamlit and assert that explicitly, so they run in the
normal (Streamlit-free) pytest suite.

## Local secrets

If you prefer Streamlit secrets over environment variables, create
`.streamlit/secrets.toml` (already gitignored) with:

```toml
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD_HASH = "pbkdf2_sha256$390000$..."
```

Environment variables take precedence over secrets.