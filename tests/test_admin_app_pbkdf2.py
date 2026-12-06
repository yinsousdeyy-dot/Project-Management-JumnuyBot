"""Tests for admin console password hashing (``admin_app.pbkdf2``).

Streamlit is not installed in this environment and is not importable here, so
these tests double as proof that the hashing module has no Streamlit
dependency.
"""

from __future__ import annotations

import hashlib
import sys

import pytest

from admin_app import pbkdf2
from admin_app.pbkdf2 import (
    DEFAULT_ITERATIONS,
    FORMAT_NAME,
    hash_password,
    parse_hash,
    verify_password,
)

PASSWORD = "correct horse battery staple"

#: Reduced work factor for the tests that need several hashes. Verification
#: cost is dominated by iterations, and 100k is the module's accepted minimum.
FAST_ITERATIONS = 100_000


def test_module_does_not_import_streamlit() -> None:
    assert not [name for name in sys.modules if name.startswith("streamlit")]


def test_hash_format_has_four_parts() -> None:
    stored = hash_password(PASSWORD, iterations=FAST_ITERATIONS)

    parts = stored.split("$")

    assert len(parts) == 4
    algorithm, iterations, salt_hex, hash_hex = parts
    assert algorithm == FORMAT_NAME == "pbkdf2_sha256"
    assert iterations == str(FAST_ITERATIONS)
    # 16 salt bytes and a 32-byte SHA-256 digest, as lower-case hex.
    assert len(salt_hex) == 32
    assert len(hash_hex) == 64
    assert salt_hex == salt_hex.lower()
    assert hash_hex == hash_hex.lower()
    bytes.fromhex(salt_hex)
    bytes.fromhex(hash_hex)


def test_default_iterations_is_the_documented_work_factor() -> None:
    assert DEFAULT_ITERATIONS == 390_000
    stored = hash_password(PASSWORD)
    assert stored.split("$")[1] == "390000"
    assert verify_password(PASSWORD, stored) is True


def test_correct_password_verifies() -> None:
    stored = hash_password(PASSWORD, iterations=FAST_ITERATIONS)

    assert verify_password(PASSWORD, stored) is True


def test_wrong_password_is_rejected() -> None:
    stored = hash_password(PASSWORD, iterations=FAST_ITERATIONS)

    assert verify_password(PASSWORD + "!", stored) is False
    assert verify_password(PASSWORD.upper(), stored) is False
    assert verify_password("", stored) is False


def test_same_password_hashes_differently_because_of_the_salt() -> None:
    first = hash_password(PASSWORD, iterations=FAST_ITERATIONS)
    second = hash_password(PASSWORD, iterations=FAST_ITERATIONS)

    assert first != second
    assert first.split("$")[2] != second.split("$")[2]
    # Both still verify, so the difference is the salt and not a broken digest.
    assert verify_password(PASSWORD, first) is True
    assert verify_password(PASSWORD, second) is True


def test_hash_matches_a_manual_pbkdf2_derivation() -> None:
    stored = hash_password(PASSWORD, iterations=FAST_ITERATIONS)
    iterations, salt, expected = parse_hash(stored)

    manual = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode("utf-8"), salt, iterations)

    assert manual == expected


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "not-a-hash",
        "pbkdf2_sha256$390000$onlythree",
        "pbkdf2_sha256$390000$00$11$22",
        "pbkdf2_sha1$390000$00$11",
        "pbkdf2_sha256$notanint$00$11",
        "pbkdf2_sha256$1$" + "00" * 16 + "$" + "11" * 32,
        "pbkdf2_sha256$390000$zz$" + "11" * 32,
        "pbkdf2_sha256$390000$" + "00" * 16 + "$tooshort",
        "pbkdf2_sha256$390000$" + "00" * 4 + "$" + "11" * 32,
    ],
)
def test_malformed_hashes_fail_closed(stored: str) -> None:
    assert verify_password(PASSWORD, stored) is False


@pytest.mark.parametrize("password", ["", None, 12346])
def test_invalid_password_never_verifies(password: object) -> None:
    stored = hash_password(PASSWORD, iterations=FAST_ITERATIONS)

    assert verify_password(password, stored) is False  # type: ignore[arg-type]


def test_hash_password_rejects_empty_password() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        hash_password("")


@pytest.mark.parametrize("iterations", [0, -1, 99_999, 2_000_001])
def test_hash_password_rejects_out_of_range_iterations(iterations: int) -> None:
    with pytest.raises(ValueError, match="iterations"):
        hash_password(PASSWORD, iterations=iterations)


def test_unicode_and_long_passwords_round_trip() -> None:
    for password in ("ជំរាបសួរ", "pässwörd with spaces", "x" * 4096):
        stored = hash_password(password, iterations=FAST_ITERATIONS)
        assert verify_password(password, stored) is True


def test_verify_uses_compare_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verification must be constant-time, not ``==`` on the digest."""

    calls: list[tuple[bytes, bytes]] = []
    real = pbkdf2.hmac.compare_digest

    def spy(left: bytes, right: bytes) -> bool:
        calls.append((left, right))
        return real(left, right)

    monkeypatch.setattr(pbkdf2.hmac, "compare_digest", spy)
    stored = hash_password(PASSWORD, iterations=FAST_ITERATIONS)

    assert verify_password(PASSWORD, stored) is True
    assert len(calls) == 1


def test_cli_prints_a_verifiable_hash(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = pbkdf2.main([PASSWORD])

    assert exit_code == 0
    printed = capsys.readouterr().out.strip()
    assert len(printed.split("$")) == 4
    assert verify_password(PASSWORD, printed) is True


def test_cli_reads_from_stdin(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(PASSWORD + "\n"))

    assert pbkdf2.main(["-"]) == 0

    printed = capsys.readouterr().out.strip()
    assert verify_password(PASSWORD, printed) is True


def test_cli_rejects_too_many_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    assert pbkdf2.main([PASSWORD, PASSWORD]) == 2
    assert "usage" in capsys.readouterr().err


def test_cli_rejects_empty_password(capsys: pytest.CaptureFixture[str]) -> None:
    assert pbkdf2.main([""]) == 2
    assert "error" in capsys.readouterr().err
