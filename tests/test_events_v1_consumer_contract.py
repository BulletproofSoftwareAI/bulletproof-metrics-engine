"""Consumer contract: what metrics-engine reads from event-router follows events/v1.

metrics-engine consumes event-router's routing-log read API (``GET /events?after_id=``
and ``GET /events/{event_id}``). event-router publishes that API as the events/v1
contract: ``contracts/events-v1.schema.json`` in bulletproof-event-router, also served
at ``GET /contracts/events/v1``. This suite validates what metrics-engine consumes
against a vendored copy of that file, ``tests/contracts/events-v1.schema.json``, pinned
by sha256, so a change on either side is caught:

- the vendored copy must match the pin (an edit here is deliberate, never accidental);
- when the router source is available (EVENT_ROUTER_SRC, or a sibling checkout named
  bulletproof-event-router), its published file must match the pin too;
- the stub router the rest of this suite ingests from must answer per the contract;
- every routing-log field ingest reads must be one the contract requires;
- a page that follows the contract is ingested in full, and rows the contract refuses
  are skipped without stalling the cursor.

To adopt a new revision of the contract: copy the router's file over the vendored one,
update EVENTS_V1_SHA256, and re-run this suite.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from app import ingest
from app.config import Config

from conftest import STUB_TOKEN

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDORED = Path(__file__).resolve().parent / "contracts" / "events-v1.schema.json"
EVENTS_V1_SHA256 = "8ddd2cb337d53ee2822d6734723ed58522f52d021e3b8287a09523bda4142134"
SCHEMA_ID = "urn:bulletproof:contract:events:v1"

SCHEMA: dict[str, Any] = json.loads(VENDORED.read_text(encoding="utf-8"))
REGISTRY = Registry().with_resource(SCHEMA_ID, Resource.from_contents(SCHEMA)).crawl()
AUTH = {"Authorization": f"Bearer {STUB_TOKEN}"}


def errors(definition: str, instance: Any) -> list[str]:
    validator = Draft202012Validator(
        {"$ref": f"{SCHEMA_ID}#/$defs/{definition}"},
        registry=REGISTRY,
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )
    return [e.message for e in validator.iter_errors(instance)]


def assert_valid(definition: str, instance: Any) -> None:
    found = errors(definition, instance)
    assert not found, f"{definition} violates events/v1: {found}"


def _router_src() -> Path | None:
    """The event-router source to compare with: EVENT_ROUTER_SRC, else a sibling checkout.

    An explicit EVENT_ROUTER_SRC without the contract file is a failure, not a skip: the
    scheduled drift workflow sets it, and a router that stopped publishing the file (or
    moved it) must not pass as "no drift".
    """
    explicit = os.environ.get("EVENT_ROUTER_SRC", "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not (path / "contracts" / "events-v1.schema.json").is_file():
            pytest.fail(f"EVENT_ROUTER_SRC={path} has no contracts/events-v1.schema.json: "
                        "event-router no longer publishes events/v1 there")
        return path
    sibling = REPO_ROOT.parent / "bulletproof-event-router"
    if (sibling / "contracts" / "events-v1.schema.json").is_file():
        return sibling
    return None


# --- The vendored copy ---

def test_vendored_contract_matches_the_pin():
    digest = hashlib.sha256(VENDORED.read_bytes()).hexdigest()
    assert digest == EVENTS_V1_SHA256, (
        f"tests/contracts/events-v1.schema.json has sha256 {digest}, pinned {EVENTS_V1_SHA256}. "
        "Vendor the router's file unchanged and update the pin together."
    )
    Draft202012Validator.check_schema(SCHEMA)
    assert SCHEMA["$id"] == SCHEMA_ID


def test_router_publishes_the_contract_this_consumer_pinned():
    src = _router_src()
    if src is None:
        pytest.skip("event-router source with contracts/ not found (set EVENT_ROUTER_SRC)")
    published = (src / "contracts" / "events-v1.schema.json").read_bytes()
    digest = hashlib.sha256(published).hexdigest()
    assert digest == EVENTS_V1_SHA256, (
        f"event-router at {src} publishes events/v1 with sha256 {digest}; metrics-engine pinned "
        f"{EVENTS_V1_SHA256}. The contract drifted: re-vendor it and re-run this suite."
    )


# --- The stub router models the real contract ---

def _fill(stub) -> list[dict[str, Any]]:
    return [
        stub.add("agent", "dispatch", payload={"agent_id": "a1", "session_id": "s1"}),
        stub.add("agent", "complete", delivery_status=("ok", "fail:HTTP 500")),
        stub.add("cost", "recorded", payload={"cost_cents": 3, "input_tokens": 10, "output_tokens": 5}),
        stub.add("telemetry", "heartbeat"),  # not mapped by metrics-engine; still a valid row
    ]


def test_stub_router_answers_per_events_v1(router_stub):
    rows = _fill(router_stub)
    with httpx.Client(base_url=router_stub.url, headers=AUTH, timeout=5) as client:
        page = client.get("/events", params={"after_id": 0, "limit": 100}).json()
        assert_valid("pull_response", page)
        assert page["count"] == len(page["events"]) == len(rows)

        newest_first = client.get("/events").json()
        assert_valid("pull_response", newest_first)

        for row in rows:
            single = client.get(f"/events/{row['event_id']}").json()
            assert_valid("routing_log_row", single)


# --- ingest reads only what the contract promises ---

# Functions in app/ingest.py that handle router documents, and which names in them hold
# a routing-log row or a pull response.
ROUTER_FUNCTIONS = ("_router_id", "_no_id_reason", "_fetch_page", "_resolve_cursor",
                    "_row_values", "_store_page", "sync_from_router")
ROW_NAMES = {"row", "entry", "ev"}
ROW_LIST_NAMES = {"rows"}
PAGE_NAMES = {"data"}


def _document_kind(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        if node.id in ROW_NAMES:
            return "routing_log_row"
        if node.id in PAGE_NAMES:
            return "pull_response"
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in ROW_LIST_NAMES:
        return "routing_log_row"
    return None


def _fields_read_by_ingest() -> dict[str, set[str]]:
    tree = ast.parse((REPO_ROOT / "app" / "ingest.py").read_text(encoding="utf-8"))
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    missing = [name for name in ROUTER_FUNCTIONS if name not in functions]
    assert not missing, f"app/ingest.py no longer defines {missing}; update ROUTER_FUNCTIONS"
    found: dict[str, set[str]] = {"routing_log_row": set(), "pull_response": set()}
    for name in ROUTER_FUNCTIONS:
        for node in ast.walk(functions[name]):
            kind, key = None, None
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get" and node.args
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                kind, key = _document_kind(node.func.value), node.args[0].value
            elif (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                    and isinstance(node.slice.value, str)):
                kind, key = _document_kind(node.value), node.slice.value
            if kind and key:
                found[kind].add(key)
    return found


def test_every_field_ingest_reads_is_required_by_the_contract():
    found = _fields_read_by_ingest()
    # Guard against a scan that silently finds nothing.
    assert {"id", "event_id", "category", "type", "timestamp", "delivery_status",
            "payload_json"} <= found["routing_log_row"], found
    assert found["pull_response"] == {"events"}, found
    for kind, fields in found.items():
        required = set(SCHEMA["$defs"][kind]["required"])
        assert fields <= required, (
            f"ingest reads {sorted(fields - required)} from a {kind}, which events/v1 does not require"
        )


# --- Behaviour on contract-valid and contract-invalid input ---

def _stored(metrics_db: Path) -> set[str]:
    with sqlite3.connect(metrics_db) as conn:
        return {r[0] for r in conn.execute("SELECT event_id FROM task_events")}


def test_a_contract_valid_page_is_ingested_in_full(router_stub):
    rows = _fill(router_stub)
    # Nullable columns at their contract edge: no correlation id, no payload.
    edge = router_stub.add("agent", "fail")
    edge["correlation_id"] = None
    edge["payload_json"] = None
    page = {"events": router_stub.rows, "count": len(router_stub.rows)}
    assert_valid("pull_response", page)

    mapped = [r for r in rows + [edge] if f"{r['category']}.{r['type']}" in ingest.EVENT_TYPE_MAP]
    assert ingest.sync_from_router() == len(mapped)
    assert _stored(Config.SQLITE_PATH) == {r["event_id"] for r in mapped}
    assert ingest.get_router_cursor() == len(router_stub.rows)


@pytest.mark.parametrize("field,value", [
    pytest.param("id", "2", id="id-as-string"),
    pytest.param("id", 0, id="id-zero"),
    pytest.param("event_id", "", id="empty-event-id"),
    pytest.param("timestamp", "yesterday", id="timestamp-not-a-date"),
])
def test_rows_the_contract_refuses_are_skipped_without_stalling(router_stub, field, value):
    first = router_stub.add("agent", "dispatch")
    bad = router_stub.add("agent", "complete")
    last = router_stub.add("agent", "fail")
    bad[field] = value
    page = {"events": router_stub.rows, "count": 3}
    assert errors("pull_response", page), "events/v1 must refuse this row"
    # Serve the page verbatim: the stub's own cursor filter cannot compare a bad id.
    router_stub.raw_body = json.dumps(page).encode()
    assert not errors("routing_log_row", first) and not errors("routing_log_row", last)

    assert ingest.sync_from_router() == 2
    assert _stored(Config.SQLITE_PATH) == {first["event_id"], last["event_id"]}
    assert ingest.get_router_cursor() == 3
    with sqlite3.connect(Config.SQLITE_PATH) as conn:
        skipped = conn.execute("SELECT value FROM sync_state WHERE key = ?", (ingest.SKIPPED_KEY,)).fetchone()
    assert skipped and int(skipped[0]) == 1
