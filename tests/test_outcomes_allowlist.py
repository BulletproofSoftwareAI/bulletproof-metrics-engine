"""/api/outcomes/{metric} dispatches only to an allowlist.

Before the fix, getattr(outcome, metric) reached db.connect, so
GET /api/outcomes/connect?period=7d created a file named "7d".
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from conftest import API_HEADERS
from app.config import Config
from app.main import app

FORBIDDEN = ["/api/outcomes/connect?period=7d", "/api/outcomes/_now", "/api/outcomes/datetime"]


@pytest.fixture()
def client(metrics_env, monkeypatch):
    monkeypatch.chdir(metrics_env)
    with TestClient(app, raise_server_exceptions=False, headers=API_HEADERS) as c:
        yield c


def test_oc01_non_metric_attributes_return_404(client):
    for url in FORBIDDEN:
        resp = client.get(url)
        assert resp.status_code == 404, f"{url} -> {resp.status_code}"


def test_oc02_no_file_created(client, metrics_env):
    db_dir = Config.SQLITE_PATH.parent
    before_cwd = sorted(os.listdir(metrics_env))
    before_db = sorted(os.listdir(db_dir))
    for url in FORBIDDEN + ["/api/outcomes/connect?period=probe.sqlite"]:
        client.get(url)
    assert sorted(os.listdir(metrics_env)) == before_cwd
    assert sorted(os.listdir(db_dir)) == before_db


def test_oc03_every_allowlisted_metric_returns_200(client):
    from app.collectors import outcome
    from app.main import _OUTCOME_METRICS

    # One allowlist: the API dispatches through outcome.METRIC_FUNCTIONS. The
    # aggregate (all_metrics) is served by GET /api/outcomes, not by name.
    assert _OUTCOME_METRICS is outcome.METRIC_FUNCTIONS
    assert set(_OUTCOME_METRICS) == {
        "completion_rate", "ttr", "first_pass_rate", "rework_frequency", "quality_trend",
        "recovery_rate", "context_efficiency", "cost_per_outcome",
    }
    for name in _OUTCOME_METRICS:
        resp = client.get(f"/api/outcomes/{name}?period=7d")
        assert resp.status_code == 200, f"{name} -> {resp.status_code}"
        assert isinstance(resp.json(), dict)


def test_oc04_period_outside_allowlist_is_422(client):
    assert client.get("/api/outcomes/ttr?period=90d").status_code == 422


def test_oc05_aggregate_is_not_addressable_by_name(client):
    assert client.get("/api/outcomes/all_metrics?period=7d").status_code == 404
    resp = client.get("/api/outcomes?period=7d")
    assert resp.status_code == 200
    assert "completion_rate" in resp.json()
