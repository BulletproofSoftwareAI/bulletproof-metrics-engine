"""Regressions for oversized numbers (release-audit fix round 2, metrics-engine 1.2.2).

1. ``POST /api/events/ingest`` bounds every count like the backfill model
   (``0 <= n <= 2147483647``; ``cost_cents <= 1e9``). Without an upper bound an int64-max token count
   was stored, and the next ``SUM(input_tokens)`` raised SQLite "integer
   overflow", so ``/api/outcomes``, ``/api/dashboard`` and
   ``/api/outcomes/context_efficiency`` answered 500 until the rows aged out.
   A count beyond int64 (``10**30``) made the POST itself answer 500.
2. Reads survive oversized rows that are already stored (written before the
   bound existed, or by direct DB access): no read endpoint answers 500.
3. The pull path (router rows) applies the same bounds: an out-of-range or
   non-finite number is stored as NULL, and one bad row can no longer abort
   its whole page (a ``10**30`` count raised OverflowError at bind time, so
   the cursor never advanced past that page). This covers the numeric fields
   only; text fields and per-row isolation are in test_pull_row_isolation.py.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from conftest import API_HEADERS
from app import ingest
from app.config import Config

INT64_MAX = 9223372036854775807
INT32_MAX = 2147483647

READS = (
    "/api/outcomes",
    "/api/outcomes/context_efficiency",
    "/api/outcomes/cost_per_outcome",
    "/api/dashboard",
    "/api/predictions",
    "/api/predictions/cost",
    "/api/predictions/session/s1",
    "/api/cost-events",
)


@pytest.fixture()
def client(metrics_env, monkeypatch):
    monkeypatch.delenv("METRICS_BACKFILL_HMAC_" + "SECRET", raising=False)
    from app.main import app

    with TestClient(app, raise_server_exceptions=False, headers=API_HEADERS) as c:
        yield c


def _post_raw(client, body: str):
    return client.post("/api/events/ingest", content=body,
                       headers={"Content-Type": "application/json"})


def _row_count() -> int:
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        return conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]


def _failing_reads(client) -> list[tuple[str, int]]:
    bad = []
    for path in READS:
        resp = client.get(path)
        if resp.status_code != 200:
            bad.append((path, resp.status_code))
    return bad


# --- 1. push ingest upper bounds ----------------------------------------------

@pytest.mark.parametrize("field", ["duration_ms", "input_tokens", "output_tokens", "rework_count"])
@pytest.mark.parametrize("value", [INT32_MAX + 1, INT64_MAX, 10**30])
def test_push_ingest_rejects_counts_above_int32(client, field, value):
    body = '{"event_id": "big-1", "event_type": "task.complete", "%s": %d}' % (field, value)
    resp = _post_raw(client, body)
    assert resp.status_code == 422, (resp.status_code, resp.text[:200])
    assert "input" not in resp.json()["detail"][0]
    assert _row_count() == 0


@pytest.mark.parametrize("value", ["1000000000.5", "1e308"])
def test_push_ingest_rejects_cost_above_backfill_cap(client, value):
    body = '{"event_id": "big-c", "event_type": "cost.recorded", "cost_cents": %s}' % value
    assert _post_raw(client, body).status_code == 422
    assert _row_count() == 0


def test_push_ingest_accepts_cost_at_cap(client):
    body = '{"event_id": "cap-c", "event_type": "cost.recorded", "cost_cents": 1000000000}'
    assert _post_raw(client, body).status_code == 202


@pytest.mark.parametrize("field", ["duration_ms", "input_tokens", "output_tokens", "rework_count"])
def test_push_ingest_accepts_int32_max(client, field):
    body = '{"event_id": "edge-1", "event_type": "task.complete", "%s": %d}' % (field, INT32_MAX)
    assert _post_raw(client, body).status_code == 202
    assert _row_count() == 1


def test_two_int64_token_posts_leave_reads_working(client):
    now = datetime.now(timezone.utc)
    for i in range(2):
        body = (
            '{"event_id": "t%d", "event_type": "task.complete", "correlation_id": "c%d",'
            ' "timestamp": "%s", "input_tokens": %d, "output_tokens": 1}'
            % (i, i, (now - timedelta(minutes=i + 1)).isoformat(), INT64_MAX)
        )
        assert _post_raw(client, body).status_code == 422
    assert _failing_reads(client) == []


# --- 2. reads over rows that are already stored ------------------------------------

def _store_direct(rows: list[dict]) -> None:
    """Write rows straight into the DB, as data stored before the bounds existed."""
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        for r in rows:
            conn.execute(
                "INSERT INTO task_events (event_id, correlation_id, session_id, agent_id, event_type,"
                " timestamp, duration_ms, cost_cents, input_tokens, output_tokens, rework_count)"
                " VALUES (?, ?, 's1', 'a', ?, ?, ?, ?, ?, ?, ?)",
                (r["event_id"], r["event_id"], r["event_type"], r["timestamp"], r.get("duration_ms"),
                 r.get("cost_cents"), r.get("input_tokens"), r.get("output_tokens"),
                 r.get("rework_count", 0)),
            )
        conn.commit()


def test_reads_survive_int64_rows_already_stored(client):
    now = datetime.now(timezone.utc)
    rows = []
    for i, et in enumerate(("task.complete", "task.complete", "cost.recorded", "task.dispatch")):
        rows.append({
            "event_id": f"old{i}", "event_type": et,
            "timestamp": (now - timedelta(minutes=i + 1)).isoformat(),
            "duration_ms": INT64_MAX, "cost_cents": 1.0, "input_tokens": INT64_MAX,
            "output_tokens": INT64_MAX, "rework_count": INT64_MAX,
        })
    _store_direct(rows)
    assert _failing_reads(client) == []
    eff = client.get("/api/outcomes/context_efficiency").json()
    assert eff["value"] == 0.5
    assert eff["input_tokens"] == eff["output_tokens"] > INT64_MAX


def test_context_efficiency_counts_stay_integers(client):
    now = datetime.now(timezone.utc)
    _store_direct([
        {"event_id": "n1", "event_type": "task.complete", "timestamp": (now - timedelta(minutes=1)).isoformat(),
         "input_tokens": 1800, "output_tokens": 600},
    ])
    eff = client.get("/api/outcomes/context_efficiency").json()
    assert (eff["input_tokens"], eff["output_tokens"], eff["value"]) == (1800, 600, 0.25)
    assert isinstance(eff["input_tokens"], int) and isinstance(eff["output_tokens"], int)


# --- 3. pull path ----------------------------------------------------------------

def _router_row(rid: int, payload_json: str, latency=1) -> dict:
    return {"id": rid, "event_id": f"r{rid}", "category": "cost", "type": "recorded",
            "correlation_id": f"c{rid}", "timestamp": datetime.now(timezone.utc).isoformat(),
            "routing_latency_ms": latency, "delivery_status": '["ok"]', "payload_json": payload_json}


def _stored(event_id: str) -> tuple:
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        return conn.execute(
            "SELECT duration_ms, cost_cents, input_tokens, output_tokens FROM task_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()


@pytest.mark.parametrize(
    "payload_json,latency",
    [
        ('{"cost_cents": -500, "input_tokens": -1, "output_tokens": -2}', -1),
        ('{"cost_cents": Infinity, "input_tokens": %d, "output_tokens": %d}' % (INT64_MAX, 10**30), 10**30),
        ('{"cost_cents": NaN, "input_tokens": "12", "output_tokens": true}', float("inf")),
        ('{"cost_cents": 1.5e9, "input_tokens": %d, "output_tokens": 1.5e300}' % (INT32_MAX + 1), INT32_MAX + 1),
    ],
)
def test_pull_path_stores_out_of_range_numbers_as_null(metrics_env, payload_json, latency):
    stored = ingest._store_page([_router_row(1, payload_json, latency)])
    assert stored == 1
    assert _stored("r1") == (None, None, None, None)


def test_pull_path_keeps_in_range_numbers(metrics_env):
    ingest._store_page([_router_row(1, '{"cost_cents": 3.5, "input_tokens": 1800, "output_tokens": 600}', 0.5)])
    assert _stored("r1") == (0.5, 3.5, 1800, 600)


def test_pull_path_bad_row_does_not_abort_its_page(metrics_env):
    rows = [
        _router_row(1, '{"cost_cents": 1, "input_tokens": %d}' % 10**30),
        _router_row(2, '{"cost_cents": 2, "input_tokens": 10, "output_tokens": 5}'),
    ]
    assert ingest._store_page(rows) == 2
    assert _stored("r2") == (1, 2.0, 10, 5)
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        cursor = conn.execute("SELECT value FROM sync_state WHERE key = ?", (ingest.CURSOR_KEY,)).fetchone()
    assert cursor == ("2",)
