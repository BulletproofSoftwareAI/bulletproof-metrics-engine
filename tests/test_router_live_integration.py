"""End-to-end against a real event-router process (1.1.0+).

Starts event-router from its source tree on a free port above 18100 with a temp
database and a test token, posts three events through its API, then runs
metrics-engine's pull ingest against it. metrics-engine must ingest exactly
those three events, over HTTP only.

The router source is found at EVENT_ROUTER_SRC, else at a sibling checkout named
bulletproof-event-router. The test is skipped
when none is present or when it is older than the after_id API. The router runs
with that tree's .venv interpreter when it has one, else this interpreter.
"""

from __future__ import annotations

import os
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest

from app import ingest
from app.config import Config

REPO_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "EXAMPLE-live-router-token"
PORT_RANGE = (18101, 18999)  # never the service defaults 8085/8086
RUN_LIMIT_SEC = 120          # hard ceiling on the router process (coreutils timeout)


def _router_src() -> Path | None:
    candidates = []
    if os.environ.get("EVENT_ROUTER_SRC"):
        candidates.append(Path(os.environ["EVENT_ROUTER_SRC"]).expanduser())
    candidates.append(REPO_ROOT.parent / "bulletproof-event-router")
    for path in candidates:
        main = path / "app" / "main.py"
        if main.is_file() and "after_id" in main.read_text(encoding="utf-8", errors="replace"):
            return path
    return None


def _free_port_above_18100() -> int:
    ports = list(range(*PORT_RANGE))
    random.shuffle(ports)
    for port in ports[:200]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    pytest.skip("no free port in 18101-18998")


@pytest.fixture()
def live_router(tmp_path):
    src = _router_src()
    if src is None:
        pytest.skip("event-router 1.1.0+ source not found (set EVENT_ROUTER_SRC)")
    venv_py = src / ".venv" / "bin" / "python"
    python = str(venv_py) if venv_py.exists() else sys.executable
    port = _free_port_above_18100()
    events_dir = tmp_path / "router-events"
    events_dir.mkdir()
    # Since 1.4.0 the router does not start without its event list.
    shutil.copy(src / "config.example" / "taxonomy.yaml", events_dir)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("EVENT_", "PRUNE_", "DLQ_", "SQLITE_"))}
    env.update({
        "DLQ_PATH": str(events_dir / "router.sqlite"),
        "EVENTS_DIR": str(events_dir),          # only the event list, no routes
        "EVENT_ROUTER_TOKEN": TOKEN,
        "EVENT_ARCHIVE_DIR": str(events_dir / "archives"),
        "PRUNE_INITIAL_DELAY_SECONDS": "3600",  # no background prune during the test
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    cmd = [python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
           "--log-level", "warning"]
    limiter = shutil.which("timeout") or shutil.which("gtimeout")
    if limiter:
        cmd = [limiter, str(RUN_LIMIT_SEC)] + cmd
    log_path = tmp_path / "router.log"
    with open(log_path, "w") as log:
        proc = subprocess.Popen(cmd, cwd=src, env=env, stdout=log, stderr=subprocess.STDOUT)
        base = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                pytest.fail(f"event-router did not become healthy: {log_path.read_text()[-2000:]}")
            yield {"base": base, "db": events_dir / "router.sqlite"}
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def test_ingests_exactly_the_three_events_posted_to_a_real_router(live_router, tmp_path, monkeypatch):
    base = live_router["base"]
    auth = {"Authorization": f"Bearer {TOKEN}"}
    posted = [
        ("agent", "dispatch", {"agent_id": "live-agent", "session_id": "live-session"}),
        ("agent", "complete", {"agent_id": "live-agent", "session_id": "live-session"}),
        ("cost", "recorded", {"agent_id": "live-agent", "cost_cents": 3,
                              "input_tokens": 10, "output_tokens": 5}),
    ]
    correlation_ids = []
    for category, type_, payload in posted:
        cid = str(uuid.uuid4())
        correlation_ids.append(cid)
        r = httpx.post(f"{base}/events/sync", headers=auth, timeout=10, json={
            "category": category, "type": type_, "source": "metrics-engine-itest",
            "correlation_id": cid, "payload": payload,
        })
        assert r.status_code == 200, r.text
    # The router's own read API sees three rows (and refuses a reader with no token).
    assert httpx.get(f"{base}/events", params={"after_id": 0}, timeout=10).status_code == 401
    listed = httpx.get(f"{base}/events", params={"after_id": 0}, headers=auth, timeout=10).json()
    assert listed["count"] == 3

    metrics_db = tmp_path / "metrics.sqlite"
    monkeypatch.setattr(Config, "SQLITE_PATH", metrics_db)
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", base)
    monkeypatch.setattr(Config, "EVENT_ROUTER_PAGE_LIMIT", 2)  # force two pages
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", TOKEN)
    from app import db as db_module

    db_module.init()

    assert ingest.sync_from_router() == 3
    assert ingest.sync_from_router() == 0
    assert ingest.get_router_cursor() == max(e["id"] for e in listed["events"])

    conn = sqlite3.connect(metrics_db)
    try:
        rows = conn.execute(
            "SELECT correlation_id, event_type FROM task_events ORDER BY timestamp"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 3
    assert {r[0] for r in rows} == set(correlation_ids)
    assert sorted(r[1] for r in rows) == ["cost.recorded", "task.complete", "task.dispatch"]

    # A wrong token is refused by the real router and surfaces as an auth error.
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", "EXAMPLE-wrong-token")
    with pytest.raises(ingest.RouterAuthError):
        ingest.sync_from_router()


def test_malformed_payload_ids_from_a_real_router_do_not_stall_ingest(live_router, tmp_path, monkeypatch):
    """The real router accepts any JSON payload. Rows whose agent_id/session_id are
    an object, a list or an integer above int64 used to raise at bind time, roll
    back the page and leave the cursor stuck, so later events never arrived."""
    base = live_router["base"]
    auth = {"Authorization": f"Bearer {TOKEN}"}
    posted = [
        ("agent", "dispatch", {"agent_id": {"name": "x"}, "session_id": "s"}),
        ("agent", "dispatch", {"agent_id": ["a"], "session_id": {"s": 1}}),
        ("agent", "dispatch", {"agent_id": 10**30, "session_id": "s"}),
    ] + [("agent", "complete", {"agent_id": "good", "session_id": "s"}) for _ in range(3)]
    for category, type_, payload in posted:
        r = httpx.post(f"{base}/events/sync", headers=auth, timeout=10, json={
            "category": category, "type": type_, "source": "metrics-engine-itest",
            "correlation_id": str(uuid.uuid4()), "payload": payload,
        })
        assert r.status_code == 200, r.text

    metrics_db = tmp_path / "metrics.sqlite"
    monkeypatch.setattr(Config, "SQLITE_PATH", metrics_db)
    monkeypatch.setattr(Config, "EVENT_ROUTER_URL", base)
    monkeypatch.setenv("EVENT_ROUTER_TOKEN", TOKEN)
    from app import db as db_module

    db_module.init()

    assert ingest.sync_from_router() == 6
    assert ingest.get_router_cursor() == 6
    conn = sqlite3.connect(metrics_db)
    try:
        agents = sorted(str(r[0]) for r in conn.execute("SELECT agent_id FROM task_events"))
    finally:
        conn.close()
    assert agents == sorted(["None", "None", str(10**30), "good", "good", "good"])
