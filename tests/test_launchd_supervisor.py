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

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TEMPLATE = _REPO_ROOT / "deploy" / "jumnuybot.launchd.plist"
_SCRIPT = _REPO_ROOT / "scripts" / "install_launchd.sh"
_DEFAULT_PYTHON = (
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
    """Only logging and health knobs are baked into the plist."""

    plist = _load_template()
    env = plist["EnvironmentVariables"]
    assert env == {"JSON_LOGS": "1", "PYTHONUNBUFFERED": "1", "HEALTH_PORT": "8080"}

    for key in _SECRET_KEYS:
        assert key not in env
    for value in env.values():
        assert not _SECRET_SHAPE.search(value), f"credential-shaped value: {value!r}"


def test_template_log_paths() -> None:
    """launchd writes the bot's JSON stderr to the usual log directory."""

    plist = _load_template()
    log_dir = "/Users/mac/Library/Logs/jumnuybot"
    assert plist["StandardOutPath"] == f"{log_dir}/launchd.out.log"
    assert plist["StandardErrorPath"] == f"{log_dir}/launchd.err.log"
    assert plist["StandardErrorPath"].endswith("launchd.err.log")
    assert plist["StandardOutPath"].endswith("launchd.out.log")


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
    assert _DEFAULT_PYTHON in result.stdout
    assert "__PYTHON__" not in result.stdout
    assert "__REPO_ROOT__" not in result.stdout
    assert not (tmp_path / "Library" / "LaunchAgents").exists()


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
