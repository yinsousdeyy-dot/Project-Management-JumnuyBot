"""Verify that a SQLite backup can be restored (Phase A).

A backup nobody has opened is a guess. This checker runs SQLite's own
``PRAGMA integrity_check`` against the file and counts its tables, so a
scheduled job can prove the nightly copy is readable before anyone needs it.

Usage::

    python scripts/restore_check.py backups/jumnuybot-20261205T031000Z.db

Exit codes: ``0`` the file is a healthy SQLite database, ``1`` it is not.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Iterable
from pathlib import Path

__all__ = ["check_backup", "main"]

_SCHEMA_QUERY = (
    "SELECT name FROM sqlite_master "
    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
)


def check_backup(path: str | Path) -> tuple[bool, str, list[str]]:
    """Open ``path`` read-only and verify its integrity.

    Args:
        path: Candidate backup file.

    Returns:
        ``(ok, detail, tables)``. ``ok`` is true only when the file opens,
        ``PRAGMA integrity_check`` returns ``ok`` and at least one table exists.
        ``detail`` is a short human-readable explanation.
    """

    candidate = Path(path)
    if not candidate.is_file():
        return False, f"file not found: {candidate}", []
    try:
        conn = sqlite3.connect(f"file:{candidate}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return False, f"cannot open {candidate}: {exc}", []
    try:
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.DatabaseError as exc:
            return False, f"integrity check failed: {exc}", []
        verdict = str(row[0]) if row else ""
        if verdict != "ok":
            return False, f"integrity_check reported: {verdict}", []
        try:
            tables = [str(entry[0]) for entry in conn.execute(_SCHEMA_QUERY).fetchall()]
        except sqlite3.DatabaseError as exc:
            return False, f"cannot list tables: {exc}", []
        if not tables:
            return False, "integrity ok but the database has no tables", []
        return True, f"integrity ok, {len(tables)} tables", tables
    finally:
        conn.close()


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""

    parser = argparse.ArgumentParser(
        description="Verify a SQLite backup with PRAGMA integrity_check."
    )
    parser.add_argument("path", help="Backup file to verify")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    """Run the restore check and return the process exit code."""

    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    ok, detail, tables = check_backup(args.path)
    if ok:
        print(f"ok: {args.path} ({detail})")
        for table in tables:
            print(f"  {table}")
        return 0
    print(f"error: {args.path}: {detail}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
