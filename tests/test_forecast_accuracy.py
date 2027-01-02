"""Ended cost forecasts are compared with the cost that was recorded, one sample each."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import backfill, db, ingest, retention
from app import main as app_main
from app.collectors import prediction
from app.config import Config
from conftest import API_HEADERS

NOW = datetime(2026, 11, 20, 12, 30, tzinfo=timezone.utc)


def _cost(event_id: str, when: datetime, cents: float) -> None:
    ingest.ingest_external_task_event(
        event_id=event_id, correlation_id=event_id, session_id="s", agent_id="builder", tier="STANDARD",
        event_type="cost.recorded", timestamp=when.isoformat(), cost_cents=cents)


def _at(monkeypatch, when: datetime) -> None:
    monkeypatch.setattr(prediction, "_now", lambda: when)


def _samples() -> list[tuple]:
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        return conn.execute(
            "SELECT horizon, forecast_value, actual_value, abs_pct_error FROM prediction_quality").fetchall()


@pytest.fixture()
def forecast(metrics_env, monkeypatch):
    """A 24h forecast of 48 cents, made at NOW from three hours of 2 cents each."""
    for h in (2, 3, 4):
        _cost(f"before-{h}", NOW - timedelta(hours=h), 2.0)
    _at(monkeypatch, NOW)
    made = prediction.cost_forecast("24h")
    assert made["p50_cents"] == 48.0 and made["accuracy"]["mape_pct"] is None
    return made


def test_an_ended_forecast_has_one_unchanged_sample(forecast, monkeypatch):
    _cost("in-1", NOW + timedelta(hours=1), 30.0)
    _cost("in-2", NOW + timedelta(hours=24), 10.0)
    _cost("after", NOW + timedelta(hours=24, minutes=1), 500.0)

    _at(monkeypatch, NOW + timedelta(hours=24, minutes=59))
    assert prediction.score_forecasts() == 0, "late events still have time to arrive"
    _at(monkeypatch, NOW + timedelta(hours=25, minutes=1))
    assert prediction.score_forecasts() == 1
    assert prediction.score_forecasts() == 0
    assert _samples() == [("24h", 48.0, 40.0, pytest.approx(20.0))]


def _all_columns() -> list[tuple]:
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        return conn.execute("SELECT * FROM prediction_quality").fetchall()


def test_an_event_that_arrives_late_changes_the_score(forecast, monkeypatch):
    _at(monkeypatch, NOW + timedelta(hours=26))
    prediction.score_forecasts()
    first = _all_columns()
    assert _samples() == [("24h", 48.0, 0.0, 0.0)]
    _cost("late", NOW + timedelta(hours=3), 40.0)
    _at(monkeypatch, NOW + timedelta(hours=50))
    assert prediction.score_forecasts() == 1
    assert _samples() == [("24h", 48.0, 40.0, pytest.approx(20.0))]
    assert _all_columns()[0][6:] == first[0][6:], "same forecast, still measured when it was first scored"
    assert prediction.score_forecasts() == 0


def test_a_cost_that_is_filled_in_later_changes_the_score(forecast, monkeypatch):
    when = NOW + timedelta(hours=3)
    ingest.ingest_external_task_event(
        event_id="done", correlation_id="run", session_id="run", agent_id="builder", tier="STANDARD",
        event_type="task.complete", timestamp=when.isoformat())
    _at(monkeypatch, NOW + timedelta(hours=26))
    prediction.score_forecasts()
    backfill.apply_cost_candidates(backfill.BackfillRequest.model_validate({
        "window": {"start": when - timedelta(minutes=5), "end": when + timedelta(minutes=5)},
        "candidates": [{"cost_event_id": 1, "session_id": "run", "created_at": when, "cost_cents": 96.0,
                        "input_tokens": 1, "output_tokens": 1}]}))
    assert prediction.score_forecasts() == 1
    assert _samples() == [("24h", 48.0, 96.0, pytest.approx(50.0))]


def test_a_partly_purged_period_keeps_its_last_score(forecast, monkeypatch):
    _cost("early", NOW + timedelta(hours=1), 24.0)
    _cost("end", NOW + timedelta(hours=23), 24.0)
    _at(monkeypatch, NOW + timedelta(hours=26))
    prediction.score_forecasts()
    before = _all_columns()
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        conn.execute("DELETE FROM task_events WHERE event_id = 'early'")
        conn.commit()
    _at(monkeypatch, NOW + timedelta(days=Config.GRANULAR_RETENTION_DAYS, hours=2))
    assert prediction.score_forecasts() == 0
    assert _all_columns() == before and before[0][4] == 48.0


def test_a_router_time_with_an_offset_is_stored_in_utc(router_stub):
    row = router_stub.add("cost", "recorded", payload={"cost_cents": 1.0})
    row["timestamp"] = "2026-11-21T17:00:00+05:30"
    assert ingest.sync_from_router() == 1
    assert db.recent_cost_events()[0]["timestamp"] == "2026-11-21T11:30:00+00:00"


def test_the_card_uses_the_configured_threshold():
    html = (app_main.TEMPLATES_DIR / "dashboard.html").read_text(encoding="utf-8")
    line = next(x for x in html.splitlines() if "$('m-mape').className" in x)
    assert "threshold_pct" in line and "40" not in line


def test_the_forecast_and_the_route_say_how_accurate_it_was(forecast, metrics_env, monkeypatch):
    _cost("in", NOW + timedelta(hours=1), 24.0)
    _at(monkeypatch, NOW + timedelta(hours=26))
    prediction.score_forecasts()
    want = {"metric": "cost", "horizon": "24h", "mape_pct": 100.0, "samples": 1, "zero_actual": 0,
            "degraded": True, "threshold_pct": 40.0}
    assert prediction.cost_forecast("24h")["accuracy"] == want
    assert prediction.cost_forecast("7d")["accuracy"]["samples"] == 0
    monkeypatch.chdir(metrics_env)
    with TestClient(app_main.app, headers=API_HEADERS) as client:
        assert client.get("/api/predictions/mape", params={"horizon": "24h"}).json() == want
        assert client.get("/api/predictions/mape").json() == {**want, "horizon": None}
        assert client.get("/api/predictions/mape", params={"horizon": "1y"}).status_code == 422


def test_a_period_without_cost_is_counted_but_not_averaged(forecast, monkeypatch):
    _at(monkeypatch, NOW + timedelta(hours=26))
    assert prediction.score_forecasts() == 1
    got = prediction.mape_recent("cost")
    assert (got["mape_pct"], got["samples"], got["zero_actual"], got["degraded"]) == (None, 0, 1, False)


def test_a_period_that_was_partly_purged_is_not_scored(forecast, monkeypatch):
    monkeypatch.setattr(Config, "GRANULAR_RETENTION_DAYS", 1)
    _at(monkeypatch, NOW + timedelta(hours=26))
    assert prediction.score_forecasts() == 0


def test_the_hourly_pass_scores_before_it_purges_and_purges_after_an_error(monkeypatch):
    calls = []

    def score() -> int:
        calls.append("score")
        raise sqlite3.OperationalError("database is locked")

    def purge() -> int:
        calls.append("purge")
        raise asyncio.CancelledError

    monkeypatch.setattr(Config, "RETENTION_INTERVAL_SEC", 0)
    monkeypatch.setattr(prediction, "score_forecasts", score)
    monkeypatch.setattr(retention, "purge_old_granular", purge)
    asyncio.run(asyncio.wait_for(app_main._retention_loop(), 10))
    assert calls == ["score", "purge"]


def test_old_samples_are_purged(forecast, monkeypatch):
    _at(monkeypatch, NOW + timedelta(hours=26))
    prediction.score_forecasts()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(days=Config.GRANULAR_RETENTION_DAYS + 3)

    monkeypatch.setattr(retention, "datetime", Later)
    retention.purge_old_granular()
    assert _samples() == []


def test_a_database_of_1_5_0_gets_the_new_column(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "SQLITE_PATH", tmp_path / "old.sqlite")
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        conn.execute(
            "CREATE TABLE prediction_quality (id INTEGER PRIMARY KEY AUTOINCREMENT, metric TEXT NOT NULL,"
            " horizon TEXT NOT NULL, forecast_value REAL NOT NULL, actual_value REAL NOT NULL,"
            " abs_pct_error REAL NOT NULL, measured_at TEXT NOT NULL)")
        conn.commit()
    db.init()
    db.init()
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        assert "forecast_id" in {r[1] for r in conn.execute("PRAGMA table_info(prediction_quality)")}
