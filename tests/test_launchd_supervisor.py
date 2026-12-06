"""Tests for the macOS launchd supervisor artifacts (TD-05).

Everything here is offline and local: the template is parsed with
:mod:`plistlib` and the installer is run with ``--dry-run`` inside
``tmp_path``. No test calls ``launchctl``, touches the network or writes to
``~/Library/LaunchAgents``.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TEMPLATE = _REPO_ROOT / "deploy" / "jumnuybot.launchd.plist"
_SCRIPT = _REPO_ROOT / "scripts" / "install_launchd.sh"
_DEFAULT_PYTHON_REL = ".venv/bin/python"
_FRAMEWORK_PYTHON = (
    "/Library/Frameworks/Python.framework/Versions/3.14/"
    "Resources/Python.app/Contents/MacOS/Python"
)
_LABEL = "com.jumnuybot.bot"

#: Environment keys that must never appear in a repo-tracked plist.
_SECRET_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "RAYU_API_KEY",
    "PAYMENT_WEBHOOK_SECRET",
    "TWILIO_AUTH_TOKEN",
)

#: ``scheme:`` followed by at least 20 word characters looks like a credential.
_SECRET_SHAPE = re.compile(r":[A-Za-z0-9_\-]{20,}")


def _load_template() -> dict[str, object]:
    with _TEMPLATE.open("rb") as handle:
        return plistlib.load(handle)


def _script_env(tmp_path: Path) -> dict[str, str]:
    """Return an environment whose HOME points into ``tmp_path``.

    ``JUMNUYBOT_REQUIRE_ENV=0`` skips the ``.env`` presence check so the test
    stays independent of the developer's real (and secret-bearing) checkout.
    """

    return {
        **os.environ,
        "HOME": str(tmp_path),
        "JUMNUYBOT_REQUIRE_ENV": "0",
    }


# ---------------------------------------------------------------------------
# The LaunchAgent template
# ---------------------------------------------------------------------------


def test_template_labels_and_schedule() -> None:
    """The plist names the job and restarts it only after a failure."""

    plist = _load_template()
    assert plist["Label"] == _LABEL
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert "Crashed" not in plist["KeepAlive"]
    assert plist["ThrottleInterval"] == 10


def test_template_program_arguments_and_working_directory() -> None:
    """The job runs ``python -m src.main_bot`` from the checkout root."""

    plist = _load_template()
    arguments = plist["ProgramArguments"]
    assert isinstance(arguments, list)
    assert arguments[-2:] == ["-m", "src.main_bot"]
    assert arguments[0] == "__PYTHON__"

    raw = _TEMPLATE.read_text(encoding="utf-8")
    assert "__REPO_ROOT__" in raw
    assert plist["WorkingDirectory"] == "__REPO_ROOT__"

    lint = subprocess.run(
        ["plutil", "-lint", str(_TEMPLATE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert lint.returncode == 0, lint.stderr
    assert "OK" in lint.stdout


def test_template_environment_carries_no_secrets() -> None:
    """Only a PATH is baked in, so no launchd value can shadow .env."""

    plist = _load_template()
    env = plist["EnvironmentVariables"]
    assert set(env) == {"PATH"}

    for key in _SECRET_KEYS:
        assert key not in env
    for value in env.values():
        assert not _SECRET_SHAPE.search(value), f"credential-shaped value: {value!r}"


def test_template_does_not_shadow_env_settings() -> None:
    """Operational knobs stay in .env; a baked HEALTH_PORT would win over it.

    launchd's EnvironmentVariables are in ``os.environ`` before
    ``load_dotenv()`` runs, and ``python-dotenv`` never overrides an existing
    key. ``src.health.start_health_server`` reads ``os.environ`` directly, so a
    hardcoded port here would silently move the endpoint the rest of the repo
    documents.
    """

    env = _load_template()["EnvironmentVariables"]
    for key in ("HEALTH_PORT", "JSON_LOGS", "DATABASE_PATH", "DEFAULT_TIMEZONE"):
        assert key not in env, f"{key} belongs in .env, not the plist"


def test_repo_env_uses_a_non_default_health_port() -> None:
    """The checkout's .env port must not be one the plist silently replaces."""

    env_file = _REPO_ROOT / ".env"
    if not env_file.exists():  # pragma: no cover - developer checkouts only
        pytest.skip("no .env in this checkout")
    env = _load_template()["EnvironmentVariables"]
    port = re.search(r"^HEALTH_PORT=(\d+)$", env_file.read_text(), re.MULTILINE)
    if port is None:  # pragma: no cover - .env without an explicit port
        pytest.skip("no HEALTH_PORT in .env")
    assert "HEALTH_PORT" not in env
    assert port.group(1) != "8080", "the plist used to hardcode 8080 and shadow this"


def test_template_log_paths() -> None:
    """launchd writes the bot's JSON stderr under the rendered log directory."""

    plist = _load_template()
    assert plist["StandardOutPath"] == "__LOG_DIR__/launchd.out.log"
    assert plist["StandardErrorPath"] == "__LOG_DIR__/launchd.err.log"
    assert plist["StandardErrorPath"].endswith("launchd.err.log")
    assert plist["StandardOutPath"].endswith("launchd.out.log")

    rendered = subprocess.run(
        ["bash", str(_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env=_script_env(Path("/tmp")),
        check=False,
    ).stdout
    assert "__LOG_DIR__" not in rendered
    assert "/tmp/Library/Logs/jumnuybot/launchd.err.log" in rendered


# ---------------------------------------------------------------------------
# The install script
# ---------------------------------------------------------------------------


def test_install_script_dry_run_prints_plist_and_writes_nothing(tmp_path: Path) -> None:
    """``--dry-run`` renders to stdout and leaves ``LaunchAgents`` untouched."""

    result = subprocess.run(
        ["bash", str(_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env=_script_env(tmp_path),
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _LABEL in result.stdout
    assert str(_REPO_ROOT) in result.stdout
    assert str(_REPO_ROOT / _DEFAULT_PYTHON_REL) in result.stdout
    assert "__PYTHON__" not in result.stdout
    assert "__REPO_ROOT__" not in result.stdout
    assert not (tmp_path / "Library" / "LaunchAgents").exists()


def test_closing_message_points_at_readiness_not_liveness(tmp_path: Path) -> None:
    """A real (sandboxed) install prints a readiness URL, never ``/health/live``.

    ``/health/live`` answers 200 whenever the process serves, including with a
    dead scheduler, so the closing instructions must point at ``/health/ready``.
    """

    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        ["bash", str(_SCRIPT)],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env={**_script_env(home), "JUMNUYBOT_REQUIRE_ENV": "0"},
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (home / "Library" / "LaunchAgents" / "jumnuybot.plist").exists()
    assert (home / "Library" / "Logs" / "jumnuybot").is_dir()
    assert "/health/ready" in result.stdout
    assert "/health/live" not in result.stdout
    assert "127.0.0.1:/health" not in result.stdout


def test_install_script_omits_the_probe_when_health_is_disabled() -> None:
    """Without HEALTH_PORT the health server never binds, so print no URL.

    ``start_health_server`` returns ``None`` for a blank port, and a derived
    URL of ``http://127.0.0.1:/health/ready`` would surface as a confusing curl
    error instead of saying the endpoint is switched off.
    """

    source = _SCRIPT.read_text(encoding="utf-8")
    assert 'if [ -n "$HEALTH_PORT_FROM_ENV" ]' in source
    assert 'if [ -n "$HEALTH_URL" ]' in source
    assert "so this run binds no health server" in source


def test_install_script_defaults_to_the_venv_interpreter(tmp_path: Path) -> None:
    """The default interpreter must be the one that has APScheduler.

    A bot started with an interpreter that lacks APScheduler still imports,
    polls and answers, but ``/health/ready`` reports ``job_queue: false`` and no
    reminder, follow-up, automation or retention job ever runs.
    """

    venv_python = _REPO_ROOT / _DEFAULT_PYTHON_REL
    if not venv_python.exists():  # pragma: no cover - fresh clone without a venv
        pytest.skip("no .venv in this checkout")

    probe = subprocess.run(
        [str(venv_python), "-c", "import apscheduler"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, "the venv the script defaults to lacks apscheduler"

    result = subprocess.run(
        ["bash", str(_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env=_script_env(tmp_path),
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"<string>{venv_python}</string>" in result.stdout
    assert _FRAMEWORK_PYTHON not in result.stdout


def test_install_script_accepts_its_installed_interpreter(tmp_path: Path) -> None:
    """``--python`` overrides the interpreter recorded in the plist."""

    venv_python = _REPO_ROOT / ".venv" / "bin" / "python"
    result = subprocess.run(
        ["bash", str(_SCRIPT), "--dry-run", "--python", str(venv_python)],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env=_script_env(tmp_path),
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert str(venv_python) in result.stdout
    assert not (tmp_path / "Library" / "LaunchAgents").exists()


def test_install_script_rejects_a_missing_interpreter(tmp_path: Path) -> None:
    """A bad ``--python`` fails before anything is rendered or written."""

    result = subprocess.run(
        [
            "bash",
            str(_SCRIPT),
            "--dry-run",
            "--python",
            str(tmp_path / "no-such-dir" / "python"),
        ],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env=_script_env(tmp_path),
        check=False,
    )
    assert result.returncode != 0
    assert "interpreter" in result.stderr.lower()
    assert str(tmp_path / "no-such-dir" / "python") in result.stderr
    assert not (tmp_path / "Library" / "LaunchAgents").exists()
