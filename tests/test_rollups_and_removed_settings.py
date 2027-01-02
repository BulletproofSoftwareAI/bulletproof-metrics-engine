"""GET /api/rollups, the unused pre-warm table, and the price settings that had no effect."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db, ingest, retention
from app.config import REMOVED_SETTINGS, Config
from app.main import app
from conftest import API_HEADERS

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def client(metrics_env, monkeypatch):
    monkeypatch.chdir(metrics_env)
    with TestClient(app, raise_server_exceptions=False, headers=API_HEADERS) as c:
        yield c


@pytest.fixture()
def days(client):
    """Three purged days, and today, which is still granular. Returns them oldest first."""
    now = datetime.now(timezone.utc)
    old = [now - timedelta(days=Config.GRANULAR_RETENTION_DAYS + n) for n in (4, 3, 2)]
    for i, when in enumerate([*old, now]):
        for kind, cost in (("task.dispatch", None), ("task.complete", 2.5)):
            ingest.ingest_external_task_event(
                event_id=f"{kind}-{i}", correlation_id=f"c{i}", session_id="s", agent_id="builder",
                tier="STANDARD", event_type=kind, timestamp=when.isoformat(), cost_cents=cost)
    assert retention.purge_old_granular() == 6
    return [d.date().isoformat() for d in old]


def _get(client, **params):
    r = client.get("/api/rollups", params=params)
    assert r.status_code == 200, r.text
    return r.json()["rollups"]


def test_it_reads_the_daily_totals_newest_first(client, days):
    rows = _get(client)
    assert [r["day"] for r in rows] == [d for d in reversed(days) for _ in range(3)]
    assert _get(client, metric="task_cost_cents_daily", start=days[2]) == [{
        "metric": "task_cost_cents_daily", "day": days[2], "agent_id": "builder", "tier": "STANDARD",
        "value": 2.5, "sample_count": 1}]


def test_it_filters_by_day_and_pages(client, days):
    metric = "task_dispatches_daily"
    assert [r["day"] for r in _get(client, metric=metric, start=days[0], end=days[1])] == [days[1], days[0]]
    assert [r["day"] for r in _get(client, metric=metric, limit=1, offset=1)] == [days[1]]
    assert _get(client, start="2999-01-01") == []


@pytest.mark.parametrize("params", [
    {"metric": "nope"}, {"start": "yesterday"}, {"end": "2026-13-01"}, {"limit": 0}, {"limit": 5001},
    {"offset": -1}, {"offset": 2**63},
    {"start": "0"}, {"end": "0"}, {"start": "1767225600"}, {"start": "2026-01-01T00:00:00"}, {"start": ""}])
def test_a_bad_parameter_is_a_422(client, params):
    assert client.get("/api/rollups", params=params).status_code == 422


def _tables() -> set[str]:
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_a_new_database_has_no_prewarm_table(metrics_env):
    assert "metric_rollups" in _tables() and "prewarm_runs" not in _tables()


def test_an_existing_prewarm_table_is_left_alone(metrics_env):
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        conn.execute("CREATE TABLE prewarm_runs (run_id INTEGER PRIMARY KEY, started_at TEXT)")
        conn.execute("INSERT INTO prewarm_runs (started_at) VALUES ('2026-01-01')")
        conn.commit()
    db.init()
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        assert conn.execute("SELECT count(*) FROM prewarm_runs").fetchone()[0] == 1


@pytest.mark.parametrize("value", ["80", "", "0.8"])
def test_an_old_price_setting_does_not_stop_the_start(value):
    names = [f"PRICING_{m}_{d}" for m in ("HAIKU", "SONNET", "OPUS") for d in ("INPUT", "OUTPUT")]
    out = subprocess.run(
        [sys.executable, "-c", "import app.main; from app.config import Config; print([n for n in dir(Config) if 'COST_' in n])"],
        cwd=REPO, env={**os.environ, **{n: value for n in names}}, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip() == "[]"


def test_an_old_price_setting_is_named_at_start(metrics_env, monkeypatch, capsys):
    monkeypatch.chdir(metrics_env)
    monkeypatch.setenv("PRICING_OPUS_INPUT", "123.45")
    with TestClient(app, headers=API_HEADERS) as c:
        assert c.get("/health").status_code == 200
    warnings = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[config]")]
    assert warnings == ["[config] warning: these settings were removed and have no effect: PRICING_OPUS_INPUT"]


def test_without_an_old_setting_nothing_is_said(metrics_env, monkeypatch, capsys):
    monkeypatch.chdir(metrics_env)
    for name in REMOVED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    with TestClient(app, headers=API_HEADERS):
        pass
    assert "[config]" not in capsys.readouterr().out
