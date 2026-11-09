"""Shared bearer token for the HTTP API (``METRICS_API_TOKEN``).

Every route needs ``Authorization: Bearer <token>`` except the ones listed in
``is_open_path``. The token is read from the environment on each request and is
never stored or logged. With no token configured the protected routes answer
503: the service fails closed, it never falls back to open access.
Verification compares bytes in constant time and never raises.
"""

from __future__ import annotations

import hmac
import os

TOKEN_ENV = "METRICS_API_TOKEN"
_BEARER_PREFIX = "bearer "

# Open without the token:
#   /health              liveness probe (no metrics data)
#   /                    the dashboard HTML shell (no data; its script sends the token)
#   /static/...          packaged assets
#   /api/backfill/costs  has its own HMAC signature check (app/hmac_auth.py)
_OPEN_PATHS = frozenset({"/health", "/", "/api/backfill/costs"})
_OPEN_PREFIXES = ("/static/",)


def configured_token() -> str:
    """The configured token, or ``""`` when none is set."""
    return os.environ.get(TOKEN_ENV, "")


def is_open_path(path: str) -> bool:
    return path in _OPEN_PATHS or path.startswith(_OPEN_PREFIXES)


def verify_bearer(auth_header: str | None, token: str) -> bool:
    """True only when ``auth_header`` carries exactly ``token``. Never raises."""
    try:
        if not token or not isinstance(auth_header, str):
            return False
        if auth_header[: len(_BEARER_PREFIX)].lower() != _BEARER_PREFIX:
            return False
        given = auth_header[len(_BEARER_PREFIX):].strip()
        if not given:
            return False
        return hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8"))
    except Exception:  # noqa: BLE001 - verification must fail closed, never raise
        return False
