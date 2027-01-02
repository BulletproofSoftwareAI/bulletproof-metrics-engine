"""Retention enforcement: 90-day granular events plus indefinite daily roll-ups."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import Config
from .db import transaction


def purge_old_granular() -> int:
    """Delete task_events older than GRANULAR_RETENTION_DAYS, after rolling them up."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=Config.GRANULAR_RETENTION_DAYS)).isoformat()
    with transaction() as conn:
        # Roll up daily counts before deletion. The loop runs every
        # RETENTION_INTERVAL_SEC with a sliding cutoff, so one calendar day is
        # rolled up in several slices: each slice is ADDED to the day's row
        # (never replaces it), and the slice is deleted in the same transaction.
        conn.execute(
            """
            INSERT INTO metric_rollups (metric, period, bucket_start, agent_id, tier, value, sample_count)
            SELECT 'task_dispatches_daily',
                   'day',
                   date(timestamp),
                   COALESCE(agent_id, 'unknown'),
                   COALESCE(tier, 'unknown'),
                   COUNT(*),
                   COUNT(*)
            FROM task_events
            WHERE timestamp < ? AND event_type = 'task.dispatch'
            GROUP BY date(timestamp), agent_id, tier
            ON CONFLICT(metric, period, bucket_start, agent_id, tier) DO UPDATE SET
                value = value + excluded.value,
                sample_count = sample_count + excluded.sample_count
            """,
            (cutoff,),
        )
        conn.execute(
            """
            INSERT INTO metric_rollups (metric, period, bucket_start, agent_id, tier, value, sample_count)
            SELECT 'task_completes_daily',
                   'day',
                   date(timestamp),
                   COALESCE(agent_id, 'unknown'),
                   COALESCE(tier, 'unknown'),
                   COUNT(*),
                   COUNT(*)
            FROM task_events
            WHERE timestamp < ? AND event_type = 'task.complete'
            GROUP BY date(timestamp), agent_id, tier
            ON CONFLICT(metric, period, bucket_start, agent_id, tier) DO UPDATE SET
                value = value + excluded.value,
                sample_count = sample_count + excluded.sample_count
            """,
            (cutoff,),
        )
        conn.execute(
            """
            INSERT INTO metric_rollups (metric, period, bucket_start, agent_id, tier, value, sample_count)
            SELECT 'task_cost_cents_daily',
                   'day',
                   date(timestamp),
                   COALESCE(agent_id, 'unknown'),
                   COALESCE(tier, 'unknown'),
                   COALESCE(SUM(cost_cents), 0),
                   COUNT(*)
            FROM task_events
            WHERE timestamp < ? AND cost_cents IS NOT NULL
            GROUP BY date(timestamp), agent_id, tier
            ON CONFLICT(metric, period, bucket_start, agent_id, tier) DO UPDATE SET
                value = value + excluded.value,
                sample_count = sample_count + excluded.sample_count
            """,
            (cutoff,),
        )
        cur = conn.execute("DELETE FROM task_events WHERE timestamp < ?", (cutoff,))
        purged = cur.rowcount or 0
        # Stored forecasts and their accuracy samples are kept for the same window.
        # A forecast is older than its sample, so it goes first and is never scored again.
        conn.execute("DELETE FROM forecasts WHERE forecast_at < ?", (cutoff,))
        conn.execute("DELETE FROM prediction_quality WHERE measured_at < ?", (cutoff,))
        return purged
