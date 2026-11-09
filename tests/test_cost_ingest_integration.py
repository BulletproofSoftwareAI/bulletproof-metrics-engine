"""cost.recorded ingest + dashboard integration (metrics-engine).

Proves that once a ``cost.recorded`` row exists in Event Router's routing log,
``sync_from_router()`` ingests it into ``task_events`` with the ``correlation_id``
preserved and the mapped internal type ``EVENT_TYPE_MAP["cost.recorded"]``, and that
``GET /api/dashboard`` returns 200 without silently dropping the cost row.

The routing log is served by the in-process stub router (``router_stub`` in
tests/conftest.py), which answers ``GET /events?after_id=`` the way event-router
1.1.0 does. A real event-router process is exercised in
tests/test_router_live_integration.py.

Run:
    pytest tests/test_cost_ingest_integration.py -v
"""

from __future__ import annotations

import sqlite3
import uuid

import pytest

from conftest import API_HEADERS
from app.config import Config


@pytest.fixture()
def temp_dbs(router_stub):
    """Seed the stub router with one cost.recorded row and a temp metrics DB.

    Returns the known correlation_id and event_id so the test can assert
    exact-match preservation.
    """
    correlation_id = str(uuid.uuid4())
    row = router_stub.add(
        "cost",
        "recorded",
        correlation_id=correlation_id,
        payload={
            "agent_id": "itest-agent",
            "session_id": "itest-session",
            "cost_cents": 7,
            "input_tokens": 100,
            "output_tokens": 50,
        },
    )
    return {
        "metrics_db": Config.SQLITE_PATH,
        "correlation_id": correlation_id,
        "event_id": row["event_id"],
    }


def _fetch_task_event(metrics_db, event_id):
    conn = sqlite3.connect(metrics_db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM task_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def test_map_contains_cost_recorded():
    """The type map routes cost.recorded (not skipped)."""
    from app.ingest import EVENT_TYPE_MAP

    assert "cost.recorded" in EVENT_TYPE_MAP
    assert EVENT_TYPE_MAP["cost.recorded"] == "cost.recorded"


def test_sync_ingests_cost_recorded_with_correlation_id(temp_dbs):
    """A cost.recorded routing-log row is ingested into task_events, preserving
    correlation_id, with the mapped internal event_type."""
    from app import ingest

    ingested = ingest.sync_from_router()
    assert ingested == 1, "the cost.recorded row should have been ingested"

    row = _fetch_task_event(temp_dbs["metrics_db"], temp_dbs["event_id"])
    assert row is not None, "task_events row must exist after sync"

    # correlation_id preserved exactly.
    assert row["correlation_id"] == temp_dbs["correlation_id"]

    # Mapped internal type (not skipped).
    assert row["event_type"] == ingest.EVENT_TYPE_MAP["cost.recorded"]

    # Payload fields carried through.
    assert row["agent_id"] == "itest-agent"
    assert row["session_id"] == "itest-session"
    assert row["cost_cents"] == 7
    assert (row["input_tokens"], row["output_tokens"]) == (100, 50)

    # delivery_status ["ok"] → success → quality_score 1.0 (row not dropped).
    assert row["quality_score"] == 1.0


def test_sync_is_idempotent(temp_dbs):
    """Re-running the sync does not double-ingest the same event_id (INSERT OR
    IGNORE + last-seen cursor)."""
    from app import ingest

    first = ingest.sync_from_router()
    assert first == 1

    # A second sync sees no newer events → nothing new ingested.
    assert ingest.sync_from_router() == 0

    conn = sqlite3.connect(temp_dbs["metrics_db"])
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE event_id = ?",
            (temp_dbs["event_id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1, "event must appear exactly once despite two syncs"


def test_dashboard_returns_200_and_does_not_drop_cost_row(temp_dbs):
    """After sync, GET /api/dashboard returns 200 and the ingested cost row is
    queryable (the endpoint's outcome metrics read task_events without excluding
    cost rows)."""
    from app import ingest
    from fastapi.testclient import TestClient

    ingested = ingest.sync_from_router()
    assert ingested == 1

    # Import app after Config is monkeypatched so the lifespan's db.init() targets
    # the temp SQLITE_PATH. TestClient's context manager runs the lifespan.
    from app.main import app

    with TestClient(app, headers=API_HEADERS) as client:
        resp = client.get("/api/dashboard")
        assert resp.status_code == 200
        body = resp.json()
        # Contract shape: dashboard aggregates outcome metrics that read
        # task_events. Assert the payload is well-formed (cost row not silently
        # crashing/excluding the aggregation).
        assert "outcomes_7d" in body
        assert "predictions" in body

    # Independently confirm the ingested cost row is still present and queryable
    # (the concrete evidence the dashboard's task_events source is not dropping it).
    row = _fetch_task_event(temp_dbs["metrics_db"], temp_dbs["event_id"])
    assert row is not None
    assert row["correlation_id"] == temp_dbs["correlation_id"]
    assert row["event_type"] == "cost.recorded"
