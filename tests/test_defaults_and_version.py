"""Release defaults: one version source, integrations off unless configured,
and the dashboard renders under the pinned Starlette 1.x."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import API_HEADERS
from app import __version__
from app.main import app

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def client(metrics_env, monkeypatch):
    monkeypatch.delenv("METRICS_BACKFILL_HMAC_SECRET", raising=False)
    with TestClient(app, headers=API_HEADERS) as c:
        yield c


def test_health_reports_package_version(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    assert app.version == __version__


def test_dashboard_renders(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "<html" in resp.text.lower()


def test_backfill_is_off_without_secret(client):
    resp = client.post("/api/backfill/costs", content=b"{}", headers={"content-type": "application/json"})
    assert resp.status_code == 503


def test_event_router_url_default_is_local_router():
    """With no environment override, pull ingest targets a router on this host."""
    env = {k: v for k, v in os.environ.items() if k != "EVENT_ROUTER_URL"}
    out = subprocess.run(
        [sys.executable, "-c", "from app.config import Config; print(repr(Config.EVENT_ROUTER_URL))"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "'http://localhost:8085'"


def test_event_router_url_is_configurable():
    env = {**os.environ, "EVENT_ROUTER_URL": "http://event-router.example.com:8085"}
    out = subprocess.run(
        [sys.executable, "-c", "from app.config import Config; print(Config.EVENT_ROUTER_URL)"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "http://event-router.example.com:8085"


def test_empty_event_router_url_turns_pull_ingest_off():
    """EVENT_ROUTER_URL='' is the documented off switch: the sync makes no call."""
    env = {**os.environ, "EVENT_ROUTER_URL": ""}
    out = subprocess.run(
        [sys.executable, "-c",
         "from app.config import Config; from app import ingest; "
         "print(repr(Config.EVENT_ROUTER_URL), ingest.sync_from_router())"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "'' 0"
