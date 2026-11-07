"""Backfill HMAC signing and verification (see docs/backfill-endpoint.md)."""

from __future__ import annotations

import pytest

from app.hmac_auth import compute_signature, verify_signed_request

# BF-12 shared vector (docs/backfill-endpoint.md). Published test string, never a real key.
VECTOR_SECRET = "obs-test-vector-secret"
VECTOR_TS = "1760000000"
VECTOR_BODY = b'{"events":[]}'
VECTOR_HEX = "b829c3e971973928b56a3c4edcfebaa45c1aa9aeb4cedec5a45facae062838c5"

TEST_KEY = "EXAMPLE-not-a-real-key-for-unit-tests-only"
BODY = b'{"window":{}}'
NOW = 1760000000.0


def _sig(ts: str = VECTOR_TS, body: bytes = BODY, key: str = TEST_KEY) -> str:
    return "sha256=" + compute_signature(key, ts, body)


def test_bf12_shared_vector():
    assert len(VECTOR_BODY) == 13
    assert compute_signature(VECTOR_SECRET, VECTOR_TS, VECTOR_BODY) == VECTOR_HEX
    assert verify_signed_request(
        VECTOR_BODY, VECTOR_TS, "sha256=" + VECTOR_HEX, VECTOR_SECRET, NOW, 300
    ) is True


def test_accepts_prefixed_bare_and_uppercase_hex():
    hexsig = compute_signature(TEST_KEY, VECTOR_TS, BODY)
    for header in ("sha256=" + hexsig, hexsig, "sha256=" + hexsig.upper(), hexsig.upper()):
        assert verify_signed_request(BODY, VECTOR_TS, header, TEST_KEY, NOW, 300) is True


@pytest.mark.parametrize("offset,expected", [(300, True), (-300, True), (301, False), (-301, False)])
def test_skew_edges(offset, expected):
    ts = str(int(NOW) + offset)
    assert verify_signed_request(BODY, ts, _sig(ts), TEST_KEY, NOW, 300) is expected


def test_wrong_key_body_or_ts_rejected():
    assert verify_signed_request(BODY, VECTOR_TS, _sig(key="EXAMPLE-other"), TEST_KEY, NOW, 300) is False
    assert verify_signed_request(BODY + b" ", VECTOR_TS, _sig(), TEST_KEY, NOW, 300) is False
    ts2 = str(int(NOW) + 1)
    assert verify_signed_request(BODY, ts2, _sig(VECTOR_TS), TEST_KEY, NOW, 300) is False


@pytest.mark.parametrize(
    "ts,sig,key",
    [
        (VECTOR_TS, _sig(), ""),  # empty secret
        (None, _sig(), TEST_KEY),  # missing timestamp
        (VECTOR_TS, None, TEST_KEY),  # missing signature
        ("", _sig(), TEST_KEY),
        (VECTOR_TS, "", TEST_KEY),
        (VECTOR_TS, "sha256=", TEST_KEY),
        ("176000000", _sig(), TEST_KEY),  # 9 digits
        ("17600000000", _sig(), TEST_KEY),  # 11 digits
        ("1760000000\n", _sig(), TEST_KEY),  # trailing newline
        (" 1760000000", _sig(), TEST_KEY),
        ("17600000ab", _sig(), TEST_KEY),
        ("١٧٦٠٠٠٠٠٠٠", _sig(), TEST_KEY),  # non-ASCII digits
        ("-176000000", _sig(), TEST_KEY),
        (VECTOR_TS, "sha256=zz" + "0" * 62, TEST_KEY),  # not hex
        (VECTOR_TS, "sha512=" + "0" * 64, TEST_KEY),
    ],
)
def test_malformed_headers_rejected(ts, sig, key):
    assert verify_signed_request(BODY, ts, sig, key, NOW, 300) is False


def test_bf14_non_ascii_signature_returns_false_without_raising():
    for header in ("sha256=é", "é", "sha256=" + "a" * 63 + "é", "sha256=☃"):
        assert verify_signed_request(BODY, VECTOR_TS, header, TEST_KEY, NOW, 300) is False


def test_never_raises_on_unexpected_types():
    assert verify_signed_request(None, VECTOR_TS, _sig(), TEST_KEY, NOW, 300) is False  # type: ignore[arg-type]
    assert verify_signed_request(BODY, 1760000000, _sig(), TEST_KEY, NOW, 300) is False  # type: ignore[arg-type]
    assert verify_signed_request(BODY, VECTOR_TS, b"sha256=00", TEST_KEY, NOW, 300) is False  # type: ignore[arg-type]
