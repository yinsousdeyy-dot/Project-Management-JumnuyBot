"""PBKDF2-HMAC-SHA256 password hashing for the admin console.

This module is deliberately dependency-free so it can be imported (and unit
tested) without Streamlit installed. It is also a CLI:

    python -m admin_app.pbkdf2 'your-password'

prints a single ``pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>`` string
suitable for the ``ADMIN_PASSWORD_HASH`` environment variable or
``st.secrets``.

Format notes:
    * ``iterations`` is decimal text.
    * ``salt_hex`` and ``hash_hex`` are lower-case hex, no ``0x`` prefix.
    * The hash covers the UTF-8 encoded password and the raw salt bytes.
    * Verification is constant-time via :func:`hmac.compare_digest`.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sys
from typing import Final

__all__ = [
    "DEFAULT_ITERATIONS",
    "FORMAT_NAME",
    "hash_password",
    "main",
    "parse_hash",
    "verify_password",
]

#: Algorithm label stored as the first field of a hash string.
FORMAT_NAME: Final[str] = "pbkdf2_sha256"

#: OWASP-style work factor for PBKDF2-HMAC-SHA256 (as of 2023 guidance).
DEFAULT_ITERATIONS: Final[int] = 390_000

#: Salt length in bytes. 16 bytes gives 32 hex characters.
SALT_BYTES: Final[int] = 16

#: Accepted iteration bounds when parsing a stored hash. The lower bound keeps a
#: tampered hash from silently weakening the work factor; the upper bound keeps
#: a hostile value from stalling the console for minutes.
MIN_ITERATIONS: Final[int] = 100_000
MAX_ITERATIONS: Final[int] = 2_000_000

_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")


def _derive(password: str, salt: bytes, iterations: int) -> bytes:
    """Derive the raw digest for ``password`` and ``salt``."""

    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )


def hash_password(password: str, iterations: int = DEFAULT_ITERATIONS) -> str:
    """Hash ``password`` with a fresh random salt.

    Args:
        password: Plain-text password. Empty strings are rejected so a
            misconfigured deployment cannot accept a blank password.
        iterations: PBKDF2 work factor. Must be within the accepted bounds.

    Returns:
        ``pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>``.

    Raises:
        ValueError: If the password is empty or ``iterations`` is out of range.
    """

    if not isinstance(password, str) or not password:
        raise ValueError("password must be a non-empty string")
    if not isinstance(iterations, int) or not (
        MIN_ITERATIONS <= iterations <= MAX_ITERATIONS
    ):
        raise ValueError(
            f"iterations must be an integer between {MIN_ITERATIONS} "
            f"and {MAX_ITERATIONS}"
        )

    salt = secrets.token_bytes(SALT_BYTES)
    digest = _derive(password, salt, iterations)
    return f"{FORMAT_NAME}${iterations}${salt.hex()}${digest.hex()}"


def parse_hash(stored: str) -> tuple[int, bytes, bytes]:
    """Split and validate a stored hash string.

    Args:
        stored: A ``pbkdf2_sha256$...`` string.

    Returns:
        ``(iterations, salt_bytes, expected_digest_bytes)``.

    Raises:
        ValueError: If the string is not a well-formed, supported hash.
    """

    if not isinstance(stored, str):
        raise ValueError("stored hash must be a string")

    parts = stored.split("$")
    if len(parts) != 4:
        raise ValueError("stored hash must have 4 '$'-separated parts")

    algorithm, iterations_text, salt_hex, hash_hex = parts
    if algorithm != FORMAT_NAME:
        raise ValueError(f"unsupported hash algorithm: {algorithm!r}")

    try:
        iterations = int(iterations_text)
    except (TypeError, ValueError) as exc:
        raise ValueError("iterations must be decimal text") from exc
    if not (MIN_ITERATIONS <= iterations <= MAX_ITERATIONS):
        raise ValueError(
            f"iterations must be between {MIN_ITERATIONS} and {MAX_ITERATIONS}"
        )

    if not salt_hex or len(salt_hex) % 2 or not set(salt_hex) <= _HEX_DIGITS:
        raise ValueError("salt must be non-empty, even-length hex")
    if not hash_hex or len(hash_hex) % 2 or not set(hash_hex) <= _HEX_DIGITS:
        raise ValueError("digest must be non-empty, even-length hex")

    salt = bytes.fromhex(salt_hex)
    digest = bytes.fromhex(hash_hex)
    if len(salt) < SALT_BYTES:
        raise ValueError(f"salt must be at least {SALT_BYTES} bytes")
    if len(digest) != hashlib.sha256().digest_size:
        raise ValueError("digest must be a SHA-256 digest")

    return iterations, salt, digest


def verify_password(password: str, stored: str) -> bool:
    """Return whether ``password`` matches a stored hash, in constant time.

    A malformed or empty ``stored`` value returns ``False`` instead of raising,
    so a broken configuration fails closed at the login form.
    """

    if not isinstance(password, str) or not password:
        return False
    try:
        iterations, salt, expected = parse_hash(stored)
    except ValueError:
        return False
    candidate = _derive(password, salt, iterations)
    return hmac.compare_digest(candidate, expected)


def main(argv: list[str] | None = None) -> int:
    """Print a hash for the password argument, or read one line from stdin.

    Usage::

        python -m admin_app.pbkdf2 'your-password'
        python -m admin_app.pbkdf2            # prompts without echo (getpass)
        echo -n 'your-password' | python -m admin_app.pbkdf2 -

    Returns:
        ``0`` on success, ``2`` on a usage error.
    """

    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["-h"], ["--help"]):
        print(__doc__ or "python -m admin_app.pbkdf2 <password>")
        return 0
    if len(args) > 1:
        print("usage: python -m admin_app.pbkdf2 <password> | -", file=sys.stderr)
        return 2

    if not args:
        import getpass

        password = getpass.getpass("Admin password: ")
        if password != getpass.getpass("Repeat password: "):
            print("passwords do not match", file=sys.stderr)
            return 2
    elif args[0] == "-":
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = args[0]

    try:
        print(hash_password(password))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess only
    raise SystemExit(main())
