"""2026-11-10 security review fixes.

AT-01..AT-08  the API token gate (METRICS_API_TOKEN): every route but /health,
              the dashboard shell, /static and the HMAC-signed backfill needs
              ``Authorization: Bearer``; an unset token fails closed (503).
AT-09..AT-11  request bounds on the push route: body cap and text lengths.
TS-01..TS-05  timestamps: a non-ISO value is refused on push and pull, and a
              junk row already in the store no longer breaks the read APIs.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from conftest import API_HEADERS, API_TOKEN
from app import api_auth, ingest
from app.config import Config
from app.db import transaction
from app.main import app

PROTECTED_GETS = [
    "/api/outcomes",
    "/api/outcomes/completion_rate",
    "/api/predictions",
    "/api/predictions/cost",
    "/api/predictions/session/s1",
    "/api/predictions/demand/hourly",
    "/api/predictions/demand/weekly",
    "/api/predictions/prewarm",
    "/api/predictions/mape",
    "/api/reports",
    "/api/dashboard",
    "/api/cost-events",
    "/api/rollups",
    "/docs",
    "/openapi.json",
]
PROTECTED_POSTS = ["/api/events/ingest", "/api/sync", "/api/reports/weekly-digest"]
EVENT = {"event_id": "evt-1", "event_type": "task.dispatch"}


@pytest.fixture()
def anon(metrics_env, monkeypatch):
    """A client that sends no token."""
    monkeypatch.chdir(metrics_env)
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture()
def client(metrics_env, monkeypatch):
    monkeypatch.chdir(metrics_env)
    with TestClient(app, raise_server_exceptions=False, headers=API_HEADERS) as c:
        yield c


def _count_events() -> int:
    with transaction() as conn:
        return conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]


# --- token gate ---

def test_at01_every_protected_route_rejects_a_request_without_token(anon):
    for url in PROTECTED_GETS:
        assert anon.get(url).status_code == 401, url
    for url in PROTECTED_POSTS:
        assert anon.post(url, json=EVENT).status_code == 401, url
    assert _count_events() == 0
    assert anon.get("/api/outcomes").headers["www-authenticate"] == "Bearer"


def test_at02_wrong_or_malformed_token_is_rejected(anon):
    for header in (
        "Bearer wrong",
        f"Bearer {API_TOKEN}x",
        f"Bearer {API_TOKEN[:-1]}",
        f"Basic {API_TOKEN}",
        API_TOKEN,
        "Bearer ",
        "",
    ):
        resp = anon.get("/api/dashboard", headers={"Authorization": header})
        assert resp.status_code == 401, repr(header)


def test_at03_token_in_query_string_is_not_accepted(anon):
    assert anon.get(f"/api/dashboard?token={API_TOKEN}").status_code == 401


def test_at04_unset_token_fails_closed(anon, monkeypatch):
    monkeypatch.delenv("METRICS_API_TOKEN")
    for url in PROTECTED_GETS:
        assert anon.get(url, headers=API_HEADERS).status_code == 503, url
    for url in PROTECTED_POSTS:
        assert anon.post(url, json=EVENT, headers=API_HEADERS).status_code == 503, url
    assert _count_events() == 0


def test_at05_empty_token_fails_closed_even_for_an_empty_bearer(anon, monkeypatch):
    monkeypatch.setenv("METRICS_API_TOKEN", "")
    assert anon.get("/api/dashboard", headers={"Authorization": "Bearer "}).status_code == 503
    assert anon.get("/api/dashboard").status_code == 503


def test_at06_correct_token_is_accepted(client):
    for url in PROTECTED_GETS:
        assert client.get(url).status_code == 200, url
    assert client.post("/api/events/ingest", json=EVENT).status_code == 202
    assert _count_events() == 1


def test_at07_open_routes_need_no_token_and_carry_no_data(anon, monkeypatch):
    monkeypatch.delenv("METRICS_API_TOKEN")
    assert anon.get("/health").status_code == 200
    page = anon.get("/")
    assert page.status_code == 200
    assert API_TOKEN not in page.text
    # The signed backfill route keeps its own gate (off until its secret is set).
    resp = anon.post("/api/backfill/costs", content=b"{}", headers={"content-type": "application/json"})
    assert resp.status_code == 503


def test_at08_verify_bearer_never_raises_and_only_matches_the_token():
    assert api_auth.verify_bearer(f"Bearer {API_TOKEN}", API_TOKEN) is True
    assert api_auth.verify_bearer(f"bearer {API_TOKEN}", API_TOKEN) is True
    for header in (None, 5, b"Bearer x", "", "Bearer", "Bearer  ", f"Bearer {API_TOKEN} x", "Bearer é"):
        assert api_auth.verify_bearer(header, API_TOKEN) is False, repr(header)
    assert api_auth.verify_bearer("Bearer ", "") is False
    assert api_auth.verify_bearer(f"Bearer {API_TOKEN}", "") is False
    assert not api_auth.is_open_path("/api/backfill/costs/")
    assert not api_auth.is_open_path("/healthz")
    assert not api_auth.is_open_path("/static")


# --- request bounds ---

def test_at09_oversized_body_is_refused_before_it_is_stored(client, monkeypatch):
    monkeypatch.setattr(Config, "API_MAX_BODY_BYTES", 512)
    big = dict(EVENT, payload={"blob": "x" * 2048})
    assert client.post("/api/events/ingest", json=big).status_code == 413
    assert client.post("/api/reports/weekly-digest", content=b"x" * 2048).status_code == 413
    assert _count_events() == 0
    assert client.post("/api/events/ingest", json=EVENT).status_code == 202


def test_at10_body_without_content_length_is_refused(client):
    def chunks():
        yield b'{"event_id": "evt-chunked", '
        yield b'"event_type": "task.dispatch"}'

    resp = client.post("/api/events/ingest", content=chunks(), headers={"content-type": "application/json"})
    assert resp.status_code == 411
    assert _count_events() == 0


def test_at11_text_fields_are_length_bounded(client):
    too_long = "x" * (ingest.MAX_TEXT_LEN + 1)
    for field in ("event_id", "correlation_id", "session_id", "agent_id", "tier", "event_type"):
        resp = client.post("/api/events/ingest", json=dict(EVENT, **{field: too_long}))
        assert resp.status_code == 422, field
    assert client.post("/api/events/ingest", json=dict(EVENT, event_id="")).status_code == 422
    assert _count_events() == 0
    ok = dict(EVENT, agent_id="x" * ingest.MAX_TEXT_LEN)
    assert client.post("/api/events/ingest", json=ok).status_code == 202


# --- timestamps ---

@pytest.mark.parametrize("junk", ["zzz", "", "yesterday", "2026-13-45T00:00:00Z", "1762732800", "x" * 65])
def test_ts01_push_rejects_a_timestamp_that_is_not_iso8601(client, junk):
    resp = client.post("/api/events/ingest", json=dict(EVENT, timestamp=junk))
    # "" is falsy in the handler's default path only after validation; it must not reach it.
    assert resp.status_code == 422, junk
    assert junk not in resp.text or junk == ""
    assert _count_events() == 0


def test_ts02_push_stores_valid_timestamps_as_utc_iso8601(client):
    cases = {
        "a": ("2026-11-09T12:00:00+00:00", "2026-11-09T12:00:00+00:00"),
        "b": ("2026-11-09T12:00:00Z", "2026-11-09T12:00:00+00:00"),
        "c": ("2026-11-09T14:00:00+02:00", "2026-11-09T12:00:00+00:00"),
        "d": ("2026-11-09T12:00:00", "2026-11-09T12:00:00+00:00"),
    }
    for event_id, (sent, _) in cases.items():
        resp = client.post("/api/events/ingest", json=dict(EVENT, event_id=event_id, timestamp=sent))
        assert resp.status_code == 202, sent
    with transaction() as conn:
        stored = dict(conn.execute("SELECT event_id, timestamp FROM task_events").fetchall())
    assert stored == {event_id: want for event_id, (_, want) in cases.items()}
    # No timestamp at all still means "now".
    assert client.post("/api/events/ingest", json=dict(EVENT, event_id="e")).status_code == 202


def test_ts03_pull_path_skips_a_row_with_a_junk_timestamp(metrics_env, capsys):
    def row(row_id: int, timestamp: str) -> dict:
        return {"id": row_id, "event_id": f"r-{row_id}", "category": "task", "type": "dispatch",
                "timestamp": timestamp, "payload": {}}

    mapped = next(k for k, v in ingest.EVENT_TYPE_MAP.items() if v)
    category, _, type_ = mapped.partition(".")
    rows = [dict(row(1, "zzz"), category=category, type=type_),
            dict(row(2, "2026-11-09T12:00:00+00:00"), category=category, type=type_)]
    assert ingest._store_page(rows, []) == 1
    with transaction() as conn:
        assert [r[0] for r in conn.execute("SELECT event_id FROM task_events")] == ["r-2"]
    assert "skipped router row id=1: timestamp is not an ISO-8601 date-time" in capsys.readouterr().out


def test_ts04_parse_timestamp():
    assert ingest.parse_timestamp("2026-11-09T12:00:00Z").isoformat() == "2026-11-09T12:00:00+00:00"
    for bad in (None, 5, "", "zzz", "2026-11-09T25:00:00", "x" * 65, "0001-01-01T00:00:00+23:59"):
        assert ingest.parse_timestamp(bad) is None, repr(bad)


def test_ts05_a_junk_row_already_stored_no_longer_breaks_the_read_apis(client):
    """Before the fix one such row made these routes answer 500 until the
    database was edited by hand (retention never removes it)."""
    with transaction() as conn:
        conn.execute(
            "INSERT INTO task_events (event_id, event_type, timestamp, rework_count, payload_json) "
            "VALUES ('junk', 'task.dispatch', 'zzz', 0, '{}')"
        )
    assert client.post("/api/events/ingest", json=dict(EVENT, timestamp="2026-11-09T12:00:00Z")).status_code == 202
    for url in ("/api/predictions/demand/hourly", "/api/predictions/demand/weekly",
                "/api/predictions", "/api/dashboard"):
        assert client.get(url).status_code == 200, url
    assert client.post("/api/reports/weekly-digest").status_code == 200
    hourly = client.get("/api/predictions/demand/hourly").json()["series"]
    assert [p["hour"] for p in hourly] == list(range(24))
    weekly = client.get("/api/predictions/demand/weekly").json()["series"]
    assert [p["dow"] for p in weekly] == list(range(7))
