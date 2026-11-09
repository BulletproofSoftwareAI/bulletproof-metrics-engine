"""POST /api/backfill/costs: signed cost backfill (see docs/backfill-endpoint.md).

BF-01..BF-11, BF-13, BF-14 and NB-03 against the real route and a real temp
SQLite metrics DB. BF-12 (shared HMAC vector) is in test_hmac_auth.py.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from conftest import API_HEADERS
from app import backfill
from app.config import Config
from app.hmac_auth import compute_signature
from app.main import app

ENV_NAME = "METRICS_BACKFILL_HMAC_SECRET"
TEST_KEY = "EXAMPLE-backfill-test-key-not-a-real-value"
URL = "/api/backfill/costs"
START = "2026-10-07T17:00:00+00:00"
END = "2026-10-07T17:32:00+00:00"


# --- helpers -----------------------------------------------------------------

def _t(hms: str) -> str:
    return f"2026-10-07T{hms}+00:00"


def _cand(cid: int, session: str, created_at: str, cost: float = 1.5,
          inp: int = 100, out: int = 50) -> dict:
    return {
        "cost_event_id": cid, "session_id": session, "created_at": created_at,
        "cost_cents": cost, "input_tokens": inp, "output_tokens": out,
    }


def _body(candidates: list[dict], start: str = START, end: str = END) -> bytes:
    return json.dumps({"window": {"start": start, "end": end}, "candidates": candidates}).encode()


def _headers(raw: bytes, ts: int | None = None, key: str = TEST_KEY) -> dict[str, str]:
    ts_s = str(int(time.time()) if ts is None else ts)
    return {
        "content-type": "application/json",
        "x-metrics-backfill-timestamp": ts_s,
        "x-metrics-backfill-signature": "sha256=" + compute_signature(key, ts_s, raw),
    }


def _post(client: TestClient, raw: bytes, **kw):
    return client.post(URL, content=raw, headers=_headers(raw, **kw))


def _seed(rows: list[tuple]) -> None:
    """rows: (event_id, correlation_id, event_type, timestamp, cost, in, out)."""
    conn = sqlite3.connect(Config.SQLITE_PATH)
    try:
        conn.executemany(
            "INSERT INTO task_events (event_id, correlation_id, session_id, event_type, timestamp,"
            " cost_cents, input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(r[0], r[1], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows],
        )
        conn.commit()
    finally:
        conn.close()


def _row(event_id: str) -> tuple:
    conn = sqlite3.connect(Config.SQLITE_PATH)
    try:
        return conn.execute(
            "SELECT cost_cents, input_tokens, output_tokens FROM task_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    finally:
        conn.close()


@pytest.fixture()
def client(metrics_env, monkeypatch):
    monkeypatch.setenv(ENV_NAME, TEST_KEY)
    with TestClient(app, headers=API_HEADERS) as c:
        yield c


# --- auth and transport ------------------------------------------------------

def test_bf01_503_when_secret_unset(metrics_env, monkeypatch):
    monkeypatch.delenv(ENV_NAME, raising=False)
    with TestClient(app, headers=API_HEADERS) as c:
        raw = _body([])
        resp = _post(c, raw)
        assert resp.status_code == 503
        assert resp.json() == {
            "detail": "backfill endpoint disabled: METRICS_BACKFILL_HMAC_SECRET not set"
        }
    monkeypatch.setenv(ENV_NAME, "")
    with TestClient(app, headers=API_HEADERS) as c:
        assert _post(c, _body([])).status_code == 503


def test_bf02_401_without_signature_headers(client):
    resp = client.post(URL, content=_body([]), headers={"content-type": "application/json"})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "invalid, missing or stale signature"}
    raw = _body([])
    only_ts = {k: v for k, v in _headers(raw).items() if k != "x-metrics-backfill-signature"}
    assert client.post(URL, content=raw, headers=only_ts).status_code == 401


def test_bf03_401_with_wrong_signature(client):
    raw = _body([])
    assert client.post(URL, content=raw, headers=_headers(raw, key="EXAMPLE-wrong-key")).status_code == 401
    # signed body differs from the body sent
    hdrs = _headers(_body([], end="2026-10-07T17:33:00+00:00"))
    assert client.post(URL, content=raw, headers=hdrs).status_code == 401


def test_bf03b_bad_signature_is_refused_before_any_write(client):
    """A request that WOULD backfill a row is refused on a bad signature and the
    row is untouched; the same body correctly signed then applies (positive control)."""
    _seed([("e-bad-sig", "s1", "task.complete", _t("17:10:00"), None, None, None)])
    raw = _body([_cand(1, "s1", _t("17:10:01"), cost=9.0, inp=90, out=45)])

    for hdrs in (
        _headers(raw, key="EXAMPLE-wrong-key"),                       # wrong key
        {**_headers(raw), "x-metrics-backfill-signature": "sha256=" + "0" * 64},  # forged digest
        _headers(raw + b" "),                                          # signed a different body
    ):
        resp = client.post(URL, content=raw, headers=hdrs)
        assert resp.status_code == 401, resp.text
        assert resp.json() == {"detail": "invalid, missing or stale signature"}
        assert _row("e-bad-sig") == (None, None, None)

    ok = _post(client, raw)
    assert ok.status_code == 200, ok.text
    assert ok.json()["updated"] == 1
    assert _row("e-bad-sig") == (9.0, 90, 45)


def test_bf04_401_for_stale_or_future_timestamp(client):
    raw = _body([])
    now = int(time.time())
    assert _post(client, raw, ts=now - 301).status_code == 401
    assert _post(client, raw, ts=now + 301).status_code == 401
    assert _post(client, raw, ts=now - 290).status_code == 200


def test_bf05_411_without_content_length(client):
    raw = _body([])
    req = client.build_request("POST", URL, content=raw, headers=_headers(raw))
    del req.headers["content-length"]
    assert "content-length" not in req.headers
    resp = client.send(req)
    assert resp.status_code == 411


def test_bf05_413_over_limit(client, monkeypatch):
    monkeypatch.setattr(Config, "BACKFILL_MAX_BODY_BYTES", 64)
    raw = _body([])
    assert len(raw) > 64
    assert _post(client, raw).status_code == 413
    # Non-digit Content-Length (including non-ASCII digits) -> 413
    for bad in ("abc", "-1", "1e3", "²"):
        req = client.build_request("POST", URL, content=b"{}", headers=_headers(b"{}"))
        req.headers["content-length"] = bad
        assert client.send(req).status_code == 413, bad
    # Header under the limit but more bytes actually read -> 413
    req = client.build_request("POST", URL, content=raw, headers=_headers(raw))
    req.headers["content-length"] = "10"
    assert client.send(req).status_code == 413


# --- validation --------------------------------------------------------------

def test_bf06_schema_violations_are_422(client):
    base = _cand(1, "s1", _t("17:10:00"))
    many = [_cand(i, "s1", _t("17:10:00")) for i in range(1, 2002)]
    cases = {
        "2001 candidates": _body(many),
        "negative tokens": _body([{**base, "input_tokens": -1}]),
        "created_at outside window": _body([{**base, "created_at": _t("17:40:00")}]),
        "duplicate cost_event_id": _body([base, {**base, "created_at": _t("17:11:00")}]),
        "100 s window": _body([], end="2026-10-07T17:01:40+00:00"),
        "naive datetime": _body([{**base, "created_at": "2026-10-07T17:10:00"}]),
        "naive window": _body([], start="2026-10-07T17:00:00"),
        "window over 6h": _body([], end="2026-10-07T23:00:01+00:00"),
        "extra field": json.dumps({"window": {"start": START, "end": END}, "candidates": [],
                                   "x": 1}).encode(),
        "nan cost": _body([{**base, "cost_cents": "NaN"}]),
        "cost_event_id 0": _body([{**base, "cost_event_id": 0}]),
        "empty session": _body([{**base, "session_id": ""}]),
    }
    for name, raw in cases.items():
        resp = _post(client, raw)
        assert resp.status_code == 422, f"{name}: {resp.status_code} {resp.text[:200]}"
        detail = resp.json()["detail"]
        assert isinstance(detail, list) and detail, name
        assert all("input" not in e and "url" not in e for e in detail), name


def test_bf06_window_bounds_inclusive(client):
    # 121 s and exactly 6 h are accepted
    assert _post(client, _body([], end="2026-10-07T17:02:01+00:00")).status_code == 200
    assert _post(client, _body([], end="2026-10-07T23:00:00+00:00")).status_code == 200
    assert _post(client, _body([], end="2026-10-07T17:02:00+00:00")).status_code == 422


def test_bf06_non_json_is_400(client):
    resp = _post(client, b"not json")
    assert resp.status_code == 400
    assert "detail" in resp.json()


# --- matching semantics ------------------------------------------------------

def test_bf07_nearest_candidate_wins_and_61s_is_no_match(client):
    _seed([
        ("e-near", "s1", "task.complete", _t("17:10:00"), None, None, None),
        ("e-far", "s2", "task.dispatch", _t("17:20:00"), None, None, None),
    ])
    raw = _body([
        _cand(11, "s1", _t("17:10:05"), cost=0.255, inp=750, out=360),   # 5 s away
        _cand(12, "s1", _t("17:09:20"), cost=9.0, inp=1, out=1),          # 40 s away
        _cand(21, "s2", _t("17:21:01")),                                  # 61 s away
    ])
    resp = _post(client, raw)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _row("e-near") == (0.255, 750, 360)
    assert _row("e-far") == (None, None, None)
    assert body["updated"] == 1
    assert body["updated_event_ids"] == ["e-near"]
    assert body["no_match_within_60s"] == 1
    assert body["task_events_considered"] == 2
    assert body["candidates_received"] == 3
    assert body["sessions"] == 2


def test_bf08_only_dispatch_complete_with_null_or_zero_cost(client):
    _seed([
        ("e-fail", "s1", "task.fail", _t("17:10:00"), None, None, None),
        ("e-costed", "s1", "task.dispatch", _t("17:10:00"), 3.0, 10, 20),
        ("e-zero", "s1", "task.complete", _t("17:10:00"), 0, None, None),
    ])
    resp = _post(client, _body([_cand(1, "s1", _t("17:10:00"), cost=2.5, inp=7, out=8)]))
    assert resp.status_code == 200
    assert _row("e-fail") == (None, None, None)
    assert _row("e-costed") == (3.0, 10, 20)
    assert _row("e-zero") == (2.5, 7, 8)
    assert resp.json()["task_events_considered"] == 1


def test_bf09_replay_is_idempotent(client):
    _seed([("e1", "s1", "task.complete", _t("17:10:00"), None, None, None)])
    raw = _body([_cand(1, "s1", _t("17:10:02"), cost=4.25, inp=40, out=20)])
    hdrs = _headers(raw)
    first = client.post(URL, content=raw, headers=hdrs)
    assert first.status_code == 200 and first.json()["updated"] == 1
    after_first = _row("e1")
    second = client.post(URL, content=raw, headers=hdrs)
    assert second.status_code == 200
    assert second.json()["updated"] == 0
    assert second.json()["updated_event_ids"] == []
    assert _row("e1") == after_first == (4.25, 40, 20)


def test_bf09_zero_cost_replay_counts_unchanged(client):
    _seed([("e0", "s1", "task.dispatch", _t("17:10:00"), None, None, None)])
    raw = _body([_cand(1, "s1", _t("17:10:00"), cost=0.0, inp=0, out=0)])
    assert _post(client, raw).json()["updated"] == 1
    assert _row("e0") == (0.0, 0, 0)
    body = _post(client, raw).json()
    assert body["updated"] == 0 and body["unchanged"] == 1


def test_bf10_window_edge_rows_untouched(client):
    _seed([
        ("e-early", "s1", "task.complete", _t("17:00:30"), None, None, None),
        ("e-late", "s1", "task.complete", _t("17:31:30"), None, None, None),
        ("e-in-from", "s1", "task.complete", _t("17:01:00"), None, None, None),
        ("e-in-through", "s1", "task.complete", _t("17:31:00"), None, None, None),
    ])
    raw = _body([
        _cand(1, "s1", _t("17:00:30")), _cand(2, "s1", _t("17:31:30")),
    ])
    body = _post(client, raw).json()
    assert _row("e-early") == (None, None, None)
    assert _row("e-late") == (None, None, None)
    assert body["outside_eligible_window"] == 2
    # interior bounds are inclusive and match within 30 s
    assert sorted(body["updated_event_ids"]) == ["e-in-from", "e-in-through"]
    assert body["eligible_from"] == "2026-10-07T17:01:00+00:00"
    assert body["eligible_through"] == "2026-10-07T17:31:00+00:00"


def test_bf11_z_and_naive_timestamps_match(client):
    _seed([
        ("e-z", "s1", "task.complete", "2026-10-07T17:10:00Z", None, None, None),
        ("e-naive", "s1", "task.dispatch", "2026-10-07T17:12:00", None, None, None),
        ("e-bad", "s1", "task.dispatch", "not-a-timestamp", None, None, None),
    ])
    raw = _body([
        _cand(1, "s1", _t("17:10:00"), cost=1.0, inp=1, out=1),
        _cand(2, "s1", _t("17:12:00"), cost=2.0, inp=2, out=2),
    ])
    body = _post(client, raw).json()
    assert _row("e-z") == (1.0, 1, 1)
    assert _row("e-naive") == (2.0, 2, 2)
    assert _row("e-bad") == (None, None, None)
    assert body["unparsable_timestamp"] == 1
    assert body["updated"] == 2


def test_bf13_tie_breaks(client):
    _seed([
        ("e-tie-time", "s1", "task.complete", _t("17:10:00"), None, None, None),
        ("e-tie-id", "s2", "task.complete", _t("17:20:00"), None, None, None),
    ])
    raw = _body([
        # equidistant (10 s) -> earlier created_at wins even with a higher id
        _cand(20, "s1", _t("17:09:50"), cost=1.0, inp=1, out=1),
        _cand(10, "s1", _t("17:10:10"), cost=2.0, inp=2, out=2),
        # same created_at -> lower cost_event_id wins
        _cand(31, "s2", _t("17:20:05"), cost=3.1, inp=31, out=31),
        _cand(30, "s2", _t("17:20:05"), cost=3.0, inp=30, out=30),
    ])
    assert _post(client, raw).status_code == 200
    assert _row("e-tie-time") == (1.0, 1, 1)
    assert _row("e-tie-id") == (3.0, 30, 30)


def test_bf14_non_ascii_signature_header_is_401(client):
    raw = _body([])
    hdrs = _headers(raw)
    hdrs["x-metrics-backfill-signature"] = "sha256=é".encode("latin-1")  # type: ignore[assignment]
    resp = client.post(URL, content=raw, headers=hdrs)
    assert resp.status_code == 401


# --- response contract, chunking, errors -------------------------------------

def test_response_shape_chunking_and_truncation(client):
    n = 501  # > 500 sessions (query chunking) and > 500 updated ids (cap)
    rows, cands = [], []
    for i in range(n):
        sec = 70 + i * 3  # 17:01:10 onward, stays inside the eligible window
        hms = f"17:{sec // 60:02d}:{sec % 60:02d}"
        rows.append((f"e{i:04d}", f"sess-{i}", "task.complete", _t(hms), None, None, None))
        cands.append(_cand(i + 1, f"sess-{i}", _t(hms), cost=0.5, inp=5, out=6))
    _seed(rows)
    resp = _post(client, _body(cands))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {
        "window", "eligible_from", "eligible_through", "candidates_received", "sessions",
        "task_events_considered", "outside_eligible_window", "unparsable_timestamp",
        "no_match_within_60s", "unchanged", "updated", "updated_event_ids",
        "updated_event_ids_truncated",
    }
    assert body["window"] == {"start": START, "end": END}
    assert body["sessions"] == n and body["task_events_considered"] == n
    assert body["updated"] == n
    assert len(body["updated_event_ids"]) == 500
    assert body["updated_event_ids_truncated"] is True
    assert _row("e0500") == (0.5, 5, 6)


def test_busy_store_returns_503_retry_after(client, monkeypatch):
    _seed([("e1", "s1", "task.complete", _t("17:10:00"), None, None, None)])
    monkeypatch.setattr(Config, "SQLITE_BUSY_TIMEOUT_SEC", 0.1)
    holder = sqlite3.connect(Config.SQLITE_PATH)
    try:
        holder.execute("BEGIN IMMEDIATE")  # real write lock held by another connection
        resp = _post(client, _body([_cand(1, "s1", _t("17:10:00"))]))
    finally:
        holder.rollback()
        holder.close()
    assert resp.status_code == 503
    assert resp.json() == {"detail": "metrics store busy"}
    assert resp.headers["retry-after"] == "5"
    assert _row("e1") == (None, None, None)


def test_apply_rolls_back_on_error(metrics_env, monkeypatch):
    _seed([
        ("e1", "s1", "task.complete", _t("17:10:00"), None, None, None),
        ("e2", "s1", "task.complete", _t("17:12:00"), None, None, None),
    ])
    req = backfill.BackfillRequest.model_validate_json(_body([
        _cand(1, "s1", _t("17:10:00")), _cand(2, "s1", _t("17:12:00")),
    ]))
    real_connect = backfill.db.connect
    calls = {"n": 0}

    class FailingSecondUpdate:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, params=()):
            if sql.lstrip().startswith("UPDATE"):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise sqlite3.OperationalError("disk I/O error")
            return self._c.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._c, name)

    monkeypatch.setattr(backfill.db, "connect", lambda: FailingSecondUpdate(real_connect()))
    with pytest.raises(sqlite3.OperationalError):
        backfill.apply_cost_candidates(req)
    assert _row("e1") == (None, None, None)  # first update rolled back
    assert _row("e2") == (None, None, None)


# --- NB-03 -------------------------------------------------------------------

def test_nb03_health_answers_during_slow_backfill(client, monkeypatch):
    started = threading.Event()
    finished = threading.Event()

    def slow_apply(req):
        started.set()
        time.sleep(3.0)
        finished.set()
        return {"updated": 0}

    monkeypatch.setattr(backfill, "apply_cost_candidates", slow_apply)
    result: dict = {}
    raw = _body([])

    def do_post() -> None:
        result["status"] = _post(client, raw).status_code

    poster = threading.Thread(target=do_post)
    poster.start()
    assert started.wait(timeout=5)
    t0 = time.monotonic()
    resp = client.get("/health")
    elapsed = time.monotonic() - t0
    assert resp.status_code == 200
    assert elapsed < 0.5, f"/health took {elapsed:.2f}s during backfill"
    assert not finished.is_set()
    poster.join(timeout=10)
    assert result["status"] == 200
