"""health/v1 conformance (bulletproof-marketplace contracts/health-v1.md).

The contract's conformance list: the shape; 503 only when a required check is down; every
optional dependency `off` when unconfigured and `degraded` (never `down`) when it fails; no
URL or secret in any `detail`; public, uncached, the same answer for every caller. /health
reads in-process state only (NB-01/NB-02 in test_nonblocking.py time it).
"""
from __future__ import annotations

import asyncio
import re
import threading
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from conftest import API_HEADERS, STUB_TOKEN
from app import __version__
from app import main as app_main
from app.config import Config
from app.main import app

SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")
# A detail carries counts, versions and error class names only.
LEAKS = re.compile(r"://|(?:^|\s)/[A-Za-z]|\\|@|token|secret|password|EXAMPLE-", re.I)


def assert_health_v1(body: dict, code: int, name: str) -> None:
    assert body["contract"] == "health/v1"
    assert body["name"] == name
    assert SEMVER.match(body["version"]), body["version"]
    assert body["status"] in ("ok", "degraded", "down")
    assert isinstance(body["checks"], list) and body["checks"]
    seen = set()
    for c in body["checks"]:
        assert set(c) == {"name", "status", "detail"}, c
        assert SNAKE.match(c["name"]) and c["name"] not in seen, c
        seen.add(c["name"])
        assert c["status"] in ("ok", "degraded", "down", "off"), c
        assert isinstance(c["detail"], str) and c["detail"] and not LEAKS.search(c["detail"]), c
    ranks = {"ok": 0, "degraded": 1, "down": 2}
    worst = max((ranks[c["status"]] for c in body["checks"] if c["status"] != "off"), default=0)
    assert ranks[body["status"]] == worst
    assert code == (503 if body["status"] == "down" else 200)



async def _idle_ingest_loop() -> None:
    """Stands in for the background ingest loop: never syncs, never writes _HEALTH."""
    await asyncio.Event().wait()


@contextmanager
def health_client(monkeypatch):
    """A TestClient whose lifespan starts no ingest loop.

    These tests inject _HEALTH and read it back through /health. The real loop's first pass
    (sync_from_router() returns 0 with the router off) writes router_last="ok" and
    store_error=None from the event loop at a moment the test does not control, so it could
    land after the injection and before the GET: the 2026-12-17 main CI failure
    (run 50157217390). Here /health must report exactly what the test set; the real loop's
    writes are covered by test_the_real_ingest_loop_feeds_health below.
    """
    monkeypatch.setattr(app_main, "_ingest_loop", _idle_ingest_loop)
    with TestClient(app, headers=API_HEADERS) as c:
        yield c


@pytest.fixture()
def client(metrics_env, monkeypatch):
    with health_client(monkeypatch) as c:
        yield c


def get(client, **kw):
    r = client.get("/health", **kw)
    return r, r.json()


def by_name(body):
    return {c["name"]: c for c in body["checks"]}


def test_installed_alone_is_ok_with_the_router_off(client):
    r, body = get(client)
    assert_health_v1(body, r.status_code, "metrics-engine")
    assert body["status"] == "ok" and body["version"] == __version__
    assert by_name(body)["store"]["status"] == "ok"
    assert by_name(body)["event_router"]["status"] == "off"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-type"].startswith("application/json")


def test_a_router_url_without_a_token_is_still_off(client, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", "http://router.invalid:8085")
    r, body = get(client)
    assert by_name(body)["event_router"]["status"] == "off"


@pytest.mark.parametrize("last,status,detail", [
    (None, "ok", "first pull pending"),
    ("ok", "ok", "last pull ok"),
    ("RouterUnavailable", "degraded", "last pull failed (RouterUnavailable)"),
    ("RouterAuthError", "degraded", "last pull failed (RouterAuthError)"),
])
def test_configured_router(client, monkeypatch, last, status, detail):
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", "http://router.invalid:8085")
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", STUB_TOKEN)
    monkeypatch.setitem(app_main._HEALTH, "router_last", last)
    r, body = get(client)
    assert_health_v1(body, r.status_code, "metrics-engine")
    assert by_name(body)["event_router"] == {"name": "event_router", "status": status, "detail": detail}
    assert r.status_code == 200  # an optional dependency never makes the service down


def test_a_store_error_is_down_and_503(client, monkeypatch):
    monkeypatch.setitem(app_main._HEALTH, "store_error", "OperationalError")
    r, body = get(client)
    assert_health_v1(body, r.status_code, "metrics-engine")
    assert r.status_code == 503 and body["status"] == "down"
    assert by_name(body)["store"]["detail"] == "OperationalError"


def test_an_uninitialised_store_is_down(client, monkeypatch):
    monkeypatch.setitem(app_main._HEALTH, "store_ready", False)
    r, body = get(client)
    assert r.status_code == 503 and by_name(body)["store"]["status"] == "down"


def test_public_and_the_same_for_every_caller(client):
    anon = TestClient(app)
    r1 = anon.get("/health")
    r2 = client.get("/health")
    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()


def test_older_fields_are_kept(client):
    _, body = get(client)
    assert body["service"] == "metrics-engine" and body["prds"]


def test_conformance_helper_rejects_a_leaky_detail():
    body = {"contract": "health/v1", "name": "metrics-engine", "version": "1.0.0", "status": "ok",
            "checks": [{"name": "store", "status": "ok", "detail": "/data/metrics.sqlite"}]}
    with pytest.raises(AssertionError):
        assert_health_v1(body, 200, "metrics-engine")


def test_injected_state_survives_a_background_sync(metrics_env, monkeypatch):
    """Regression for the 2026-12-17 race. A sync that finishes after the test injects
    _HEALTH must not reach /health. With the real loop in health_client this fails every
    time: the held sync returns 0 after the injection and the loop writes "ok"/None."""
    called, release = threading.Event(), threading.Event()

    def held_sync() -> int:
        called.set()
        release.wait(timeout=5)
        return 0

    monkeypatch.setattr(app_main.ingest, "sync_from_router", held_sync)
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", "http://router.invalid:8085")
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", STUB_TOKEN)
    with health_client(monkeypatch) as c:
        called.wait(timeout=1)  # the real loop would be inside the sync by now
        monkeypatch.setitem(app_main._HEALTH, "router_last", "RouterAuthError")
        monkeypatch.setitem(app_main._HEALTH, "store_error", "OperationalError")
        release.set()
        time.sleep(0.2)  # room for a finished sync to write back
        r, body = get(c)
    assert by_name(body)["store"]["detail"] == "OperationalError"
    assert by_name(body)["event_router"]["detail"] == "last pull failed (RouterAuthError)"
    assert r.status_code == 503
    assert not called.is_set(), "health_client started the real ingest loop"


def test_the_real_ingest_loop_feeds_health(metrics_env, monkeypatch):
    """End to end with the real loop: a refused pull shows as event_router degraded."""
    def refused() -> int:
        raise app_main.ingest.RouterAuthError("event-router refused the token")

    monkeypatch.setattr(app_main.ingest, "sync_from_router", refused)
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", "http://router.invalid:8085")
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", STUB_TOKEN)
    monkeypatch.setitem(app_main._HEALTH, "router_last", None)
    with TestClient(app, headers=API_HEADERS) as c:
        deadline = time.monotonic() + 5
        while True:
            r, body = get(c)
            router = by_name(body)["event_router"]
            if router["status"] != "ok" or time.monotonic() > deadline:
                break
            time.sleep(0.02)
    assert_health_v1(body, r.status_code, "metrics-engine")
    assert router == {"name": "event_router", "status": "degraded",
                      "detail": "last pull failed (RouterAuthError)"}
