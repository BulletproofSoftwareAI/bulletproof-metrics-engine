"""Pull ingest reads event-router over its HTTP API, never its database file.

event-router 1.1.0+ is the single opener of its SQLite database. metrics-engine
reads the routing log with ``GET /events?after_id=<cursor>`` and the router token.
These tests run against an in-process stub router (tests/conftest.py StubRouter)
on a free port:

HI-01 pagination walks every page by after_id and keeps the cursor
HI-02 every request carries ``Authorization: Bearer <token>``
HI-03 a refused token (401) raises RouterAuthError and changes nothing; the right one works
HI-04 an unreachable or hanging router raises RouterUnavailable within the timeout
HI-05 the service stays up and backs off while the router is down
"""

from __future__ import annotations

import ast
import re
import socket
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import ingest
from app import main as app_main
from app.config import Config

from conftest import API_HEADERS, STUB_TOKEN


def _task_event_ids(metrics_db) -> set[str]:
    conn = sqlite3.connect(metrics_db)
    try:
        return {r[0] for r in conn.execute("SELECT event_id FROM task_events")}
    finally:
        conn.close()


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]  # closed again on exit: nothing listens there


# --- HI-01 pagination ---

def test_hi01_pagination_follows_after_id_and_keeps_cursor(router_stub, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_PAGE_LIMIT", 3)
    rows = [router_stub.add("agent", "dispatch", payload={"agent_id": f"a{i}"}) for i in range(7)]

    assert ingest.sync_from_router() == 7

    sent = [int(r["query"]["after_id"]) for r in router_stub.event_requests()]
    assert sent == [0, 3, 6], f"pages must be requested by after_id cursor, got {sent}"
    assert all(r["query"]["limit"] == "3" for r in router_stub.event_requests())
    assert _task_event_ids(Config.SQLITE_PATH) == {r["event_id"] for r in rows}
    assert ingest.get_router_cursor() == 7
    assert ingest.get_last_seen_event_id() == rows[-1]["event_id"]

    # Next sync resumes from the stored cursor and finds nothing new.
    router_stub.requests.clear()
    assert ingest.sync_from_router() == 0
    assert [int(r["query"]["after_id"]) for r in router_stub.event_requests()] == [7]

    # New rows after the cursor are picked up, and only those.
    extra = router_stub.add("agent", "complete")
    router_stub.requests.clear()
    assert ingest.sync_from_router() == 1
    assert [int(r["query"]["after_id"]) for r in router_stub.event_requests()] == [7]
    assert extra["event_id"] in _task_event_ids(Config.SQLITE_PATH)
    assert ingest.get_router_cursor() == 8


def test_hi01_cursor_advances_past_unmapped_rows(router_stub):
    router_stub.add("agent", "dispatch")
    router_stub.add("telemetry", "heartbeat")
    last = router_stub.add("telemetry", "heartbeat")

    assert ingest.sync_from_router() == 1
    assert ingest.get_router_cursor() == 3
    assert ingest.get_last_seen_event_id() == last["event_id"]


def test_hi01_max_pages_bounds_one_sync(router_stub, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_PAGE_LIMIT", 2)
    monkeypatch.setattr(Config, "EVENT_ROUTER_MAX_PAGES", 2)
    for _ in range(5):
        router_stub.add("agent", "dispatch")

    assert ingest.sync_from_router() == 4
    assert ingest.get_router_cursor() == 4
    assert ingest.sync_from_router() == 1
    assert ingest.get_router_cursor() == 5


def test_hi01_legacy_event_id_cursor_is_translated(router_stub):
    """A cursor written by a release that read the database (event_id only) resumes after that row."""
    rows = [router_stub.add("agent", "dispatch") for _ in range(4)]
    with sqlite3.connect(Config.SQLITE_PATH) as conn:
        conn.execute("INSERT INTO sync_state (key, value) VALUES ('last_event_id', ?)", (rows[1]["event_id"],))

    assert ingest.sync_from_router() == 2
    assert any(r["path"] == f"/events/{rows[1]['event_id']}" for r in router_stub.requests)
    assert int(router_stub.event_requests()[0]["query"]["after_id"]) == 2
    assert _task_event_ids(Config.SQLITE_PATH) == {rows[2]["event_id"], rows[3]["event_id"]}


def test_hi01_pruned_legacy_cursor_rereads_without_duplicates(router_stub):
    rows = [router_stub.add("agent", "dispatch") for _ in range(2)]
    ingest.ingest_external_task_event(rows[0]["event_id"], None, None, None, None, "task.dispatch")
    with sqlite3.connect(Config.SQLITE_PATH) as conn:
        conn.execute("INSERT INTO sync_state (key, value) VALUES ('last_event_id', 'pruned-event')")

    assert ingest.sync_from_router() == 1  # rows[0] already present, only rows[1] is new
    assert ingest.get_router_cursor() == 2


def test_hi01_rows_at_or_before_cursor_are_ignored(router_stub):
    """A router that ignored after_id (pre-1.1.0) must not move the cursor backwards."""
    for _ in range(3):
        router_stub.add("agent", "dispatch")
    assert ingest.sync_from_router() == 3
    router_stub.raw_body = (
        b'{"events": [{"id": 1, "event_id": "x1", "category": "agent", "type": "dispatch"}], "count": 1}'
    )
    assert ingest.sync_from_router() == 0
    assert ingest.get_router_cursor() == 3


# --- HI-02 auth header ---

def test_hi02_every_request_carries_the_bearer_token(router_stub, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_PAGE_LIMIT", 2)
    for _ in range(3):
        router_stub.add("cost", "recorded")
    assert ingest.sync_from_router() == 3
    assert len(router_stub.requests) >= 2
    for req in router_stub.requests:
        assert req["headers"].get("authorization") == f"Bearer {STUB_TOKEN}"


def test_hi02_token_file_is_used_when_env_token_unset(router_stub, tmp_path, monkeypatch):
    token_file = tmp_path / "router-token"
    token_file.write_text(STUB_TOKEN + "\n", encoding="utf-8")
    monkeypatch.delenv("EVENT_ROUTER_TOKEN", raising=False)
    monkeypatch.setenv("EVENT_ROUTER_TOKEN_FILE", str(token_file))
    router_stub.add("agent", "dispatch")

    assert ingest.sync_from_router() == 1
    assert router_stub.requests[0]["headers"]["authorization"] == f"Bearer {STUB_TOKEN}"


def test_hi02_no_token_configured_makes_no_request(router_stub, monkeypatch):
    monkeypatch.delenv("EVENT_ROUTER_TOKEN", raising=False)
    router_stub.add("agent", "dispatch")
    with pytest.raises(ingest.RouterAuthError):
        ingest.sync_from_router()
    assert router_stub.requests == []


def test_hi02_unreadable_token_file_is_an_auth_error(router_stub, tmp_path, monkeypatch):
    monkeypatch.delenv("EVENT_ROUTER_TOKEN", raising=False)
    monkeypatch.setenv("EVENT_ROUTER_TOKEN_FILE", str(tmp_path / "missing-token"))
    with pytest.raises(ingest.RouterAuthError):
        ingest.sync_from_router()
    assert router_stub.requests == []


# --- HI-03 401 handling ---

def test_hi03_refused_token_raises_and_changes_nothing_then_right_token_works(router_stub, monkeypatch):
    rows = [router_stub.add("agent", "dispatch") for _ in range(2)]

    monkeypatch.setenv("EVENT_ROUTER_TOKEN", "EXAMPLE-wrong-token")
    with pytest.raises(ingest.RouterAuthError) as info:
        ingest.sync_from_router()
    assert "401" in str(info.value)
    assert "EXAMPLE-wrong-token" not in str(info.value)
    assert ingest.get_router_cursor() is None
    assert _task_event_ids(Config.SQLITE_PATH) == set()

    # The same router accepts the configured token: the 401 above was the token, not the stub.
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", STUB_TOKEN)
    assert ingest.sync_from_router() == 2
    assert _task_event_ids(Config.SQLITE_PATH) == {r["event_id"] for r in rows}


def test_hi03_server_error_and_bad_json_are_unavailable(router_stub):
    router_stub.add("agent", "dispatch")
    router_stub.status_override = 500
    with pytest.raises(ingest.RouterUnavailable):
        ingest.sync_from_router()
    router_stub.status_override = None
    router_stub.raw_body = b"<html>not json</html>"
    with pytest.raises(ingest.RouterUnavailable):
        ingest.sync_from_router()
    router_stub.raw_body = b'{"rows": []}'
    with pytest.raises(ingest.RouterUnavailable):
        ingest.sync_from_router()
    assert ingest.get_router_cursor() is None


def test_hi03_partial_progress_is_kept_when_a_later_page_fails(router_stub, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_PAGE_LIMIT", 2)
    for _ in range(4):
        router_stub.add("agent", "dispatch")
    real_fetch = ingest._fetch_page
    calls = {"n": 0}

    def flaky(client, base, after_id, limit):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ingest.RouterUnavailable("simulated drop")
        return real_fetch(client, base, after_id, limit)

    monkeypatch.setattr(ingest, "_fetch_page", flaky)
    with pytest.raises(ingest.RouterUnavailable) as info:
        ingest.sync_from_router()
    assert info.value.ingested == 2
    assert ingest.get_router_cursor() == 2
    assert ingest.sync_from_router() == 2
    assert ingest.get_router_cursor() == 4


# --- HI-04 unreachable / hanging router ---

def test_hi04_unreachable_router_raises_quickly(metrics_env, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", f"http://127.0.0.1:{_closed_port()}")
    monkeypatch.setattr(Config, "EVENT_ROUTER_TIMEOUT_SEC", 2.0)
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", STUB_TOKEN)
    t0 = time.monotonic()
    with pytest.raises(ingest.RouterUnavailable) as info:
        ingest.sync_from_router()
    assert time.monotonic() - t0 < 3.0
    assert not isinstance(info.value, ingest.RouterAuthError)
    assert ingest.get_router_cursor() is None


def test_hi04_hanging_router_times_out(router_stub, monkeypatch):
    router_stub.add("agent", "dispatch")
    router_stub.delay_sec = 3.0
    monkeypatch.setattr(Config, "EVENT_ROUTER_TIMEOUT_SEC", 0.5)
    t0 = time.monotonic()
    with pytest.raises(ingest.RouterUnavailable) as info:
        ingest.sync_from_router()
    assert time.monotonic() - t0 < 2.5
    assert "timed out" in str(info.value)


def test_hi04_empty_url_turns_pull_ingest_off(metrics_env, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", "")
    monkeypatch.delenv("EVENT_ROUTER_TOKEN", raising=False)
    assert ingest.sync_from_router() == 0


# --- HI-05 service survives, loop backs off ---

def test_hi05_backoff_doubles_and_caps(monkeypatch):
    monkeypatch.setattr(Config, "AGGREGATE_INTERVAL_SEC", 60)
    monkeypatch.setattr(Config, "EVENT_ROUTER_BACKOFF_MAX_SEC", 600)
    assert [ingest.next_sync_delay(n) for n in range(6)] == [60, 120, 240, 480, 600, 600]


def test_hi05_service_stays_up_and_loop_backs_off(metrics_env, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", f"http://127.0.0.1:{_closed_port()}")
    monkeypatch.setattr(Config, "EVENT_ROUTER_TIMEOUT_SEC", 1.0)
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", STUB_TOKEN)
    seen: list[int] = []
    third = threading.Event()

    def recording_delay(failures: int) -> float:
        seen.append(failures)
        if failures >= 3:
            third.set()
        return 0.05

    monkeypatch.setattr(ingest, "next_sync_delay", recording_delay)
    with TestClient(app_main.app, headers=API_HEADERS) as client:
        assert third.wait(timeout=15), f"ingest loop stopped retrying (failure counts seen: {seen})"
        assert client.get("/health").status_code == 200
        resp = client.post("/api/sync")
        assert resp.status_code == 503
        assert "127.0.0.1" not in resp.text, "router address must not leak to callers"
    assert {1, 2, 3} <= set(seen)


def test_hi05_no_direct_database_access():
    """The router database is never opened: no file setting, no sqlite3 in the ingest path."""
    import inspect

    assert not hasattr(Config, "EVENT_ROUTER_DB")
    src = inspect.getsource(ingest)
    assert "sqlite3" not in src
    assert "immutable" not in src


# Every shipped source tree a router-DB open could hide in. runtime/ and scripts/
# do not exist today; they are listed so a future one is covered automatically.
_REPO = Path(__file__).resolve().parents[1]
_SCANNED_TREES = ("app", "runtime", "scripts")
_SQLITE_MODULES = {"sqlite3", "aiosqlite"}
# Wrappers in app/db.py that open a connection; a path argument would let a
# caller point them at a file other than Config.SQLITE_PATH.
_DB_WRAPPERS = {"connect", "transaction"}
_FORBIDDEN_TEXT = re.compile(
    r"EVENT_ROUTER_DB|immutable\s*=\s*1|mode\s*=\s*ro\b|ATTACH\s+DATABASE", re.IGNORECASE)


def _scanned_files() -> list[Path]:
    out = []
    for tree in _SCANNED_TREES:
        root = _REPO / tree
        if root.is_dir():
            out += [p for p in root.rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts]
    return sorted(out)


def _open_calls(path: Path) -> list[str]:
    """Calls in one module that could open a SQLite file other than ours."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel = path.relative_to(_REPO).as_posix()
    sqlite_aliases = set(_SQLITE_MODULES)  # import sqlite3 [as x]
    sqlite_funcs = set()                   # from sqlite3 import connect [as y]
    wrapper_aliases = {}                   # from .db import connect as our_connect
    db_modules = set()                     # from . import db / import app.db as d
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in _SQLITE_MODULES:
                    sqlite_aliases.add(a.asname or a.name.split(".")[0])
                if a.name.split(".")[-1] == "db":
                    db_modules.add(a.asname or a.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for a in node.names:
                if mod.split(".")[0] in _SQLITE_MODULES:
                    sqlite_funcs.add(a.asname or a.name)
                elif mod.split(".")[-1] == "db" and a.name in _DB_WRAPPERS:
                    wrapper_aliases[a.asname or a.name] = a.name
                elif a.name == "db":
                    db_modules.add(a.asname or a.name)

    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node

    def enclosing_function(node):
        while node in parent:
            node = parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name
        return "<module>"

    bad = []
    in_db_module = rel == "app/db.py"
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        where = f"{rel}:{node.lineno}"
        raw_sqlite = (
            (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
             and f.value.id in sqlite_aliases and f.attr == "connect")
            or (isinstance(f, ast.Name) and f.id in sqlite_funcs))
        if raw_sqlite:
            if not (in_db_module and enclosing_function(node) == "connect"):
                bad.append(f"{where} raw sqlite connect outside app/db.py:connect()")
            continue
        wrapper = (
            (isinstance(f, ast.Name) and f.id in wrapper_aliases)
            or (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                and f.value.id in db_modules and f.attr in _DB_WRAPPERS)
            or (in_db_module and isinstance(f, ast.Name) and f.id in _DB_WRAPPERS))
        if wrapper and (node.args or node.keywords):
            # app/db.py's transaction(path) forwarding its own parameter is
            # the one allowed argument.
            forwards_param = (in_db_module and len(node.args) == 1
                              and not node.keywords
                              and isinstance(node.args[0], ast.Name)
                              and node.args[0].id == "path")
            if not forwards_param:
                bad.append(f"{where} db wrapper called with an explicit database")
    return sorted(set(bad))


def test_no_module_opens_the_router_database():
    """Widened HI-05: no file under app/ (or runtime/, scripts/) names the router
    database or opens SQLite on anything but Config.SQLITE_PATH.

    - text: no EVENT_ROUTER_DB, immutable=1, mode=ro or ATTACH DATABASE anywhere;
    - code: the only raw sqlite3/aiosqlite connect is app/db.py:connect(), and
      every call to the db.connect()/transaction() wrappers passes no database.
    """
    files = _scanned_files()
    py = [p for p in files if p.suffix == ".py"]
    assert len(py) >= 10, f"scan found too few modules ({len(py)}); wrong root?"

    text_hits = []
    for p in files:
        body = p.read_bytes().decode("utf-8", errors="replace")
        for m in _FORBIDDEN_TEXT.finditer(body):
            line = body.count("\n", 0, m.start()) + 1
            text_hits.append(f"{p.relative_to(_REPO).as_posix()}:{line} {m.group(0)!r}")
    assert not text_hits, f"router-DB references: {text_hits}"

    call_hits = [hit for p in py for hit in _open_calls(p)]
    assert not call_hits, f"possible router-DB opens: {call_hits}"

    # Positive control: the scanner does see the one legitimate open.
    assert any("app/db.py" == p.relative_to(_REPO).as_posix() for p in py)
