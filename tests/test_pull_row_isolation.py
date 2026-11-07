"""Regressions for the pull path's text fields and row isolation (metrics-engine 1.2.3).

Router payloads are free-form JSON (event-router accepts any ``payload`` dict),
and 1.2.2 bounded only the numbers. A router row whose payload ``agent_id`` or
``session_id`` was an object, a list or an integer above int64 raised at bind
time inside ``_store_page``; the page's transaction rolled back, the cursor was
not written, and every later sync failed on the same row, so no event behind it
was ever ingested while ``/health`` still said ok.

Now:
1. ``agent_id``, ``session_id`` and ``correlation_id`` are bound only as strings
   of at most ``MAX_TEXT_LEN`` characters (an integer is kept as its decimal
   text); anything else is stored as NULL and the event is kept.
2. A row whose ``event_id`` or ``timestamp`` is unusable is skipped, logged and
   counted in ``sync_state`` (``skipped_rows``); the page and the cursor go on.
3. Each row is inserted inside its own SAVEPOINT, so any other per-row insert
   error skips that row only. Database-level errors (locked, I/O) still roll
   the whole page back so it is retried, and the page stays one transaction.

1.2.4 (section 4): a row dropped before storage (an ``event_id`` that is not a
non-empty string, or no usable integer ``id``) is logged and counted too, and the
cursor advances past a page even when nothing on it was storable.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone

import pytest

from app import ingest
from app.config import Config

LONG = "a" * 100_000
# Mirrors app.ingest (asserted below), kept literal so this module also runs against
# releases that predate the constants.
MAX_TEXT_LEN = 256
SKIPPED_KEY = "skipped_rows"


def test_constants_match_ingest():
    assert (ingest.MAX_TEXT_LEN, ingest.SKIPPED_KEY) == (MAX_TEXT_LEN, SKIPPED_KEY)


def _router_row(rid: int, payload, **over) -> dict:
    row = {"id": rid, "event_id": f"r{rid}", "category": "cost", "type": "recorded",
           "correlation_id": f"c{rid}", "timestamp": datetime.now(timezone.utc).isoformat(),
           "routing_latency_ms": 1, "delivery_status": '["ok"]',
           "payload_json": json.dumps(payload)}
    row.update(over)
    return row


def _good(rid: int) -> dict:
    return _router_row(rid, {"cost_cents": 2, "input_tokens": 10, "output_tokens": 5, "agent_id": "ok"})


def _query(sql: str, *args):
    with closing(sqlite3.connect(Config.SQLITE_PATH)) as conn:
        return conn.execute(sql, args).fetchall()


def _cursor():
    rows = _query("SELECT value FROM sync_state WHERE key = ?", ingest.CURSOR_KEY)
    return rows[0][0] if rows else None


def _skipped():
    rows = _query("SELECT value FROM sync_state WHERE key = ?", SKIPPED_KEY)
    return int(rows[0][0]) if rows else 0


def _ids(event_id: str):
    rows = _query("SELECT correlation_id, session_id, agent_id FROM task_events WHERE event_id = ?", event_id)
    return rows[0] if rows else None


# --- 1. bad id fields: stored as NULL, the page and the cursor go on ---------------

# (payload, expected (session_id, agent_id) of the bad row). session_id falls back
# to the row's correlation_id ("c1") when the payload's is unusable.
BAD_ID_PAYLOADS = [
    ({"agent_id": {"nested": 1}}, ("c1", None)),
    ({"agent_id": ["a", "b"]}, ("c1", None)),
    ({"session_id": {"s": 1}}, ("c1", None)),
    ({"session_id": ["x"]}, ("c1", None)),
    ({"agent_id": 10**30}, ("c1", str(10**30))),
    ({"session_id": 10**30}, (str(10**30), None)),
    ({"agent_id": LONG}, ("c1", None)),
    ({"session_id": LONG}, ("c1", None)),
    ({"agent_id": True}, ("c1", None)),
    ({"session_id": False}, ("c1", None)),
    ({"agent_id": 1.5}, ("c1", None)),
    ({"session_id": 2.5e300}, ("c1", None)),
    ({"agent_id": "\ud800"}, ("c1", None)),  # lone surrogate: not encodable as UTF-8
    ({"cost_cents": 10**400}, ("c1", None)),
    ({"input_tokens": -(10**30)}, ("c1", None)),
]


@pytest.mark.parametrize("payload,expected", BAD_ID_PAYLOADS,
                         ids=[str(i) for i in range(len(BAD_ID_PAYLOADS))])
def test_pull_bad_payload_types_do_not_abort_page(metrics_env, payload, expected):
    stored = ingest._store_page([_router_row(1, payload), _good(2)])
    assert stored == 2
    assert _cursor() == "2"
    assert _ids("r1")[1:] == expected
    assert _ids("r2") == ("c2", "c2", "ok")
    assert _skipped() == 0


def test_pull_keeps_valid_ids(metrics_env):
    ingest._store_page([_router_row(1, {"agent_id": "agent-7", "session_id": "s-9"}),
                        _router_row(2, {"agent_id": 42}),
                        _router_row(3, {"agent_id": "x" * MAX_TEXT_LEN})])
    assert _ids("r1") == ("c1", "s-9", "agent-7")
    assert _ids("r2") == ("c2", "c2", "42")
    assert _ids("r3")[2] == "x" * MAX_TEXT_LEN


def test_pull_text_cap_is_inclusive(metrics_env):
    ingest._store_page([_router_row(1, {"agent_id": "x" * (MAX_TEXT_LEN + 1)})])
    assert _ids("r1")[2] is None


@pytest.mark.parametrize("bad", [{"c": 1}, ["c"], 10**30, LONG, True, 1.5, "\udfff"])
def test_pull_bad_correlation_id_is_null(metrics_env, bad):
    expected = str(10**30) if bad == 10**30 and not isinstance(bad, bool) else None
    assert ingest._store_page([_router_row(1, {}, correlation_id=bad), _good(2)]) == 2
    assert _ids("r1") == (expected, expected, None)
    assert _cursor() == "2"


# --- 2. unusable event_id / timestamp: skipped, logged, counted --------------------

@pytest.mark.parametrize(
    "over",
    [
        {"timestamp": {"t": 1}},
        {"timestamp": ["2026-10-01"]},
        {"timestamp": 10**30},
        {"timestamp": None},
        {"timestamp": "2026-10-01T00:00:00+00:00" + "x" * 1000},
        {"timestamp": True},
        {"event_id": "e" * (MAX_TEXT_LEN + 1)},
        {"event_id": "bad-\ud800"},
    ],
    ids=["ts-dict", "ts-list", "ts-bigint", "ts-none", "ts-long", "ts-bool", "eid-long", "eid-surrogate"],
)
def test_pull_unusable_row_is_skipped_and_counted(metrics_env, capsys, over):
    assert ingest._store_page([_router_row(1, {}, **over), _good(2)]) == 1
    assert _query("SELECT COUNT(*) FROM task_events")[0][0] == 1
    assert _ids("r2") is not None
    assert _cursor() == "2"
    assert _skipped() == 1
    assert "[ingest] skipped router row id=1" in capsys.readouterr().out


def test_pull_skip_counter_accumulates(metrics_env):
    ingest._store_page([_router_row(1, {}, timestamp=None), _good(2)])
    ingest._store_page([_router_row(3, {}, timestamp={"t": 1}), _router_row(4, {}, timestamp=[]), _good(5)])
    assert _skipped() == 3
    assert _cursor() == "5"


def test_pull_last_row_bad_still_advances_cursor(metrics_env):
    assert ingest._store_page([_good(1), _router_row(2, {}, event_id="bad-\ud800")]) == 1
    assert _cursor() == "2"


# --- 3. per-row isolation and page atomicity --------------------------------------

def test_pull_row_insert_error_skips_only_that_row(metrics_env, monkeypatch):
    real = ingest._row_values

    def flaky(row, mapped_type):
        if row["id"] == 1:
            raise sqlite3.DataError("string or blob too big")
        return real(row, mapped_type)

    monkeypatch.setattr(ingest, "_row_values", flaky)
    assert ingest._store_page([_good(1), _good(2)]) == 1
    assert _ids("r1") is None and _ids("r2") is not None
    assert _cursor() == "2"
    assert _skipped() == 1


def test_pull_database_error_in_a_row_is_not_skipped(metrics_env, monkeypatch):
    real = ingest._row_values

    def locked(row, mapped_type):
        if row["id"] == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(row, mapped_type)

    monkeypatch.setattr(ingest, "_row_values", locked)
    with pytest.raises(sqlite3.OperationalError):
        ingest._store_page([_good(1), _good(2), _good(3)])
    # A transient database error is retried with the page, never counted as a bad row.
    assert _query("SELECT COUNT(*) FROM task_events")[0][0] == 0
    assert _cursor() is None and _skipped() == 0


def test_pull_database_error_rolls_back_the_whole_page(metrics_env, monkeypatch):
    def locked(conn, router_id, event_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ingest, "_write_cursor", locked)
    with pytest.raises(sqlite3.OperationalError):
        ingest._store_page([_good(1), _good(2)])
    # The rows and the cursor commit together or not at all: the per-row
    # savepoints must not commit rows on their own.
    assert _query("SELECT COUNT(*) FROM task_events")[0][0] == 0
    assert _cursor() is None


def test_pull_sync_end_to_end_cursor_not_stalled(router_stub):
    router_stub.add("agent", "dispatch", payload={"agent_id": {"nested": True}})
    router_stub.add("agent", "dispatch", payload={"session_id": ["x"], "agent_id": "a" * 5000})
    tail = [router_stub.add("agent", "complete", payload={"agent_id": "ok"}) for _ in range(3)]
    ingest.sync_from_router()  # must not raise
    ids = {r[0] for r in _query("SELECT event_id FROM task_events")}
    assert {t["event_id"] for t in tail} <= ids
    assert len(ids) == 5
    assert _cursor() == "5"


# --- 4. rows dropped before storage: logged, counted, cursor still advances (1.2.4) ---
#
# 1.2.3 dropped a router row whose event_id was not a non-empty string (a number,
# "", null, a list, an object) in _fetch_page, before the skip/log/count logic ran:
# no log line, no skipped_rows count, and a page made only of such rows left
# ``rows`` empty, so the sync loop stopped without writing the cursor and every
# later sync re-read the same page. Rows without a usable integer id were dropped
# the same silent way.

BAD_EVENT_IDS = [12345, "", None, [], {}, True]
BAD_EVENT_ID_NAMES = ["int", "empty", "null", "list", "object", "bool"]


def _skip_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("[ingest] skipped router row id=")]


@pytest.mark.parametrize("bad", BAD_EVENT_IDS, ids=BAD_EVENT_ID_NAMES)
def test_pull_page_of_bad_event_ids_advances_cursor_and_counts(router_stub, monkeypatch, capsys, bad):
    monkeypatch.setattr(Config, "EVENT_ROUTER_PAGE_LIMIT", 2)
    for _ in range(2):
        router_stub.add("agent", "dispatch")["event_id"] = bad
    tail = [router_stub.add("agent", "complete") for _ in range(2)]
    ingest.sync_from_router()
    ids = {r[0] for r in _query("SELECT event_id FROM task_events")}
    assert ids == {t["event_id"] for t in tail}
    assert _cursor() == "4"
    assert _skipped() == 2
    lines = _skip_lines(capsys.readouterr().out)
    assert [line.split(":")[0] for line in lines] == [
        "[ingest] skipped router row id=1", "[ingest] skipped router row id=2"]


def test_pull_page_made_only_of_bad_event_ids_does_not_stall(router_stub, monkeypatch):
    monkeypatch.setattr(Config, "EVENT_ROUTER_PAGE_LIMIT", 2)
    for bad in (7, ""):
        router_stub.add("agent", "dispatch")["event_id"] = bad
    assert ingest.sync_from_router() == 0
    assert _cursor() == "2"
    assert _skipped() == 2
    # The next sync starts after the bad page and reads what arrives behind it.
    late = [router_stub.add("agent", "complete") for _ in range(2)]
    assert ingest.sync_from_router() == 2
    assert {r[0] for r in _query("SELECT event_id FROM task_events")} == {t["event_id"] for t in late}
    assert _cursor() == "4"
    assert _skipped() == 2


def test_pull_mixed_page_stores_good_rows_and_counts_bad_ones(router_stub, capsys):
    good = []
    for bad in BAD_EVENT_IDS:
        good.append(router_stub.add("agent", "dispatch"))
        router_stub.add("agent", "dispatch")["event_id"] = bad
    router_stub.add("agent", "dispatch", payload={"agent_id": "x"})["timestamp"] = None
    good.append(router_stub.add("cost", "recorded"))
    assert ingest.sync_from_router() == len(good)
    assert {r[0] for r in _query("SELECT event_id FROM task_events")} == {g["event_id"] for g in good}
    assert _skipped() == len(BAD_EVENT_IDS) + 1
    assert _cursor() == str(len(router_stub.rows))
    assert len(_skip_lines(capsys.readouterr().out)) == len(BAD_EVENT_IDS) + 1


def test_pull_unmapped_row_with_bad_event_id_is_counted(router_stub):
    router_stub.add("system", "heartbeat")["event_id"] = 99
    router_stub.add("agent", "dispatch")
    assert ingest.sync_from_router() == 1
    assert _skipped() == 1
    assert _cursor() == "2"


def _raw_page(router_stub, events) -> None:
    router_stub.raw_body = json.dumps({"events": events, "count": len(events)}).encode()


def _wire_row(rid, event_id) -> dict:
    return {"id": rid, "event_id": event_id, "category": "agent", "type": "dispatch",
            "timestamp": "2026-10-01T00:00:00+00:00", "payload_json": None}


BAD_ROUTER_IDS = ["7", True, False, 1.5, None, [3], {"id": 3}, 0, -4, 2**63]


def test_pull_rows_without_usable_id_are_logged_and_counted(router_stub, capsys):
    events = [_wire_row(1, "good-1")]
    events += [_wire_row(rid, f"bad-{i}") for i, rid in enumerate(BAD_ROUTER_IDS)]
    events += [{"event_id": "no-id-key", "category": "agent", "type": "dispatch"},
               "not an object", 42, _wire_row(3, "good-3")]
    _raw_page(router_stub, events)
    assert ingest.sync_from_router() == 2
    assert {r[0] for r in _query("SELECT event_id FROM task_events")} == {"good-1", "good-3"}
    # The cursor moves to the highest usable id only: never to 2**63, 7 or 3 from a list.
    assert _cursor() == "3"
    dropped = len(BAD_ROUTER_IDS) + 3
    assert _skipped() == dropped
    lines = _skip_lines(capsys.readouterr().out)
    assert len(lines) == dropped
    assert all(line.startswith("[ingest] skipped router row id=?: ") for line in lines)


def test_pull_page_without_any_usable_id_counts_and_keeps_cursor(router_stub, capsys):
    for _ in range(3):
        router_stub.add("agent", "dispatch")
    assert ingest.sync_from_router() == 3
    _raw_page(router_stub, [_wire_row("9", "a"), _wire_row(None, "b"), [1]])
    assert ingest.sync_from_router() == 0  # must not raise
    assert _cursor() == "3"  # nothing usable to advance to, and never backwards
    assert _skipped() == 3
    assert len(_skip_lines(capsys.readouterr().out)) == 3


def test_pull_replayed_rows_at_or_before_cursor_are_not_counted(router_stub):
    for _ in range(3):
        router_stub.add("agent", "dispatch")
    assert ingest.sync_from_router() == 3
    # A router that ignores after_id resends rows this engine already examined.
    _raw_page(router_stub, [_wire_row(1, "x1"), _wire_row(3, "x3"), _wire_row(4, 77)])
    assert ingest.sync_from_router() == 0
    assert _cursor() == "4"
    assert _skipped() == 1  # only row 4, whose event_id is unusable


def test_pull_database_error_counts_nothing_for_dropped_rows(metrics_env, monkeypatch, capsys):
    def locked(conn, router_id, event_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ingest, "_write_cursor", locked)
    with pytest.raises(sqlite3.OperationalError):
        ingest._store_page([_good(1), _router_row(2, {}, event_id=5), _good(3)],
                           [("?", "id is not an integer (got str)")])
    assert _query("SELECT COUNT(*) FROM task_events")[0][0] == 0
    assert _cursor() is None and _skipped() == 0
    # Nothing was counted, so nothing is reported as skipped either.
    assert _skip_lines(capsys.readouterr().out) == []


def test_pull_failed_commit_logs_no_skips(metrics_env, monkeypatch, capsys):
    real = ingest.transaction

    @contextmanager
    def commit_fails(path=None):
        with real(path) as conn:
            yield conn
            raise sqlite3.OperationalError("disk I/O error")  # in place of COMMIT

    monkeypatch.setattr(ingest, "transaction", commit_fails)
    with pytest.raises(sqlite3.OperationalError):
        ingest._store_page([_router_row(1, {}, event_id=5), _good(2)], [("?", "no usable id")])
    assert _cursor() is None and _skipped() == 0
    # Log lines are printed only for rows that were actually counted.
    assert _skip_lines(capsys.readouterr().out) == []


def test_pull_database_error_on_a_bad_page_is_retried_not_counted(router_stub, monkeypatch):
    for bad in (7, ""):
        router_stub.add("agent", "dispatch")["event_id"] = bad
    router_stub.add("agent", "dispatch")
    real = ingest._write_cursor
    calls = {"n": 0}

    def locked_once(conn, router_id, event_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(conn, router_id, event_id)

    monkeypatch.setattr(ingest, "_write_cursor", locked_once)
    with pytest.raises(sqlite3.OperationalError):
        ingest.sync_from_router()
    assert _cursor() is None and _skipped() == 0
    assert ingest.sync_from_router() == 1
    assert _cursor() == "3" and _skipped() == 2


# --- 5. integers too long to convert to text ---------------------------------------

def test_text_int_beyond_str_digit_limit_is_null():
    assert ingest._text(10**5000) is None
    assert ingest._text(-(10**5000)) is None


def test_pull_huge_int_id_field_is_stored_as_null_not_skipped(metrics_env):
    huge = 10**5000  # str() refuses it (Python's int-to-str digit limit)
    row = _router_row(1, {}, correlation_id=huge)
    row["payload_json"] = {"agent_id": huge, "session_id": huge}  # already-decoded payload
    assert ingest._store_page([row, _good(2)]) == 2
    assert _ids("r1") == (None, None, None)
    assert _skipped() == 0
    assert _cursor() == "2"
