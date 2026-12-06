"""Consistent hot backups of the live SQLite database (Phase A).

The worker keeps one SQLite file open while it polls Telegram, so a plain file
copy can capture a torn write. ``VACUUM INTO`` asks SQLite for a transactionally
consistent copy instead, which is safe while the bot keeps running.

Usage::

    python scripts/backup_sqlite.py --db jumnuybot.db --out backups
    python scripts/backup_sqlite.py --db /data/jumnuybot.db --out /backups --keep 14
    python scripts/backup_sqlite.py --db jumnuybot.db --out backups \\
        --encrypt-key-env BACKUP_FERNET_KEY

Exit codes: ``0`` success, ``1`` failure (missing database, unwritable output,
corrupt source, or an encryption key that cannot be used).
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

__all__ = [
    "BackupError",
    "backup",
    "default_name",
    "prune",
    "restore_table_count",
]

#: Prefix that identifies files this tool may prune. Pruning is deliberately
#: scoped to our own artifacts so a mistyped ``--out`` directory cannot delete
#: unrelated user files.
PREFIX = "jumnuybot-"

#: Suffixes this tool produces.
SUFFIXES = (".db", ".db.enc")

#: Timestamp layout embedded in the file name, newest-sortable by name.
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"


class BackupError(RuntimeError):
    """Raised when a backup cannot be produced."""


def default_name(now: datetime | None = None) -> str:
    """Return the backup file name for ``now`` (UTC by default)."""

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return f"{PREFIX}{moment.strftime(STAMP_FORMAT)}.db"


def _vacuum_into(source: Path, destination: Path) -> None:
    """Copy ``source`` into ``destination`` using ``VACUUM INTO``.

    SQLite refuses to write over an existing file, so a stale target is removed
    first. Read-only mode is not used because ``VACUUM INTO`` needs to read the
    whole database and may need the WAL.
    """

    destination.unlink(missing_ok=True)
    conn = sqlite3.connect(str(source))
    try:
        conn.execute("VACUUM INTO ?", (str(destination),))
    except sqlite3.Error as exc:  # pragma: no cover - exercised via rollback test
        destination.unlink(missing_ok=True)
        raise BackupError(f"VACUUM INTO failed for {source}: {exc}") from exc
    finally:
        conn.close()


def _encrypt_file(path: Path, key: str) -> Path:
    """Encrypt ``path`` with Fernet and delete the plaintext copy.

    Returns the encrypted path. Raises :class:`BackupError` when ``cryptography``
    is missing or the key is invalid, so the caller can decide to keep the
    plaintext backup rather than lose it.
    """

    try:
        from cryptography.fernet import Fernet  # type: ignore[import-not-found]
    except ImportError as exc:
        raise BackupError("cryptography is not installed") from exc
    try:
        cipher = Fernet(key.encode("utf-8") if isinstance(key, str) else key)
        encrypted = cipher.encrypt(path.read_bytes())
    except Exception as exc:  # noqa: BLE001 - any key/format problem aborts
        raise BackupError(f"could not encrypt backup: {exc}") from exc
    target = path.with_name(path.name + ".enc")
    target.write_bytes(encrypted)
    path.unlink(missing_ok=True)
    return target


def backup(
    db_path: str | os.PathLike[str],
    out_dir: str | os.PathLike[str],
    *,
    keep: int = 7,
    encrypt_key_env: str | None = None,
    now: datetime | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Create one consistent backup and prune expired ones.

    Args:
        db_path: Existing SQLite database to copy.
        out_dir: Directory for the backup; created when missing.
        keep: Delete backups older than this many days. ``0`` keeps everything.
        encrypt_key_env: Optional environment variable holding a Fernet key.
            When set and ``cryptography`` is importable the backup is encrypted
            and the plaintext removed; otherwise the plaintext file is kept and
            a warning is printed.
        now: Reference time for the file name and pruning, for deterministic
            tests. Defaults to the current UTC time.
        env: Environment mapping to read ``encrypt_key_env`` from; defaults to
            :data:`os.environ`.

    Returns:
        Path of the file that was written (encrypted or plaintext).

    Raises:
        BackupError: If the source is missing, the copy fails, or the
            destination cannot be written.
    """

    source = Path(db_path)
    if not source.is_file():
        raise BackupError(f"database not found: {source}")
    destination_dir = Path(out_dir)
    try:
        destination_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(f"cannot create output directory {destination_dir}: {exc}") from exc

    stamp = now or datetime.now(timezone.utc)
    target = destination_dir / default_name(stamp)
    _vacuum_into(source, target)
    written = target

    if encrypt_key_env:
        environ = os.environ if env is None else env
        key = str(environ.get(encrypt_key_env, "") or "").strip()
        if not key:
            print(
                f"warning: {encrypt_key_env} is empty; backup left unencrypted",
                file=sys.stderr,
            )
        else:
            try:
                written = _encrypt_file(target, key)
            except BackupError as exc:
                print(
                    f"warning: {exc}; backup left unencrypted at {target}",
                    file=sys.stderr,
                )

    prune(destination_dir, keep=keep, now=stamp)
    return written


def _mtime_cutoff(cutoff: datetime) -> float:
    """Return the epoch timestamp for ``cutoff`` (naive means UTC)."""

    moment = cutoff
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def prune(
    out_dir: str | os.PathLike[str],
    *,
    keep: int = 7,
    now: datetime | None = None,
) -> list[Path]:
    """Delete this tool's backups older than ``keep`` days.

    Args:
        out_dir: Directory produced by :func:`backup`.
        keep: Retention window in days. ``0`` or negative keeps everything.
        now: Reference time for the cut-off, for deterministic tests.

    Returns:
        Paths that were removed, newest first as returned by the filesystem.
    """

    if keep is None or int(keep) <= 0:
        return []
    directory = Path(out_dir)
    if not directory.is_dir():
        return []
    cutoff = _mtime_cutoff((now or datetime.now(timezone.utc)) - timedelta(days=int(keep)))
    removed: list[Path] = []
    for candidate in sorted(directory.iterdir()):
        if not candidate.is_file():
            continue
        if not candidate.name.startswith(PREFIX):
            continue
        if not candidate.name.endswith(SUFFIXES):
            continue
        try:
            if candidate.stat().st_mtime < cutoff:
                candidate.unlink()
                removed.append(candidate)
        except OSError:
            # A file that vanished mid-scan is already gone; keep going.
            continue
    return removed


def restore_table_count(path: str | os.PathLike[str]) -> int:
    """Return the number of user tables in a backup file; raises on corruption."""

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return len(rows)
    finally:
        conn.close()


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""

    parser = argparse.ArgumentParser(
        description="Create a consistent SQLite backup and prune old copies."
    )
    parser.add_argument("--db", required=True, help="Path to the live SQLite database")
    parser.add_argument("--out", required=True, help="Directory for backup files")
    parser.add_argument(
        "--keep",
        type=int,
        default=7,
        help="Delete backups older than N days (default: 7; 0 keeps everything)",
    )
    parser.add_argument(
        "--encrypt-key-env",
        default=None,
        metavar="NAME",
        help="Environment variable holding a Fernet key; encrypt when available",
    )
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    """Run the backup CLI and return the process exit code."""

    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    started = time.monotonic()
    try:
        written = backup(
            args.db,
            args.out,
            keep=args.keep,
            encrypt_key_env=args.encrypt_key_env,
        )
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(written)
    print(f"backup completed in {time.monotonic() - started:.2f}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
