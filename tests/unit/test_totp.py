"""TOTP arithmetic against RFC 6238's own test vectors (SHA-1, truncated to six)."""

from __future__ import annotations

import base64

import pytest

from fastfort.auth import totp

#: Appendix B's key, "12345678901234567890" in ASCII.
SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (59, "287082"),
        (1111111109, "081804"),
        (1111111111, "050471"),
        (1234567890, "005924"),
        (2000000000, "279037"),
    ],
)
def test_the_rfc_vectors(timestamp: int, expected: str) -> None:
    assert totp.code_at(SECRET, timestamp // totp.PERIOD) == expected
    assert totp.verify(SECRET, expected, now=timestamp) == timestamp // totp.PERIOD


def test_one_window_of_drift_either_side() -> None:
    now = 1234567890
    previous = totp.code_at(SECRET, now // 30 - 1)
    following = totp.code_at(SECRET, now // 30 + 1)
    stale = totp.code_at(SECRET, now // 30 - 2)
    assert totp.verify(SECRET, previous, now=now) is not None
    assert totp.verify(SECRET, following, now=now) is not None
    assert totp.verify(SECRET, stale, now=now) is None


@pytest.mark.parametrize("typed", ["005 924", "005-924", " 005924 "])
def test_spaces_and_dashes_are_ignored(typed: str) -> None:
    assert totp.verify(SECRET, typed, now=1234567890) is not None


@pytest.mark.parametrize("typed", ["", "12345", "1234567", "abcdef"])
def test_malformed_codes_never_match(typed: str) -> None:
    assert totp.verify(SECRET, typed, now=1234567890) is None


def test_a_broken_secret_is_a_non_match_not_an_error() -> None:
    assert totp.verify("not base32 at all!", "123456") is None
    assert totp.verify("", "123456") is None


def test_new_secrets_are_long_random_and_readable() -> None:
    first, second = totp.new_secret(), totp.new_secret()
    assert first != second
    assert len(base64.b32decode(first + "=" * (-len(first) % 8))) == 20
    assert totp.code_at(first, 1).isdigit()


def test_a_code_is_good_once() -> None:
    used = totp.UsedCodes()
    assert used.accept("1", 100)
    assert not used.accept("1", 100)
    assert not used.accept("1", 99)
    assert used.accept("1", 101)
    assert used.accept("2", 100)


def test_the_replay_memory_is_bounded() -> None:
    used = totp.UsedCodes(limit=3)
    for account in "abcd":
        used.accept(account, 1)
    assert len(used._last) == 3


def test_the_provisioning_uri_names_issuer_and_account() -> None:
    uri = totp.provisioning_uri("ABCD", account="ada@example.com", issuer="Shop Admin")
    assert uri.startswith("otpauth://totp/Shop%20Admin:ada@example.com?")
    assert "secret=ABCD" in uri
    assert "issuer=Shop%20Admin" in uri


def test_the_qr_code_is_inline_svg() -> None:
    svg = totp.qr_svg("otpauth://totp/x?secret=ABCD")
    assert svg.startswith("<svg")
    assert "<script" not in svg
