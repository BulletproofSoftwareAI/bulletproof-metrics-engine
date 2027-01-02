"""Event ingestion — pull from event-router's routing log over its HTTP API.

event-router 1.1.0+ is the only process that opens its SQLite database; every
other service reads through its authenticated API. This module never opens the
router's database file. Each sync calls

    GET {EVENT_ROUTER_URL}/events?after_id=<cursor>&limit=<page size>
    Authorization: Bearer <token>

which answers ``{"events": [<routing_log row>, ...], "count": <n>}`` holding the
rows whose ``id`` is greater than ``after_id``, oldest first. Each row is
classified into the task lifecycle taxonomy and stored with INSERT OR IGNORE, so
a replayed row is never counted twice.

The cursor is the routing-log ``id`` of the last row examined, mapped or not,
kept in ``sync_state`` and written in the same transaction as that page's rows.
When the router is unreachable, times out or refuses the token, the sync raises
``RouterUnavailable`` with the cursor where the last complete page left it; the
background loop in ``app.main`` logs it and backs off (``next_sync_delay``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .config import Config
from .db import ROW_ERRORS, connect as our_connect, transaction


# Map event-router category.type → metrics-engine task event_type
EVENT_TYPE_MAP = {
    "agent.dispatch": "task.dispatch",
    "agent.complete": "task.complete",
    "agent.fail": "task.fail",
    "agent.retry": "task.retry",
    "agent.escalate": "task.escalate",
    "agent.validate": "task.validate",
    "governance.gate_pass": "gate.pass",
    "governance.gate_fail": "gate.fail",
    "recovery.recovery_attempt": "recovery.attempt",
    "recovery.recovery_outcome": "recovery.outcome",
    "cost.recorded": "cost.recorded",
}

# sync_state keys. CURSOR_KEY holds the routing-log id; LAST_EVENT_KEY holds the
# event_id of the same row. Releases before 1.2.0 kept only LAST_EVENT_KEY (they
# read the database directly and resumed by timestamp); a cursor in that form is
# translated once through GET /events/{event_id}.
CURSOR_KEY = "last_router_id"
LAST_EVENT_KEY = "last_event_id"

# The router rejects limit > 1000 with 422.
_ROUTER_MAX_LIMIT = 1000

# Bounds shared with the push model (app/main.py) and backfill (app/backfill.py):
# counts fit in int32, so SUMs over them cannot overflow SQLite's int64.
MAX_COUNT = 2147483647
MAX_COST_CENTS = 1e9

# Router rows are not validated upstream (event-router accepts any JSON payload).
# Text fields are bound only as strings of at most MAX_TEXT_LEN characters
# (MAX_TIMESTAMP_LEN for the timestamp), so one malformed row cannot raise at bind
# time and roll back its whole page. Every router row that is not stored for being
# malformed (no usable id, an unusable event_id or timestamp, or a per-row insert
# error) is logged and counted under SKIPPED_KEY in sync_state.
MAX_TEXT_LEN = 256
MAX_TIMESTAMP_LEN = 64
SKIPPED_KEY = "skipped_rows"

# Routing-log ids are the router's SQLite INTEGER PRIMARY KEY (1..int64 max). An
# entry without such an id is logged and counted but cannot move the cursor.
MAX_ROUTER_ID = 2**63 - 1


def _bounded(value: Any, upper: float) -> int | float | None:
    """``value`` if it is a finite number in ``[0, upper]``, else None (stored as NULL)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # NaN and +/-inf fail the range test, so non-finite values are refused too.
    return value if 0 <= value <= upper else None


def _utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate, e.g. JSON "\ud800"
        return False
    return True


def _text(value: Any, max_len: int = MAX_TEXT_LEN) -> str | None:
    """``value`` as bindable text: a string of at most ``max_len`` characters, or an
    integer as its decimal text; None (stored as NULL) for anything else."""
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            value = str(value)
        except ValueError:  # beyond Python's int-to-str digit limit
            return None
    if not isinstance(value, str) or len(value) > max_len or not _utf8(value):
        return None
    return value


def _strict_text(value: Any, max_len: int) -> str | None:
    """Like ``_text`` but for required fields: a non-empty string only."""
    if not isinstance(value, str) or not value or len(value) > max_len or not _utf8(value):
        return None
    return value


def parse_timestamp(value: Any) -> datetime | None:
    """``value`` as an aware UTC datetime, or None when it is not ISO-8601.

    A stored timestamp that is not a date breaks every time-bucketed query
    (strftime() yields NULL) and is never purged (it sorts after any cutoff),
    so both ingest paths refuse it. A value without an offset is taken as UTC.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_TIMESTAMP_LEN:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


class RouterUnavailable(RuntimeError):
    """event-router could not be read. ``ingested`` counts rows stored before the failure."""

    def __init__(self, message: str, ingested: int = 0) -> None:
        super().__init__(message)
        self.ingested = ingested


class RouterAuthError(RouterUnavailable):
    """No token is configured, or the router refused the one presented (401/403)."""


def _parse_payload(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if not payload:
        return {}
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(value: Any) -> list[Any]:
    """The router stores list columns as JSON text; accept text or an already-decoded list."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


# --- sync_state cursor ---

def _get_state(key: str) -> str | None:
    with closing(our_connect()) as conn:
        row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def get_last_seen_event_id() -> str | None:
    """event_id of the last routing-log row examined (informational)."""
    return _get_state(LAST_EVENT_KEY)


def get_router_cursor() -> int | None:
    """Routing-log id of the last row examined, or None before the first HTTP sync."""
    value = _get_state(CURSOR_KEY)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _write_cursor(conn, router_id: int, event_id: str | None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO sync_state (key, value) VALUES (?, ?)",
        (CURSOR_KEY, str(router_id)),
    )
    if event_id:
        conn.execute(
            "INSERT OR REPLACE INTO sync_state (key, value) VALUES (?, ?)",
            (LAST_EVENT_KEY, event_id),
        )


# --- router client ---

def router_token() -> str:
    """EVENT_ROUTER_TOKEN, else the contents of EVENT_ROUTER_TOKEN_FILE, else "".

    Read on every sync, so a rotated token file takes effect without a restart.
    The value is never logged or returned in an API response.
    """
    token = os.environ.get("EVENT_ROUTER_TOKEN", "").strip()
    if token:
        return token
    path = os.environ.get("EVENT_ROUTER_TOKEN_FILE", "").strip()
    if not path:
        return ""
    try:
        return Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RouterAuthError(
            f"cannot read EVENT_ROUTER_TOKEN_FILE ({type(exc).__name__}: {exc.strerror or exc})"
        ) from None


def _router_base_url() -> str:
    return (Config.EVENT_ROUTER_URL or "").strip().rstrip("/")


def _get_json(client: httpx.Client, url: str, params: dict[str, Any] | None = None,
              allow_404: bool = False) -> Any:
    """GET one router resource. Raises RouterUnavailable / RouterAuthError; None on an allowed 404."""
    try:
        resp = client.get(url, params=params)
    except httpx.TimeoutException:
        raise RouterUnavailable(
            f"event-router timed out after {Config.EVENT_ROUTER_TIMEOUT_SEC:g}s ({_router_base_url()})"
        ) from None
    except httpx.HTTPError as exc:
        raise RouterUnavailable(
            f"event-router unreachable at {_router_base_url()} ({type(exc).__name__})"
        ) from None
    if resp.status_code in (401, 403):
        raise RouterAuthError(
            f"event-router refused the token (HTTP {resp.status_code}); "
            "check EVENT_ROUTER_TOKEN / EVENT_ROUTER_TOKEN_FILE"
        )
    if resp.status_code == 404 and allow_404:
        return None
    if resp.status_code != 200:
        raise RouterUnavailable(f"event-router answered HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError:
        raise RouterUnavailable("event-router reply is not JSON") from None


def _router_id(entry: Any) -> int | None:
    """The routing-log ``id`` of one entry of the router's ``events`` list, or None
    when it has no usable one (not an object, or ``id`` is not an int in 1..MAX_ROUTER_ID)."""
    rid = entry.get("id") if isinstance(entry, dict) else None
    if isinstance(rid, bool) or not isinstance(rid, int) or not 0 < rid <= MAX_ROUTER_ID:
        return None
    return rid


def _no_id_reason(entry: Any) -> str:
    if not isinstance(entry, dict):
        return f"entry is not an object (got {type(entry).__name__}); it cannot advance the cursor"
    rid = entry.get("id")
    if isinstance(rid, int) and not isinstance(rid, bool):
        return f"id is outside 1-{MAX_ROUTER_ID}; it cannot advance the cursor"
    return f"id is not an integer (got {type(rid).__name__}); it cannot advance the cursor"


def _fetch_page(client: httpx.Client, base: str, after_id: int,
                limit: int) -> tuple[list[dict[str, Any]], list[tuple[str, str]], int]:
    """One page of the routing log.

    Returns the rows with a usable id above ``after_id``, oldest first; the
    entries dropped for having no usable id, as ``(log label, reason)`` pairs for
    ``_store_page`` to log and count; and the number of entries the router
    returned. A row at or below ``after_id`` was examined on an earlier page (a
    router that ignores ``after_id`` resends it): it is ignored, not counted, and
    never moves the cursor backwards.
    """
    data = _get_json(client, f"{base}/events", params={"after_id": after_id, "limit": limit})
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        raise RouterUnavailable("event-router reply has no 'events' list")
    rows: list[dict[str, Any]] = []
    dropped: list[tuple[str, str]] = []
    for entry in events:
        rid = _router_id(entry)
        if rid is None:
            dropped.append(("?", _no_id_reason(entry)))
        elif rid > after_id:
            rows.append(entry)
    rows.sort(key=lambda ev: ev["id"])
    return rows, dropped, len(events)


def _resolve_cursor(client: httpx.Client, base: str) -> int:
    """Current routing-log cursor, translating a pre-1.2.0 event_id cursor once."""
    cursor = get_router_cursor()
    if cursor is not None:
        return cursor
    legacy = get_last_seen_event_id()
    if not legacy:
        return 0
    row = _get_json(client, f"{base}/events/{quote(legacy, safe='')}", allow_404=True)
    if isinstance(row, dict) and isinstance(row.get("id"), int) and not isinstance(row.get("id"), bool):
        return row["id"]
    # The router has pruned that event. Start from the oldest row it still holds;
    # rows already ingested are skipped by INSERT OR IGNORE on event_id.
    print("[ingest] previous cursor event is no longer in the router log; re-reading from the "
          "oldest row (already-ingested events are skipped)")
    return 0


_INSERT_TASK_EVENT = """
    INSERT OR IGNORE INTO task_events
        (event_id, correlation_id, session_id, agent_id, tier, event_type,
         timestamp, duration_ms, cost_cents, input_tokens, output_tokens,
         rework_count, quality_score, payload_json)
    VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, 0, ?, ?)
"""


def _row_values(row: dict[str, Any], mapped_type: str) -> tuple[Any, ...]:
    """Bind values for one mapped router row. The caller has checked ``event_id``
    and ``timestamp``; every other field is coerced here."""
    success = any(s == "ok" for s in _json_list(row.get("delivery_status")))
    payload = _parse_payload(row.get("payload_json"))
    correlation_id = _text(row.get("correlation_id"))
    return (
        row["event_id"],
        correlation_id,
        _text(payload.get("session_id")) or correlation_id,
        _text(payload.get("agent_id")),
        mapped_type,
        # UTC, as on the push path: queries compare timestamps as text.
        parse_timestamp(row["timestamp"]).isoformat(),
        # Out-of-range or non-finite numbers are stored as NULL rather than summed.
        _bounded(row.get("routing_latency_ms"), MAX_COUNT),
        _bounded(payload.get("cost_cents"), MAX_COST_CENTS),
        _bounded(payload.get("input_tokens"), MAX_COUNT),
        _bounded(payload.get("output_tokens"), MAX_COUNT),
        1.0 if success else 0.0,
        json.dumps({
            "matched_rules": row.get("matched_rules"),
            "consumers_targeted": row.get("consumers_targeted"),
            "delivery_status": row.get("delivery_status"),
        }, default=str),
    )


def _store_page(rows: list[dict[str, Any]], dropped: Sequence[tuple[str, str]] = ()) -> int:
    """Insert the mapped rows of one page and advance the cursor, in one transaction.

    ``rows`` are the page's rows with a usable id, oldest first; ``dropped`` are
    the entries ``_fetch_page`` found without one. Each row is inserted inside its
    own SAVEPOINT. Every row that cannot be stored (no usable id, an unusable
    event_id or timestamp, a per-row insert error) is skipped and counted under
    SKIPPED_KEY in the same transaction, and gets one ``[ingest] skipped router
    row`` log line once the page commits. The cursor moves to the highest id in
    ``rows`` even when none of them was stored, so a malformed row can never stall
    ingestion. A database-level error rolls everything back, nothing is counted,
    and the page is read again on the next sync.
    """
    inserted = 0
    skips: list[tuple[str, str]] = list(dropped)
    with transaction() as conn:
        # Open the page's transaction explicitly: a SAVEPOINT outside a transaction
        # starts one, and its RELEASE would then commit rows without the cursor.
        conn.execute("BEGIN")
        for row in rows:
            label = str(row["id"])
            if _strict_text(row.get("event_id"), MAX_TEXT_LEN) is None:
                skips.append((label, f"event_id is not a string of 1-{MAX_TEXT_LEN} characters"))
                continue
            mapped_type = EVENT_TYPE_MAP.get(f"{row.get('category')}.{row.get('type')}")
            if not mapped_type:
                continue
            if _strict_text(row.get("timestamp"), MAX_TIMESTAMP_LEN) is None:
                skips.append((label, f"timestamp is not a string of 1-{MAX_TIMESTAMP_LEN} characters"))
                continue
            if parse_timestamp(row["timestamp"]) is None:
                skips.append((label, "timestamp is not an ISO-8601 date-time"))
                continue
            conn.execute("SAVEPOINT ingest_row")
            try:
                cur = conn.execute(_INSERT_TASK_EVENT, _row_values(row, mapped_type))
            except ROW_ERRORS as exc:  # see app/db.py; database-level errors propagate
                conn.execute("ROLLBACK TO ingest_row")
                conn.execute("RELEASE ingest_row")
                skips.append((label, f"{type(exc).__name__}: {str(exc)[:200]}"))
                continue
            conn.execute("RELEASE ingest_row")
            if cur.rowcount > 0:
                inserted += 1
        if skips:
            conn.execute(
                "INSERT INTO sync_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + excluded.value",
                (SKIPPED_KEY, str(len(skips))),
            )
        # Advance past every examined row (mapped, unmapped or skipped), so neither a
        # run of unmapped events nor a malformed row can stall the cursor.
        if rows:
            _write_cursor(conn, rows[-1]["id"], _strict_text(rows[-1].get("event_id"), MAX_TEXT_LEN))
    for label, reason in skips:
        print(f"[ingest] skipped router row id={label}: {reason}")
    return inserted


def sync_from_router() -> int:
    """Pull new routing-log rows from event-router. Returns the number of task events stored.

    Returns 0 at once when EVENT_ROUTER_URL is empty (pull ingest off). Reads at
    most EVENT_ROUTER_MAX_PAGES pages of EVENT_ROUTER_PAGE_LIMIT rows; the next
    sync continues from the cursor. Raises RouterUnavailable (or its subclass
    RouterAuthError) when the router cannot be read.
    """
    base = _router_base_url()
    if not base:
        return 0
    if not base.startswith(("http://", "https://")):
        raise RouterUnavailable("EVENT_ROUTER_URL must start with http:// or https://")
    token = router_token()
    if not token:
        raise RouterAuthError(
            "EVENT_ROUTER_TOKEN (or EVENT_ROUTER_TOKEN_FILE) is not set; "
            "event-router 1.1.0+ refuses unauthenticated reads"
        )

    limit = max(1, min(_ROUTER_MAX_LIMIT, Config.EVENT_ROUTER_PAGE_LIMIT))
    ingested = 0
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    with httpx.Client(timeout=Config.EVENT_ROUTER_TIMEOUT_SEC, headers=headers,
                      follow_redirects=False) as client:
        try:
            cursor = _resolve_cursor(client, base)
            for _ in range(max(1, Config.EVENT_ROUTER_MAX_PAGES)):
                rows, dropped, returned = _fetch_page(client, base, cursor, limit)
                if rows or dropped:
                    ingested += _store_page(rows, dropped)
                if not rows:
                    # Nothing on this page has a usable id above the cursor, so there
                    # is nothing to advance to; the next sync asks again.
                    break
                cursor = rows[-1]["id"]
                if returned < limit:
                    break
        except RouterUnavailable as exc:
            exc.ingested = ingested
            raise
    return ingested


def next_sync_delay(consecutive_failures: int) -> float:
    """Seconds until the next background sync.

    AGGREGATE_INTERVAL_SEC while the router answers; after failures, double it
    per consecutive failure, capped at EVENT_ROUTER_BACKOFF_MAX_SEC.
    """
    base = max(1.0, float(Config.AGGREGATE_INTERVAL_SEC))
    if consecutive_failures <= 0:
        return base
    cap = max(base, float(Config.EVENT_ROUTER_BACKOFF_MAX_SEC))
    return min(cap, base * (2 ** min(consecutive_failures, 20)))


def ingest_external_task_event(
    event_id: str,
    correlation_id: str | None,
    session_id: str | None,
    agent_id: str | None,
    tier: str | None,
    event_type: str,
    timestamp: str | None = None,
    duration_ms: int | None = None,
    cost_cents: float | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    rework_count: int = 0,
    quality_score: float | None = None,
    payload: dict[str, Any] | None = None,
) -> bool:
    """Record a task lifecycle event pushed by an external producer (conductor, agents)."""
    timestamp = timestamp or datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO task_events
                (event_id, correlation_id, session_id, agent_id, tier, event_type,
                 timestamp, duration_ms, cost_cents, input_tokens, output_tokens,
                 rework_count, quality_score, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                correlation_id,
                session_id,
                agent_id,
                tier,
                event_type,
                timestamp,
                duration_ms,
                cost_cents,
                input_tokens,
                output_tokens,
                rework_count,
                quality_score,
                json.dumps(payload or {}, default=str),
            ),
        )
        return cur.rowcount > 0
