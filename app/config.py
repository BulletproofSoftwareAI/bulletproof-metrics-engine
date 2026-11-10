"""Metrics Engine config — env-driven."""

from __future__ import annotations

import os
from pathlib import Path

CONTAINER_DATA_DIR = Path("/data")


def default_sqlite_path(container_dir: Path = CONTAINER_DATA_DIR, cwd: Path | None = None) -> Path:
    """Metrics DB location when SQLITE_PATH is not set.

    Use ``<container_dir>/metrics.sqlite`` (``/data`` inside the image) when that
    directory is writable, or absent but creatable. Otherwise, as on a developer
    machine where ``/data`` does not exist and ``/`` is read-only, use
    ``./data/metrics.sqlite`` under the working directory.
    """
    if os.access(container_dir, os.W_OK) or (
        not container_dir.exists() and os.access(container_dir.parent, os.W_OK)
    ):
        return container_dir / "metrics.sqlite"
    return (cwd or Path.cwd()) / "data" / "metrics.sqlite"


class Config:
    # Storage. An explicit SQLITE_PATH always wins; see default_sqlite_path().
    SQLITE_PATH = Path(os.environ.get("SQLITE_PATH") or default_sqlite_path())

    # Event-router integration. Pull ingest reads the routing log through the
    # router's authenticated HTTP API (GET /events?after_id=N); event-router 1.1.0+
    # is the only process that opens its database, so this service never does.
    # Set EVENT_ROUTER_URL to an empty string to turn pull ingest off. Compose
    # stacks set e.g. http://event-router:8085. The token (EVENT_ROUTER_TOKEN or
    # EVENT_ROUTER_TOKEN_FILE) is read per sync in app/ingest.py, never stored here.
    EVENT_ROUTER_URL = os.environ.get("EVENT_ROUTER_URL", "http://localhost:8085")
    EVENT_ROUTER_TIMEOUT_SEC = float(os.environ.get("EVENT_ROUTER_TIMEOUT_SEC", "5"))
    EVENT_ROUTER_PAGE_LIMIT = int(os.environ.get("EVENT_ROUTER_PAGE_LIMIT", "500"))  # router max 1000
    EVENT_ROUTER_MAX_PAGES = int(os.environ.get("EVENT_ROUTER_MAX_PAGES", "10"))     # per sync
    EVENT_ROUTER_BACKOFF_MAX_SEC = float(os.environ.get("EVENT_ROUTER_BACKOFF_MAX_SEC", "600"))

    # Aggregation cadence
    AGGREGATE_INTERVAL_SEC = int(os.environ.get("AGGREGATE_INTERVAL_SEC", "60"))
    GRANULAR_RETENTION_DAYS = int(os.environ.get("GRANULAR_RETENTION_DAYS", "90"))
    RETENTION_INTERVAL_SEC = int(os.environ.get("RETENTION_INTERVAL_SEC", "3600"))

    # SQLite busy timeout (seconds) for every metrics-DB connection
    SQLITE_BUSY_TIMEOUT_SEC = float(os.environ.get("SQLITE_BUSY_TIMEOUT_SEC", "15"))

    # Largest request body accepted on the token-protected POST routes
    # (/api/events/ingest, /api/sync, /api/reports/weekly-digest).
    API_MAX_BODY_BYTES = int(os.environ.get("API_MAX_BODY_BYTES", "65536"))

    # Cost backfill endpoint (POST /api/backfill/costs). The HMAC secret itself
    # is read per request from the environment, never stored on this class.
    BACKFILL_MAX_BODY_BYTES = int(os.environ.get("BACKFILL_MAX_BODY_BYTES", "1048576"))
    BACKFILL_MAX_CANDIDATES = 2000
    BACKFILL_MATCH_WINDOW_SEC = 60
    BACKFILL_SIGNATURE_MAX_SKEW_SEC = int(os.environ.get("BACKFILL_SIGNATURE_MAX_SKEW_SEC", "300"))

    # Predictive scaling — purely statistical, no ML
    HISTORY_DAYS_FOR_DEMAND_CURVE = int(os.environ.get("HISTORY_DAYS_FOR_DEMAND_CURVE", "30"))
    SESSION_TRAJECTORY_MIN_TASKS = int(os.environ.get("SESSION_TRAJECTORY_MIN_TASKS", "3"))
    MAPE_DEGRADATION_THRESHOLD_PCT = float(os.environ.get("MAPE_DEGRADATION_THRESHOLD_PCT", "40.0"))
    CACHE_PREWARM_HOUR = int(os.environ.get("CACHE_PREWARM_HOUR", "6"))

    # Cost model (cents per 1M tokens) — mirror agent-economics defaults.
    # Read but not applied yet: metrics use the cost_cents carried on each event.
    COST_HAIKU_INPUT_C = int(os.environ.get("PRICING_HAIKU_INPUT", "80"))
    COST_HAIKU_OUTPUT_C = int(os.environ.get("PRICING_HAIKU_OUTPUT", "400"))
    COST_SONNET_INPUT_C = int(os.environ.get("PRICING_SONNET_INPUT", "300"))
    COST_SONNET_OUTPUT_C = int(os.environ.get("PRICING_SONNET_OUTPUT", "1500"))
    COST_OPUS_INPUT_C = int(os.environ.get("PRICING_OPUS_INPUT", "1500"))
    COST_OPUS_OUTPUT_C = int(os.environ.get("PRICING_OPUS_OUTPUT", "7500"))

    # Dashboard polling interval, advertised by GET /api/dashboard
    DASHBOARD_REFRESH_SEC = int(os.environ.get("DASHBOARD_REFRESH_SEC", "30"))

    # Bind host and port are uvicorn command-line flags (Dockerfile CMD, README),
    # not settings read here.


def ensure_dirs() -> None:
    Config.SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)
