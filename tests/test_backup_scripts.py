"""Tests for the backup and restore scripts (Phase A).

The scripts live outside the ``src`` package because they are operator tools,
not worker code, so they are loaded by path with :mod:`importlib`. Every test
works on ``tmp_path`` databases and never touches the repository's real
``jumnuybot.db``.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import pytest

from src.config import Database

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str) -> ModuleType:
    """Import ``scripts/<name>.py`` as a standalone module."""

    path = _SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


backup_sqlite = _load("backup_sqlite")
restore_check = _load("restore_check")


def _source_database(path: Path) -> int:
    """Create a real schema database at ``path`` and return its table count."""

    database = Database(str(path))
    database.upsert_user(1, username="alice", timezone="UTC")
    database.upsert_group(-1001, title="Study group", authorized=True)
    database.close()
    return backup_sqlite.restore_table_count(path)


def _table_names(path: Path) -> list[str]:
    """Return the user tables of ``path`` sorted by name."""

    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [str(row[0]) for row in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# backup()
# ---------------------------------------------------------------------------


def test_backup_writes_a_valid_copy_with_the_same_tables(tmp_path: Path) -> None:
    """The backup is a readable SQLite file with the source's table set."""

    source = tmp_path / "live.db"
    expected_tables = _source_database(source)

    written = backup_sqlite.backup(source, tmp_path / "backups")

    assert written.is_file()
    assert written.parent == tmp_path / "backups"
    assert written.name.startswith("jumnuybot-")
    assert written.suffix == ".db"
    assert _table_names(written) == _table_names(source)
    assert backup_sqlite.restore_table_count(written) == expected_tables


def test_backup_copies_rows(tmp_path: Path) -> None:
    """Data, not only the schema, survives the copy."""

    source = tmp_path / "live.db"
    _source_database(source)

    written = backup_sqlite.backup(source, tmp_path / "backups")

    conn = sqlite3.connect(str(written))
    try:
        assert conn.execute("SELECT username FROM users").fetchall() == [("alice",)]
        assert conn.execute("SELECT title FROM groups").fetchall() == [("Study group",)]
    finally:
        conn.close()


def test_backup_is_readable_by_restore_check(tmp_path: Path) -> None:
    """The two scripts agree: a fresh backup passes the integrity check."""

    source = tmp_path / "live.db"
    _source_database(source)

    written = backup_sqlite.backup(source, tmp_path / "backups")
    ok, detail, tables = restore_check.check_backup(written)

    assert ok is True, detail
    assert detail.startswith("integrity ok")
    assert tables == _table_names(source)
    assert restore_check.main([str(written)]) == 0


def test_backup_uses_the_given_clock(tmp_path: Path) -> None:
    """``now`` makes the file name and pruning deterministic."""

    source = tmp_path / "live.db"
    _source_database(source)
    moment = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)

    written = backup_sqlite.backup(source, tmp_path / "backups", now=moment)

    assert written.name == "jumnuybot-20260304T050607Z.db"


def test_backup_creates_the_output_directory(tmp_path: Path) -> None:
    """A missing --out directory is created rather than failing."""

    source = tmp_path / "live.db"
    _source_database(source)
    nested = tmp_path / "a" / "b" / "backups"

    written = backup_sqlite.backup(source, nested)

    assert written.parent == nested and written.is_file()


def test_backup_without_encryption_key_keeps_plaintext(tmp_path: Path) -> None:
    """An empty key variable warns and leaves a readable plaintext file."""

    source = tmp_path / "live.db"
    _source_database(source)

    written = backup_sqlite.backup(
        source, tmp_path / "backups", encrypt_key_env="MISSING_KEY", env={}
    )

    assert written.suffix == ".db"
    assert backup_sqlite.restore_table_count(written) > 0


def test_backup_missing_database_raises(tmp_path: Path) -> None:
    """A missing source database is an explicit error, not an empty backup."""

    with pytest.raises(backup_sqlite.BackupError):
        backup_sqlite.backup(tmp_path / "nope.db", tmp_path / "backups")


def test_backup_main_prints_the_path_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI prints the backup path on stdout and returns 0."""

    source = tmp_path / "live.db"
    _source_database(source)

    code = backup_sqlite.main(
        ["--db", str(source), "--out", str(tmp_path / "backups"), "--keep", "7"]
    )

    printed = capsys.readouterr().out.strip().splitlines()
    assert code == 0
    assert Path(printed[0]).is_file()
    assert Path(printed[0]).name.startswith("jumnuybot-")


def test_backup_main_reports_a_missing_db_with_exit_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing database exits 1 with an error on stderr."""

    code = backup_sqlite.main(
        ["--db", str(tmp_path / "nope.db"), "--out", str(tmp_path / "backups")]
    )

    assert code == 1
    assert "database not found" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# prune()
# ---------------------------------------------------------------------------


def _touch_backup(directory: Path, moment: datetime) -> Path:
    """Create an empty file that looks like a backup with ``moment``'s mtime."""

    path = directory / backup_sqlite.default_name(moment)
    path.write_bytes(b"")
    stamp = moment.timestamp()
    os.utime(path, (stamp, stamp))
    return path


def test_prune_removes_only_expired_backups(tmp_path: Path) -> None:
    """Files older than the window go; newer ones and foreign files stay."""

    out = tmp_path / "backups"
    out.mkdir()
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    old = _touch_backup(out, now - timedelta(days=30))
    edge = _touch_backup(out, now - timedelta(days=6))
    fresh = _touch_backup(out, now - timedelta(hours=1))
    foreign = out / "notes.txt"
    foreign.write_text("keep me")

    removed = backup_sqlite.prune(out, keep=7, now=now)

    assert removed == [old]
    assert not old.exists()
    assert edge.exists() and fresh.exists() and foreign.exists()


def test_prune_keep_zero_disables_deletion(tmp_path: Path) -> None:
    """``--keep 0`` is the documented "keep everything" escape hatch."""

    out = tmp_path / "backups"
    out.mkdir()
    old = _touch_backup(out, datetime(2020, 1, 1, tzinfo=timezone.utc))

    assert backup_sqlite.prune(out, keep=0) == []
    assert old.exists()


def test_prune_missing_directory_is_a_noop(tmp_path: Path) -> None:
    """Pruning a directory that does not exist returns an empty list."""

    assert backup_sqlite.prune(tmp_path / "absent", keep=7) == []


def test_backup_prunes_expired_files_from_the_same_run(tmp_path: Path) -> None:
    """backup() prunes using its own ``now`` after writing the new copy."""

    source = tmp_path / "live.db"
    _source_database(source)
    out = tmp_path / "backups"
    out.mkdir()
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    stale = _touch_backup(out, now - timedelta(days=90))

    written = backup_sqlite.backup(source, out, keep=7, now=now)

    assert written.exists()
    assert not stale.exists()


# ---------------------------------------------------------------------------
# restore_check
# ---------------------------------------------------------------------------


def test_restore_check_rejects_a_non_database_file(tmp_path: Path) -> None:
    """A text file is not a valid backup and must exit 1."""

    junk = tmp_path / "junk.db"
    junk.write_text("this is not sqlite")

    ok, detail, tables = restore_check.check_backup(junk)

    assert ok is False
    assert tables == []
    assert "integrity" in detail or "cannot" in detail
    assert restore_check.main([str(junk)]) == 1


def test_restore_check_requires_tables(tmp_path: Path) -> None:
    """A valid but empty SQLite database is reported as unusable."""

    empty = tmp_path / "empty.db"
    sqlite3.connect(str(empty)).close()

    ok, detail, tables = restore_check.check_backup(empty)

    assert ok is False
    assert tables == []
    assert "no tables" in detail


def test_restore_check_missing_file_exits_one(tmp_path: Path) -> None:
    """A missing path is a clear failure."""

    ok, detail, _ = restore_check.check_backup(tmp_path / "absent.db")

    assert ok is False
    assert "not found" in detail
    assert restore_check.main([str(tmp_path / "absent.db")]) == 1


def test_default_name_is_utc_and_sortable() -> None:
    """Names sort chronologically, which keeps `ls` useful for operators."""

    early = backup_sqlite.default_name(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    late = backup_sqlite.default_name(datetime(2026, 1, 2, 3, 4, 6, tzinfo=timezone.utc))
    offset = backup_sqlite.default_name(
        datetime(2026, 1, 2, 10, 4, 5, tzinfo=timezone(timedelta(hours=7)))
    )

    assert early < late
    assert offset == "jumnuybot-20260102T030405Z.db"


def test_modules_are_importable_as_scripts() -> None:
    """Both scripts expose the documented entry points."""

    assert callable(backup_sqlite.main)
    assert callable(backup_sqlite.backup)
    assert callable(restore_check.main)
    assert callable(restore_check.check_backup)


def test_backup_module_has_no_third_party_imports() -> None:
    """The backup tool is pure stdlib unless encryption is requested."""

    source = (_SCRIPTS / "backup_sqlite.py").read_text()
    top_level = [
        line
        for line in source.splitlines()
        if line.startswith(("import ", "from ")) and "cryptography" not in line
    ]
    allowed = {
        "__future__",
        "argparse",
        "collections",
        "datetime",
        "os",
        "pathlib",
        "sqlite3",
        "sys",
        "time",
    }

    for line in top_level:
        module = line.split()[1].split(".")[0]
        assert module in allowed, line
