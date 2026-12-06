#!/bin/bash
#
# Render deploy/jumnuybot.launchd.plist into a per-user LaunchAgent.
#
# Usage: scripts/install_launchd.sh [--python PATH] [--dry-run] [--force]
#
#   --python PATH  Interpreter that runs `python -m src.main_bot`
#                  (default: the checkout's own .venv/bin/python).
#   --dry-run      Validate the inputs and print the rendered plist to stdout.
#                  Nothing is created or written.
#   --force        Replace an existing ~/Library/LaunchAgents/jumnuybot.plist.
#
# This script never calls launchctl: loading the job is a separate,
# operator-approved step that the closing message tells you how to run.
#
# Written for the bash 3.2 that ships with macOS (no associative arrays,
# no ${var^^}, no mapfile).

set -euo pipefail

LABEL="com.jumnuybot.bot"
# Default interpreter is the checkout's own virtualenv. The framework Python
# that lives beside this script has no APScheduler, and a missing APScheduler
# is not fatal at import time: the bot polls and answers normally while
# /health/ready stays degraded and no reminder, follow-up, automation or
# retention job ever runs. Better to fail loudly on a missing interpreter.
DEFAULT_PYTHON_REL=".venv/bin/python"

die() {
	printf 'error: %s\n' "$*" >&2
	exit 1
}

usage() {
	cat <<'EOF'
Usage: scripts/install_launchd.sh [--python PATH] [--dry-run] [--force]

Renders deploy/jumnuybot.launchd.plist into
~/Library/LaunchAgents/jumnuybot.plist so launchd restarts the bot after a
crash and starts it at login. The script does not load the job.

  --python PATH  Interpreter used to run `python -m src.main_bot`
                 (default: .venv/bin/python inside this checkout)
  --dry-run      Validate inputs and print the rendered plist; write nothing
  --force        Overwrite an existing ~/Library/LaunchAgents/jumnuybot.plist
  -h, --help     Show this message
EOF
}

PYTHON=""
DRY_RUN=0
FORCE=0

while [ "$#" -gt 0 ]; do
	case "$1" in
	--python)
		[ "$#" -ge 2 ] || die "--python needs a path argument"
		[ -n "$2" ] || die "--python needs a non-empty path"
		PYTHON="$2"
		shift 2
		;;
	--python=*)
		PYTHON="${1#--python=}"
		[ -n "$PYTHON" ] || die "--python needs a non-empty path"
		shift
		;;
	--dry-run)
		DRY_RUN=1
		shift
		;;
	--force)
		FORCE=1
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		die "unknown argument: $1 (see --help)"
		;;
	esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
[ -n "$PYTHON" ] || PYTHON="$ROOT/$DEFAULT_PYTHON_REL"
TEMPLATE="$ROOT/deploy/jumnuybot.launchd.plist"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST="$PLIST_DIR/jumnuybot.plist"
LOG_DIR="$HOME/Library/Logs/jumnuybot"
# Probe /health/ready, not /health/live: live answers 200 whenever the process
# serves, including with a dead scheduler or an unreadable database. The port
# comes from .env, since the plist deliberately bakes no HEALTH_PORT in. A
# blank port means the health server never binds (health.py treats it as off),
# so there is no URL to print rather than a URL that cannot resolve.
HEALTH_PORT_FROM_ENV="$(sed -n 's/^HEALTH_PORT=//p' "$ROOT/.env" 2>/dev/null | tail -1 | tr -d '[:space:]')"
if [ -n "$HEALTH_PORT_FROM_ENV" ]; then
	HEALTH_URL="http://127.0.0.1:$HEALTH_PORT_FROM_ENV/health/ready"
else
	HEALTH_URL=""
fi

[ -f "$TEMPLATE" ] || die "template not found: $TEMPLATE"
[ -f "$ROOT/src/main_bot.py" ] || die "entrypoint not found: $ROOT/src/main_bot.py"
[ -x "$PYTHON" ] || die "python interpreter not executable: $PYTHON (pass --python PATH)"

if [ "${JUMNUYBOT_REQUIRE_ENV:-1}" != "0" ] && [ ! -f "$ROOT/.env" ]; then
	die "no .env at $ROOT — the bot reads its secrets from that file (cwd-relative); create it first"
fi

# XML-escape a value for use inside a <string> element.
xml_escape() {
	printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

# Escape a string for the replacement side of a sed s|…|…| expression.
sed_replacement() {
	printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}

PYTHON_XML="$(sed_replacement "$(xml_escape "$PYTHON")")"
ROOT_XML="$(sed_replacement "$(xml_escape "$ROOT")")"
LOG_DIR_XML="$(sed_replacement "$(xml_escape "$LOG_DIR")")"

RENDERED="$(sed -e "s|__PYTHON__|$PYTHON_XML|g" -e "s|__REPO_ROOT__|$ROOT_XML|g" -e "s|__LOG_DIR__|$LOG_DIR_XML|g" "$TEMPLATE")"

case "$RENDERED" in
*__PYTHON__* | *__REPO_ROOT__* | *__LOG_DIR__*)
	die "rendered plist still contains a placeholder token; is the template intact?"
	;;
esac

if [ "$DRY_RUN" -eq 1 ]; then
	printf 'dry run: would write %s\n' "$PLIST" >&2
	printf 'dry run: interpreter %s\n' "$PYTHON" >&2
	printf 'dry run: working directory %s\n' "$ROOT" >&2
	printf 'dry run: log directory %s\n' "$LOG_DIR" >&2
	printf 'dry run: nothing was written and the job was not loaded\n' >&2
	printf '%s\n' "$RENDERED"
	exit 0
fi

if [ -e "$PLIST" ] && [ "$FORCE" -ne 1 ]; then
	die "$PLIST already exists; rerun with --force to replace it"
fi

mkdir -p "$PLIST_DIR" "$LOG_DIR"
printf '%s\n' "$RENDERED" >"$PLIST"

printf 'Wrote %s\n' "$PLIST"
printf 'The job has NOT been loaded; the script never runs launchctl.\n'
printf '\nStart it (and re-run it at every login) with:\n'
printf '  launchctl bootstrap gui/$(id -u) %s\n' "$PLIST"
printf '\nRemove it with:\n'
printf '  launchctl bootout gui/$(id -u)/%s\n' "$LABEL"
if [ -n "$HEALTH_URL" ]; then
	printf '\nWait for it to serve, then probe readiness (200 = scheduler and db healthy):\n'
	printf '  curl -s %s\n' "$HEALTH_URL"
	printf '\nA 503 here with "job_queue": false means the interpreter has no\n'
	printf 'APScheduler: reinstall requirements.txt into %s\n' "$(dirname "$(dirname "$PYTHON")")"
else
	printf '\nNo HEALTH_PORT in %s/.env, so this run binds no health server and\n' "$ROOT"
	printf 'there is nothing to probe. Set HEALTH_PORT there (this checkout uses\n'
	printf '18085) before installing if you want /health/ready in a supervised run.\n'
fi
printf '\nLogs (launchd writes stdout/stderr here):\n'
printf '  %s/launchd.err.log\n' "$LOG_DIR"
printf '  %s/launchd.out.log\n' "$LOG_DIR"
