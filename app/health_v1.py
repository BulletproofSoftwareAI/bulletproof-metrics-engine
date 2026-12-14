"""health/v1: the one public health answer every Bulletproof service gives.

Contract: bulletproof-marketplace contracts/health-v1.md. GET /health answers
{contract, name, version, status, checks[{name, status, detail}]} with HTTP 200 while
`status` is ok or degraded and 503 when it is down. A required dependency is ok or down;
an optional one is off (not configured, never lowers the status), ok, or degraded (configured
but failing, never down). `detail` holds counts, versions and error class names only: never a
URL, host, token, path, user name or content. Readers ignore top-level fields they do not
know, so the service's older fields stay beside these.
"""
from __future__ import annotations

from typing import Any, Iterable

CONTRACT = "health/v1"
CHECK_STATUSES = ("ok", "degraded", "down", "off")
_RANK = {"ok": 0, "degraded": 1, "down": 2}


def check(name: str, status: str, detail: str) -> dict[str, str]:
    if status not in CHECK_STATUSES:
        raise ValueError(f"health/v1 check status must be one of {CHECK_STATUSES}, not {status!r}")
    return {"name": name, "status": status, "detail": detail}


def overall(checks: Iterable[dict[str, str]]) -> str:
    """The worst check status; `off` never counts."""
    worst = "ok"
    for c in checks:
        s = c["status"]
        if s != "off" and _RANK[s] > _RANK[worst]:
            worst = s
    return worst


def document(name: str, version: str, checks: list[dict[str, str]],
             extra: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    """(body, HTTP status). `extra` is the service's own older fields, kept for older
    readers; it can never override a health/v1 field."""
    status = overall(checks)
    body: dict[str, Any] = dict(extra or {})
    body.update({"contract": CONTRACT, "name": name, "version": version.lstrip("v"),
                 "status": status, "checks": checks})
    return body, 503 if status == "down" else 200


HEADERS = {"Cache-Control": "no-store"}
