"""Regressions for the 2026-11 release claim audit (metrics-engine 1.2.1).

1. Daily roll-ups accumulate across retention passes. The purge runs hourly with
   a sliding cutoff, so one calendar day is rolled up in several slices; the old
   ``INSERT OR REPLACE`` kept only the last slice of each day.
2. ``GET /api/cost-events`` enforces its documented bounds (1..200); a negative
   SQLite LIMIT used to mean "no limit".
3. ``POST /api/events/ingest`` rejects negative and non-finite numbers, as the
   backfill endpoint already does. An ``Infinity`` cost used to be stored and
   then break every JSON read that summed it.
4. Reading forecasts does not grow the ``forecasts`` table without bound: one
   stored row per horizon per hour, and old rows are purged with the granular data.
5. The dashboard polls at the interval ``/api/dashboard`` advertises
   (``DASHBOARD_REFRESH_SEC``) instead of a hard-coded 30 s.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import API_HEADERS
from app import ingest, retention
from app.collectors import prediction
from app.config import Config

REPO_ROOT = Path(__file__).resolve().parent.parent
DAY = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _fake_now(monkeypatch, module, when: datetime) -> None:
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: D401 - datetime API
            return when if tz is None else when.astimezone(tz)

    monkeypatch.setattr(module, "datetime", _FixedDateTime)


def _push(event_id: str, event_type: str, ts: datetime, cost: float | None = None) -> None:
    ingest.ingest_external_task_event(
        event_id=event_id, correlation_id=event_id, session_id="s1", agent_id="builder",
        tier="STANDARD", event_type=event_type, timestamp=ts.isoformat(), cost_cents=cost,
    )


def _rollups(metrics_env) -> dict[str, tuple[float, int]]:
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        rows = conn.execute(
            "SELECT metric, value, sample_count FROM metric_rollups "
            "WHERE bucket_start = '2026-01-01' AND agent_id = 'builder' AND tier = 'STANDARD'"
        ).fetchall()
    return {m: (v, n) for m, v, n in rows}


# --- 1. roll-ups ------------------------------------------------------------

def test_daily_rollup_accumulates_across_hourly_purge_passes(metrics_env, monkeypatch):
    _push("d1", "task.dispatch", DAY.replace(hour=10), cost=5.0)
    _push("c1", "task.complete", DAY.replace(hour=10, minute=30), cost=1.0)
    _push("d2", "task.dispatch", DAY.replace(hour=12), cost=7.0)
    _push("c2", "task.complete", DAY.replace(hour=12, minute=30), cost=2.0)
    retention_days = timedelta(days=Config.GRANULAR_RETENTION_DAYS)

    # Pass 1: the cutoff sits at 11:00 on DAY, so only the 10:xx slice is rolled up.
    _fake_now(monkeypatch, retention, DAY.replace(hour=11) + retention_days)
    assert retention.purge_old_granular() == 2
    # Pass 2, one hour later in spirit: the cutoff passes 12:xx too.
    _fake_now(monkeypatch, retention, DAY.replace(hour=13) + retention_days)
    assert retention.purge_old_granular() == 2

    got = _rollups(metrics_env)
    assert got["task_dispatches_daily"] == (2, 2)
    assert got["task_completes_daily"] == (2, 2)
    assert got["task_cost_cents_daily"] == (15.0, 4)


def test_purge_pass_with_nothing_new_leaves_rollups_unchanged(metrics_env, monkeypatch):
    _push("d1", "task.dispatch", DAY.replace(hour=10), cost=5.0)
    _fake_now(monkeypatch, retention, DAY.replace(hour=11) + timedelta(days=Config.GRANULAR_RETENTION_DAYS))
    assert retention.purge_old_granular() == 1
    assert retention.purge_old_granular() == 0
    assert _rollups(metrics_env)["task_dispatches_daily"] == (1, 1)


# --- 2. /api/cost-events bounds -------------------------------------------------

@pytest.fixture()
def client(metrics_env, monkeypatch):
    monkeypatch.delenv("METRICS_BACKFILL_HMAC_SECRET", raising=False)
    from app.main import app

    with TestClient(app, headers=API_HEADERS) as c:
        yield c


@pytest.mark.parametrize("limit", ["-1", "0"])
def test_cost_events_limit_below_one_is_rejected(client, limit):
    for i in range(3):
        _push(f"cost-{i}", "cost.recorded", DAY + timedelta(minutes=i), cost=1.0)
    resp = client.get(f"/api/cost-events?limit={limit}")
    assert resp.status_code == 422


def test_cost_events_limit_above_200_is_rejected(client):
    assert client.get("/api/cost-events?limit=201").status_code == 422
    assert client.get("/api/cost-events?limit=200").status_code == 200


# --- 3. push-ingest numeric bounds ------------------------------------------------

def _post_raw(client, body: str):
    return client.post("/api/events/ingest", content=body,
                       headers={"Content-Type": "application/json"})


@pytest.mark.parametrize(
    "field,value",
    [
        ("cost_cents", "-50"),
        ("cost_cents", "Infinity"),
        ("cost_cents", "NaN"),
        ("duration_ms", "-1"),
        ("input_tokens", "-1"),
        ("output_tokens", "-1"),
        ("rework_count", "-1"),
        ("quality_score", "-0.5"),
        ("quality_score", "1.5"),
        ("quality_score", "Infinity"),
    ],
)
def test_push_ingest_rejects_out_of_range_numbers(client, field, value):
    body = '{"event_id": "bad-1", "event_type": "task.complete", "%s": %s}' % (field, value)
    resp = _post_raw(client, body)
    assert resp.status_code == 422, resp.text
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == 0


def test_push_ingest_accepts_documented_example(client):
    body = (
        '{"event_id": "evt-0001", "correlation_id": "task-42", "event_type": "task.complete",'
        ' "duration_ms": 4200, "cost_cents": 3.5, "input_tokens": 1800, "output_tokens": 600,'
        ' "rework_count": 0, "quality_score": 1.0}'
    )
    resp = _post_raw(client, body)
    assert resp.status_code == 202
    assert resp.json() == {"event_id": "evt-0001", "stored": True}
    assert client.get("/api/outcomes").status_code == 200


# --- 4. forecasts table growth ---------------------------------------------------

def _forecast_rows() -> int:
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        return conn.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0]


def test_repeated_forecast_reads_store_one_row_per_horizon_per_hour(metrics_env, monkeypatch):
    now = datetime.now(timezone.utc).replace(minute=30, second=0, microsecond=0)
    for h in (2, 3, 4):
        _push(f"cost-{h}", "cost.recorded", now - timedelta(hours=h), cost=float(h))
    _fake_now_prediction = lambda: now  # noqa: E731
    monkeypatch.setattr(prediction, "_now", _fake_now_prediction)

    first = prediction.cost_forecast("24h")
    second = prediction.cost_forecast("24h")
    assert first["method"].startswith("empirical_quantiles")
    assert _forecast_rows() == 1
    assert second["forecast_id"] == first["forecast_id"]

    prediction.cost_forecast("7d")
    assert _forecast_rows() == 2

    monkeypatch.setattr(prediction, "_now", lambda: now + timedelta(hours=1))
    prediction.cost_forecast("24h")
    assert _forecast_rows() == 3


def test_retention_purges_old_forecasts(metrics_env, monkeypatch):
    old = DAY
    recent = DAY + timedelta(days=Config.GRANULAR_RETENTION_DAYS + 1)
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        for fid, at in (("old", old), ("recent", recent)):
            conn.execute(
                "INSERT INTO forecasts (forecast_id, horizon, metric, p50, forecast_at, forecast_for)"
                " VALUES (?, '24h', 'cost', 1.0, ?, ?)",
                (fid, at.isoformat(), (at + timedelta(hours=24)).isoformat()),
            )
        conn.commit()
    _fake_now(monkeypatch, retention, recent + timedelta(hours=1))
    retention.purge_old_granular()
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        ids = {r[0] for r in conn.execute("SELECT forecast_id FROM forecasts")}
    assert ids == {"recent"}


# --- 5. dashboard refresh interval ------------------------------------------------

def test_dashboard_uses_advertised_refresh_interval():
    html = (REPO_ROOT / "app" / "templates" / "dashboard.html").read_text(encoding="utf-8")
    assert "setInterval(refresh, 30000)" not in html
    assert "refresh_interval_sec" in html
