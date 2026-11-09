"""Shared fixtures for the metrics-engine suite."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from app import db
from app.config import Config

STUB_TOKEN = "EXAMPLE-router-token"
API_TOKEN = "EXAMPLE-metrics-api-token"
API_HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}


@pytest.fixture(autouse=True)
def _api_token(monkeypatch):
    """Every test runs with the API token configured; in-process clients send
    ``API_HEADERS``. Tests of the token gate itself override the environment."""
    monkeypatch.setenv("METRICS_API_TOKEN", API_TOKEN)


@pytest.fixture(autouse=True)
def _no_real_router(monkeypatch):
    """No test reaches a real event-router by accident.

    The code default EVENT_ROUTER_URL is http://localhost:8085, where a developer
    may run a live router. Every test starts with pull ingest off and no token in
    the environment; tests that need a router opt in (``router_stub``, or the
    spawned router in test_router_live_integration.py).
    """
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", "")
    monkeypatch.delenv("EVENT_ROUTER_TOKEN", raising=False)
    monkeypatch.delenv("EVENT_ROUTER_TOKEN_FILE", raising=False)


@pytest.fixture()
def metrics_env(tmp_path, monkeypatch):
    """Point metrics-engine at a temp metrics DB with pull ingest turned off.

    An empty EVENT_ROUTER_URL makes ``ingest.sync_from_router()`` return 0 at
    once, so the background ingest loop never makes a network call.
    """
    monkeypatch.setattr(Config, "SQLITE_PATH", tmp_path / "metrics.sqlite")
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", "")
    db.init()
    return tmp_path


class StubRouter:
    """In-process stand-in for event-router 1.1.0's read API, on a free 127.0.0.1 port.

    Serves the two routes metrics-engine calls, with the router's semantics:
      GET /events?after_id=N&limit=L -> rows with id > N, ascending, at most L
      GET /events                    -> newest first (no cursor)
      GET /events/{event_id}         -> one row, or 404
    Auth mirrors the router: ``Authorization: Bearer <token>`` or ``X-Router-Token``,
    else 401. Every request is recorded in ``requests`` for assertions.
    """

    def __init__(self, token: str = STUB_TOKEN) -> None:
        self.token = token
        self.rows: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self.status_override: int | None = None
        self.raw_body: bytes | None = None
        self.delay_sec = 0.0
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # --- data ---
    def add(self, category: str, type_: str, *, payload: dict[str, Any] | None = None,
            delivery_status: tuple[str, ...] = ("ok",), correlation_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            rid = len(self.rows) + 1
            ts = (datetime(2026, 10, 1, tzinfo=timezone.utc) + timedelta(seconds=rid)).isoformat()
            row = {
                "id": rid,
                "event_id": str(uuid.uuid4()),
                "correlation_id": correlation_id or str(uuid.uuid4()),
                "category": category,
                "type": type_,
                "matched_rules": json.dumps([]),
                "consumers_targeted": json.dumps([]),
                "delivery_status": json.dumps(list(delivery_status)),
                "routing_latency_ms": 0.5,
                "timestamp": ts,
                "payload_json": json.dumps(payload) if payload else None,
            }
            self.rows.append(row)
            return row

    # --- server ---
    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "StubRouter":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # keep test output quiet
                return

            def _send(self, status: int, body: Any) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
                stub.requests.append({
                    "path": parts.path,
                    "query": query,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                })
                if stub.delay_sec:
                    threading.Event().wait(stub.delay_sec)
                header = self.headers.get("Authorization", "")
                presented = (header[7:] if header.lower().startswith("bearer ") else "") \
                    or self.headers.get("X-Router-Token", "")
                if not presented or presented != stub.token:
                    return self._send(401, {"detail": "Unauthorized"})
                if stub.status_override is not None:
                    return self._send(stub.status_override, {"detail": "stub override"})
                if stub.raw_body is not None:
                    return self._send(200, stub.raw_body)
                if parts.path == "/events":
                    limit = int(query.get("limit", "100"))
                    if not 1 <= limit <= 1000:
                        return self._send(422, {"detail": "limit out of range"})
                    with stub._lock:
                        rows = list(stub.rows)
                    if "after_id" in query:
                        after = int(query["after_id"])
                        page = [r for r in rows if r["id"] > after][:limit]
                    else:
                        page = sorted(rows, key=lambda r: r["timestamp"], reverse=True)[:limit]
                    return self._send(200, {"events": page, "count": len(page)})
                if parts.path.startswith("/events/"):
                    wanted = unquote(parts.path[len("/events/"):])
                    for r in stub.rows:
                        if r["event_id"] == wanted:
                            return self._send(200, r)
                    return self._send(404, {"detail": "event not found in routing log"})
                return self._send(404, {"detail": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    # --- assertions helpers ---
    def event_requests(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"] == "/events"]


@pytest.fixture()
def router_stub(tmp_path, monkeypatch):
    """A running StubRouter with metrics-engine pointed at it and holding its token."""
    stub = StubRouter().start()
    monkeypatch.setattr(Config, "SQLITE_PATH", tmp_path / "metrics.sqlite")
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", stub.url)
    monkeypatch.setattr(Config, "EVENT_ROUTER_TIMEOUT_SEC", 5.0)
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", STUB_TOKEN)
    monkeypatch.delenv("EVENT_ROUTER_TOKEN_FILE", raising=False)
    db.init()
    yield stub
    stub.stop()
