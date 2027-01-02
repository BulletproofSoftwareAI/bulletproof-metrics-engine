"""Metrics persistence — granular events + aggregate rollups."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from typing import Iterator

from .config import Config

# Errors one row's INSERT can raise from its own values (bad type, too big, not
# encodable). The pull path skips such a row and keeps the page. OperationalError
# (database locked, disk I/O) is deliberately absent: it rolls the page back.
ROW_ERRORS = (sqlite3.DataError, sqlite3.IntegrityError, sqlite3.InterfaceError,
              sqlite3.ProgrammingError, OverflowError, ValueError, TypeError, RecursionError)

SCHEMA = """
-- Granular task lifecycle events (90-day retention)
CREATE TABLE IF NOT EXISTS task_events (
    event_id TEXT PRIMARY KEY,
    correlation_id TEXT,
    session_id TEXT,
    agent_id TEXT,
    tier TEXT,                  -- TRIVIAL | MINOR | STANDARD | MAJOR
    event_type TEXT NOT NULL,   -- task.dispatch | task.complete | task.fail | task.retry | task.escalate | gemini.pass | gemini.fail
    timestamp TEXT NOT NULL,
    duration_ms INTEGER,
    cost_cents REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    rework_count INTEGER NOT NULL DEFAULT 0,
    quality_score REAL,
    payload_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_task_events_corr ON task_events(correlation_id);
CREATE INDEX IF NOT EXISTS idx_task_events_session ON task_events(session_id);
CREATE INDEX IF NOT EXISTS idx_task_events_agent ON task_events(agent_id);
CREATE INDEX IF NOT EXISTS idx_task_events_ts ON task_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_task_events_type ON task_events(event_type);

-- Aggregate rollups (indefinite retention)
CREATE TABLE IF NOT EXISTS metric_rollups (
    metric TEXT NOT NULL,
    period TEXT NOT NULL,        -- hour | day | week | month
    bucket_start TEXT NOT NULL,  -- ISO timestamp
    agent_id TEXT,
    tier TEXT,
    value REAL NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (metric, period, bucket_start, agent_id, tier)
);

CREATE INDEX IF NOT EXISTS idx_rollups_metric ON metric_rollups(metric, bucket_start);

-- Predictive forecasts
CREATE TABLE IF NOT EXISTS forecasts (
    forecast_id TEXT PRIMARY KEY,
    horizon TEXT NOT NULL,       -- 24h | 7d | 30d
    metric TEXT NOT NULL,        -- cost | tasks_per_hour | budget_pct
    p25 REAL,
    p50 REAL NOT NULL,
    p75 REAL,
    p95 REAL,
    confidence REAL,             -- 0..1
    forecast_at TEXT NOT NULL,
    forecast_for TEXT NOT NULL,
    method TEXT
);

CREATE INDEX IF NOT EXISTS idx_forecasts_metric ON forecasts(metric, forecast_for);

-- Forecast against actual value, one row per stored forecast whose period has ended
-- (prediction.score_forecasts). abs_pct_error has no meaning when there was no actual
-- cost; readers leave such a row out of the mean and count it.
CREATE TABLE IF NOT EXISTS prediction_quality (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    metric TEXT NOT NULL,
    horizon TEXT NOT NULL,
    forecast_value REAL NOT NULL,
    actual_value REAL NOT NULL,
    abs_pct_error REAL NOT NULL,
    measured_at TEXT NOT NULL,
    forecast_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_pq_metric ON prediction_quality(metric, measured_at);

-- Weekly digest reports
CREATE TABLE IF NOT EXISTS digest_reports (
    report_id TEXT PRIMARY KEY,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    body_json TEXT NOT NULL,
    artifact_path TEXT
);

-- Track last sync position with event-router
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    p = path or str(Config.SQLITE_PATH)
    conn = sqlite3.connect(p, timeout=Config.SQLITE_BUSY_TIMEOUT_SEC)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init() -> None:
    with closing(connect()) as conn:
        conn.executescript(SCHEMA)
        # Databases made by 1.5.0 or earlier have prediction_quality (always empty)
        # without forecast_id.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(prediction_quality)")}
        if "forecast_id" not in columns:
            conn.execute("ALTER TABLE prediction_quality ADD COLUMN forecast_id TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pq_forecast ON prediction_quality(forecast_id)")
        conn.commit()


@contextmanager
def transaction(path: str | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def daily_rollups(metric: str | None = None, start: str | None = None, end: str | None = None,
                  limit: int = 1000, offset: int = 0) -> list[dict]:
    """Daily totals of purged events, newest day first. ``start`` and ``end`` are
    days (YYYY-MM-DD), both included."""
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT metric, bucket_start AS day, agent_id, tier, value, sample_count
            FROM metric_rollups
            WHERE period = 'day'
              AND (:metric IS NULL OR metric = :metric)
              AND (:start IS NULL OR bucket_start >= :start)
              AND (:end IS NULL OR bucket_start <= :end)
            ORDER BY bucket_start DESC, metric, agent_id, tier
            LIMIT :limit OFFSET :offset
            """,
            {"metric": metric, "start": start, "end": end, "limit": limit, "offset": offset},
        ).fetchall()
        return [dict(r) for r in rows]


def recent_cost_events(limit: int = 25) -> list[dict]:
    """Cost events ingested from Event Router, correlation_id-joinable against
    Event Router's /events and Agent Economics' cost_events."""
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT event_id, correlation_id, agent_id, session_id, timestamp,
                   cost_cents, input_tokens, output_tokens
            FROM task_events
            WHERE event_type = 'cost.recorded'
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
