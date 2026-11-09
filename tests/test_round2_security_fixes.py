"""Round-2 adversarial review regressions (metrics-engine).

Covers two corroborated HIGH findings:

1. ``app/main.py:163`` — ``GET /api/outcomes/{metric}`` resolved the caller-supplied
   name with ``getattr(outcome, metric)``, so any module-level callable was
   reachable: private helpers (``_bucket``), imported symbols (``connect``,
   ``statistics``…). Now resolved through ``outcome.METRIC_FUNCTIONS``.

2. ``app/ingest.py:110`` — ``sync_from_router()`` advanced the last-seen cursor only
   for *mapped* events, so a trailing run of unmapped events was re-fetched on every
   sync (and a run longer than the 5000-row LIMIT stalled the cursor permanently).
   Since 1.2.0 the routing log is read over event-router's HTTP API; these tests
   run against the in-process stub router (tests/conftest.py).

Run:
    pytest tests/test_round2_security_fixes.py -v
"""

from __future__ import annotations

import pytest

from conftest import API_HEADERS
from app.config import Config


# ---------------------------------------------------------------------------
# Finding 1 — unrestricted attribute lookup on the outcome module
# ---------------------------------------------------------------------------

def test_metric_allowlist_covers_every_public_metric():
    """The allowlist and the aggregate endpoint agree — no metric silently drops
    out of /api/outcomes/{metric} when a new one is added."""
    from app.collectors import outcome

    assert set(outcome.METRIC_FUNCTIONS) == {
        "completion_rate",
        "ttr",
        "first_pass_rate",
        "rework_frequency",
        "quality_trend",
        "recovery_rate",
        "context_efficiency",
        "cost_per_outcome",
    }
    for name, fn in outcome.METRIC_FUNCTIONS.items():
        assert callable(fn), name


@pytest.mark.parametrize(
    "attr",
    [
        "_bucket",              # private helper
        "_now",                 # private helper
        "_correlation_lifecycles",
        "_terminal_event",
        "connect",              # imported from ..db — DB handle factory
        "statistics",           # imported stdlib module
        "all_metrics",          # real function, but not an individual metric
    ],
)
def test_non_metric_module_attributes_are_not_callable_via_api(tmp_path, monkeypatch, attr):
    """Every one of these resolves via getattr(outcome, ...) — the API must still
    answer 404 rather than invoking them."""
    from app.collectors import outcome
    from fastapi.testclient import TestClient

    # Precondition: the attribute really is reachable on the module, so this test
    # would have exercised the old getattr() path.
    assert getattr(outcome, attr, None) is not None, f"{attr} should exist on the module"
    assert attr not in outcome.METRIC_FUNCTIONS

    monkeypatch.setattr(Config, "SQLITE_PATH", tmp_path / "metrics.sqlite")
    from app.main import app

    with TestClient(app, headers=API_HEADERS) as client:
        resp = client.get(f"/api/outcomes/{attr}")
        assert resp.status_code == 404, resp.text
        assert "unknown metric" in resp.json()["detail"]


def test_allowlisted_metric_still_works(tmp_path, monkeypatch):
    """The fix must not break the legitimate path."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(Config, "SQLITE_PATH", tmp_path / "metrics.sqlite")
    from app.main import app

    with TestClient(app, headers=API_HEADERS) as client:
        resp = client.get("/api/outcomes/completion_rate")
        assert resp.status_code == 200, resp.text
        assert isinstance(resp.json(), dict)


# ---------------------------------------------------------------------------
# Finding 2 — sync cursor stalls on unmapped events
# ---------------------------------------------------------------------------

@pytest.fixture()
def router_with_trailing_unmapped(router_stub):
    """Serve a routing log with one mapped event followed by two unmapped ones."""
    rows = [
        router_stub.add("agent", "dispatch", payload={"agent_id": "t", "session_id": "s"}),     # mapped
        router_stub.add("telemetry", "heartbeat", payload={"agent_id": "t", "session_id": "s"}),  # unmapped
        router_stub.add("telemetry", "heartbeat", payload={"agent_id": "t", "session_id": "s"}),  # unmapped
    ]
    return {"rows": rows, "stub": router_stub}


def test_cursor_advances_past_trailing_unmapped_events(router_with_trailing_unmapped):
    """After a sync, the cursor points at the LAST row examined — including
    unmapped ones — not at the last mapped row."""
    from app import ingest

    ingested = ingest.sync_from_router()
    assert ingested == 1, "only the agent.dispatch row is mapped"

    last_row = router_with_trailing_unmapped["rows"][-1]
    assert ingest.get_last_seen_event_id() == last_row["event_id"], (
        "cursor stalled on the last mapped event — trailing unmapped events will be "
        "re-fetched forever"
    )
    assert ingest.get_router_cursor() == last_row["id"]


def test_second_sync_refetches_nothing(router_with_trailing_unmapped):
    """With the cursor advanced past the unmapped tail, the next sync asks the
    router for rows after the last one and gets none — nothing is re-scanned."""
    from app import ingest

    stub = router_with_trailing_unmapped["stub"]
    assert ingest.sync_from_router() == 1
    stub.requests.clear()
    assert ingest.sync_from_router() == 0

    after_ids = [int(r["query"]["after_id"]) for r in stub.event_requests()]
    last_id = router_with_trailing_unmapped["rows"][-1]["id"]
    assert after_ids == [last_id]
    remaining = [r for r in stub.rows if r["id"] > last_id]
    assert remaining == [], (
        f"{len(remaining)} router rows still sit past the cursor and will be re-fetched "
        "on every subsequent sync"
    )
