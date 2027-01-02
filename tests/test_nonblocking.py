"""Blocking SQLite work never stalls the event loop.

NB-01 sync ingest in the background loop does not delay /health.
NB-02 a slow POST /api/sync does not delay /health.
NB-04 retention and prewarm run off the loop (loop-lag probe).
NB-05 _sync_locked() serialises concurrent syncs.
NB-06 the sync-DB handlers are plain ``def`` (run in the threadpool).
NB-03 lives in test_backfill_endpoint.py (needs the backfill route).
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time

from fastapi.testclient import TestClient

from conftest import API_HEADERS
from app import main as app_main
from app.main import app

SLOW_SEC = 3.0
HEALTH_BUDGET_SEC = 0.5


def test_nb01_health_answers_while_ingest_loop_syncs(metrics_env, monkeypatch):
    started = threading.Event()
    finished = threading.Event()

    def slow_sync() -> int:
        started.set()
        time.sleep(SLOW_SEC)
        finished.set()
        return 0

    monkeypatch.setattr(app_main.ingest, "sync_from_router", slow_sync)

    with TestClient(app, headers=API_HEADERS) as client:
        assert started.wait(timeout=5), "ingest loop never called sync_from_router"
        t0 = time.monotonic()
        resp = client.get("/health")
        elapsed = time.monotonic() - t0
        assert resp.status_code == 200
        assert elapsed < HEALTH_BUDGET_SEC, f"/health took {elapsed:.2f}s during ingest"
        assert not finished.is_set(), "sync finished before /health was measured"


def test_nb02_health_answers_during_slow_force_sync(metrics_env, monkeypatch):
    armed = threading.Event()
    started = threading.Event()
    finished = threading.Event()

    def slow_sync() -> int:
        # The ingest loop's startup call returns at once; only the POST is slow.
        if not armed.is_set():
            return 0
        started.set()
        time.sleep(SLOW_SEC)
        finished.set()
        return 7

    monkeypatch.setattr(app_main.ingest, "sync_from_router", slow_sync)

    with TestClient(app, headers=API_HEADERS) as client:
        armed.set()
        result: dict = {}

        def do_post() -> None:
            r = client.post("/api/sync")
            result["status"] = r.status_code
            result["body"] = r.json()

        poster = threading.Thread(target=do_post)
        poster.start()
        assert started.wait(timeout=5), "POST /api/sync never reached sync_from_router"

        t0 = time.monotonic()
        resp = client.get("/health")
        elapsed = time.monotonic() - t0
        assert resp.status_code == 200
        assert elapsed < HEALTH_BUDGET_SEC, f"/health took {elapsed:.2f}s during /api/sync"
        assert not finished.is_set()

        poster.join(timeout=10)
        assert not poster.is_alive()
        assert result == {"status": 200, "body": {"ingested": 7}}


def test_nb04_retention_and_prewarm_do_not_lag_the_loop(monkeypatch):
    def slow_purge() -> int:
        time.sleep(1.0)
        return 3

    def slow_prewarm() -> dict:
        time.sleep(1.0)
        return {"targets": []}

    monkeypatch.setattr(app_main.retention, "purge_old_granular", slow_purge)
    monkeypatch.setattr(app_main.prediction, "cache_prewarm_targets", slow_prewarm)

    async def scenario() -> tuple[float, int, dict]:
        stop = asyncio.Event()
        max_gap = 0.0

        async def ticker() -> None:
            nonlocal max_gap
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                max_gap = max(max_gap, now - last)
                last = now

        tick_task = asyncio.create_task(ticker())
        await asyncio.sleep(0.05)
        purged, targets = await asyncio.gather(
            app_main._run_retention_once(), app_main._run_prewarm_once()
        )
        stop.set()
        await tick_task
        return max_gap, purged, targets

    max_gap, purged, targets = asyncio.run(scenario())
    assert purged == 3
    assert targets == {"targets": []}
    assert max_gap < 0.2, f"event loop stalled for {max_gap:.3f}s"


def test_nb05_sync_locked_serialises_concurrent_syncs(monkeypatch):
    counter_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    calls = 0

    def slow_sync() -> int:
        nonlocal in_flight, max_in_flight, calls
        with counter_lock:
            in_flight += 1
            calls += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.3)
        with counter_lock:
            in_flight -= 1
        return 1

    monkeypatch.setattr(app_main.ingest, "sync_from_router", slow_sync)

    threads = [threading.Thread(target=app_main._sync_locked) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert calls == 2
    assert max_in_flight == 1


CONVERTED_HANDLERS = [
    "post_event",
    "force_sync",
    "get_outcomes",
    "get_one_outcome",
    "get_predictions",
    "get_cost_forecast",
    "get_session_trajectory",
    "hourly_demand",
    "weekly_demand",
    "prewarm",
    "mape",
    "post_weekly_digest",
    "list_reports",
    "dashboard_data",
    "cost_events",
    "daily_rollups",
]


def test_nb06_sync_db_handlers_are_plain_functions():
    assert len(CONVERTED_HANDLERS) == 16
    for name in CONVERTED_HANDLERS:
        fn = getattr(app_main, name)
        assert inspect.iscoroutinefunction(fn) is False, f"{name} is still async"
    # health and dashboard stay async (no blocking work).
    assert inspect.iscoroutinefunction(app_main.health) is True
    assert inspect.iscoroutinefunction(app_main.dashboard) is True
