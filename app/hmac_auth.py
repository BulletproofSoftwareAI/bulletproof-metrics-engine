"""HMAC-SHA256 request signing for the backfill endpoint (see docs/backfill-endpoint.md).

Canonical message: ``ts_ascii + b"." + raw_body``; key ``secret.encode("utf-8")``;
lowercase hex digest; header ``sha256=<hex>`` (bare hex accepted). Verification
compares ASCII bytes and never raises.
"""

from __future__ import annotations

import hashlib
import hmac
import re

_TS_RE = re.compile(r"\d{10}", re.ASCII)
_SIG_PREFIX = "sha256="


def compute_signature(secret: str, ts: str, body: bytes) -> str:
    """Return the lowercase hex HMAC-SHA256 of ``ts + "." + body``."""
    return hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_signed_request(
    body: bytes,
    ts_header: str | None,
    sig_header: str | None,
    secret: str,
    now: float,
    max_skew_sec: int,
) -> bool:
    """True only for a fresh, correctly signed request. Never raises."""
    try:
        if not secret or not ts_header or not sig_header:
            return False
        if not isinstance(ts_header, str) or not isinstance(sig_header, str):
            return False
        if not isinstance(body, (bytes, bytearray)):
            return False
        if _TS_RE.fullmatch(ts_header) is None:
            return False
        if abs(now - int(ts_header)) > max_skew_sec:
            return False
        given = sig_header.removeprefix(_SIG_PREFIX)
        if not given or not given.isascii():
            return False
        given = given.lower()
        expected = compute_signature(secret, ts_header, bytes(body))
        return hmac.compare_digest(expected.encode("ascii"), given.encode("ascii"))
    except Exception:  # noqa: BLE001 - verification must fail closed, never raise
        return False
