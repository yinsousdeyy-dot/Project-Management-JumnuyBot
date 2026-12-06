#!/bin/bash
#
# Render deploy/jumnuybot.launchd.plist into a per-user LaunchAgent.
#
# Usage: scripts/install_launchd.sh [--python PATH] [--dry-run] [--force]
#
#   --python PATH  Interpreter that runs `python -m src.main_bot`
#                  (default: the framework Python 3.14 binary).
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
DEFAULT_PYTHON="/Library/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"
HEALTH_URL="http://127.0.0.1:8080/health/live"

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
  --dry-run      Validate inputs and print the rendered plist; write nothing
  --force        Overwrite an existing ~/Library/LaunchAgents/jumnuybot.plist
  -h, --help     Show this message
EOF
}

PYTHON="$DEFAULT_PYTHON"
DRY_RUN=0
FORCE=0

while [ "$#" -gt 0 ]; do
	case "$1" in
	--python)
		[ "$#" -ge 2 ] || die "--python needs a path argument"
		PYTHON="$2"
		shift 2
		;;
	--python=*)
		PYTHON="${1#--python=}"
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

[ -n "$PYTHON" ] || die "--python needs a non-empty path"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TEMPLATE="$ROOT/deploy/jumnuybot.launchd.plist"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST="$PLIST_DIR/jumnuybot.plist"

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

RENDERED="$(sed -e "s|__PYTHON__|$PYTHON_XML|g" -e "s|__REPO_ROOT__|$ROOT_XML|g" "$TEMPLATE")"

case "$RENDERED" in
*__PYTHON__* | *__REPO_ROOT__*)
	die "rendered plist still contains a placeholder token; is the template intact?"
	;;
esac

if [ "$DRY_RUN" -eq 1 ]; then
	printf 'dry run: would write %s\n' "$PLIST" >&2
	printf 'dry run: interpreter %s\n' "$PYTHON" >&2
	printf 'dry run: working directory %s\n' "$ROOT" >&2
	printf 'dry run: nothing was written and the job was not loaded\n' >&2
	printf '%s\n' "$RENDERED"
	exit 0
fi

if [ -e "$PLIST" ] && [ "$FORCE" -ne 1 ]; then
	die "$PLIST already exists; rerun with --force to replace it"
fi

mkdir -p "$PLIST_DIR"
printf '%s\n' "$RENDERED" >"$PLIST"

printf 'Wrote %s\n' "$PLIST"
printf 'The job has NOT been loaded; the script never runs launchctl.\n'
printf '\nStart it (and re-run it at every login) with:\n'
printf '  launchctl bootstrap gui/$(id -u) %s\n' "$PLIST"
printf '\nRemove it with:\n'
printf '  launchctl bootout gui/$(id -u)/%s\n' "$LABEL"
printf '\nWait for it to serve, then probe health:\n'
printf '  curl -s %s\n' "$HEALTH_URL"
printf '\nLogs (JSON lines on stderr):\n'
printf '  ~/Library/Logs/jumnuybot/launchd.err.log\n'
printf '  ~/Library/Logs/jumnuybot/launchd.out.log\n'
