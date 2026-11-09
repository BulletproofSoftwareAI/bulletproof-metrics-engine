"""Predictive scaling — statistical forecasts only, no ML.

Components:
  - Demand curves: hourly/daily volume from historical task_events
  - Session trajectory: next-task and next-5-tasks cost from the session's average
    (after SESSION_TRAJECTORY_MIN_TASKS completed tasks)
  - Cost forecast: 24h/7d/30d horizons with p25/p50/p75/p95 from rolling samples
  - Cache pre-warming: most-frequent agent_id list (computed, not stored)
  - MAPE reader: reports the mean of prediction_quality rows. Nothing writes that
    table yet, so it always reports no samples (mape_pct null, degraded false).
"""

from __future__ import annotations

import statistics
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Config
from ..db import connect, transaction


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hourly_demand_curve(days: int | None = None) -> dict[str, Any]:
    """Average task dispatches per hour-of-day across N days of history."""
    days = days or Config.HISTORY_DAYS_FOR_DEMAND_CURVE
    cutoff = _now() - timedelta(days=days)
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT CAST(strftime('%H', timestamp) AS INTEGER) AS hour,
                   COUNT(*) AS dispatches,
                   COUNT(DISTINCT date(timestamp)) AS distinct_days
            FROM task_events
            WHERE event_type = 'task.dispatch' AND timestamp >= ?
            GROUP BY hour
            ORDER BY hour ASC
            """,
            (cutoff.isoformat(),),
        ).fetchall()
    series = [{"hour": h, "avg_per_day": 0.0} for h in range(24)]
    for r in rows:
        if r["hour"] is None:  # timestamp SQLite cannot parse; never a real bucket
            continue
        days_seen = max(1, r["distinct_days"])
        series[r["hour"]] = {"hour": r["hour"], "avg_per_day": round(r["dispatches"] / days_seen, 2)}
    return {"metric": "hourly_demand_curve", "days_analyzed": days, "series": series}


def weekly_demand_curve(days: int | None = None) -> dict[str, Any]:
    days = days or Config.HISTORY_DAYS_FOR_DEMAND_CURVE
    cutoff = _now() - timedelta(days=days)
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT CAST(strftime('%w', timestamp) AS INTEGER) AS dow,
                   COUNT(*) AS dispatches,
                   COUNT(DISTINCT date(timestamp)) AS distinct_days
            FROM task_events
            WHERE event_type = 'task.dispatch' AND timestamp >= ?
            GROUP BY dow
            ORDER BY dow ASC
            """,
            (cutoff.isoformat(),),
        ).fetchall()
    days_of_week = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    series = [{"dow": i, "name": days_of_week[i], "avg_per_day": 0.0} for i in range(7)]
    for r in rows:
        if r["dow"] is None:  # timestamp SQLite cannot parse; never a real bucket
            continue
        ds = max(1, r["distinct_days"])
        series[r["dow"]] = {"dow": r["dow"], "name": days_of_week[r["dow"]], "avg_per_day": round(r["dispatches"] / ds, 2)}
    return {"metric": "weekly_demand_curve", "days_analyzed": days, "series": series}


def cost_forecast(horizon: str = "24h") -> dict[str, Any]:
    """Statistical forecast — bootstrap confidence intervals from past samples."""
    horizon_hours = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}.get(horizon, 24)
    lookback_days = {"24h": 7, "7d": 30, "30d": 90}.get(horizon, 7)
    cutoff = _now() - timedelta(days=lookback_days)

    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT CAST(strftime('%Y%m%d%H', timestamp) AS INTEGER) AS hr_bucket,
                   COALESCE(SUM(cost_cents), 0) AS cost
            FROM task_events
            WHERE timestamp >= ? AND cost_cents IS NOT NULL
            GROUP BY hr_bucket
            """,
            (cutoff.isoformat(),),
        ).fetchall()

    hourly_costs = [r["cost"] for r in rows]
    if len(hourly_costs) < 2:
        return {"metric": "cost_forecast", "horizon": horizon, "p50": 0.0,
                "samples": len(hourly_costs), "method": "insufficient_data"}

    hourly_costs.sort()
    p25 = hourly_costs[int(len(hourly_costs) * 0.25)]
    p50 = statistics.median(hourly_costs)
    p75 = hourly_costs[int(len(hourly_costs) * 0.75)]
    p95 = hourly_costs[int(len(hourly_costs) * 0.95) - 1] if len(hourly_costs) > 1 else hourly_costs[-1]

    forecast = {
        "metric": "cost_forecast",
        "horizon": horizon,
        "p25_cents": round(p25 * horizon_hours, 2),
        "p50_cents": round(p50 * horizon_hours, 2),
        "p75_cents": round(p75 * horizon_hours, 2),
        "p95_cents": round(p95 * horizon_hours, 2),
        "p25_usd": round(p25 * horizon_hours / 100, 2),
        "p50_usd": round(p50 * horizon_hours / 100, 2),
        "p75_usd": round(p75 * horizon_hours / 100, 2),
        "p95_usd": round(p95 * horizon_hours / 100, 2),
        "method": f"empirical_quantiles({len(hourly_costs)} hourly buckets)",
        "samples": len(hourly_costs),
        "forecast_at": _now().isoformat(),
        "forecast_for": (_now() + timedelta(hours=horizon_hours)).isoformat(),
    }

    # Every GET (the dashboard polls) recomputes the forecast. Store at most one
    # row per horizon per clock hour, refreshed in place, so reads do not grow
    # the table; retention.purge_old_granular() drops rows past the window.
    hour_start = _now().replace(minute=0, second=0, microsecond=0).isoformat()
    values = (
        p25, p50, p75, p95, min(1.0, len(hourly_costs) / 100),
        forecast["forecast_at"], forecast["forecast_for"], forecast["method"],
    )
    with transaction() as conn:
        existing = conn.execute(
            """
            SELECT forecast_id FROM forecasts
            WHERE horizon = ? AND metric = 'cost' AND forecast_at >= ?
            ORDER BY forecast_at DESC LIMIT 1
            """,
            (horizon, hour_start),
        ).fetchone()
        if existing is not None:
            forecast_id = existing["forecast_id"]
            conn.execute(
                """
                UPDATE forecasts SET p25 = ?, p50 = ?, p75 = ?, p95 = ?, confidence = ?,
                                     forecast_at = ?, forecast_for = ?, method = ?
                WHERE forecast_id = ?
                """,
                (*values, forecast_id),
            )
        else:
            forecast_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO forecasts (forecast_id, horizon, metric, p25, p50, p75, p95,
                                       confidence, forecast_at, forecast_for, method)
                VALUES (?, ?, 'cost', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (forecast_id, horizon, *values),
            )
    forecast["forecast_id"] = forecast_id
    return forecast


def session_trajectory(session_id: str) -> dict[str, Any]:
    """Average cost so far, projected over the next task and the next five tasks."""
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT event_type, cost_cents, timestamp
            FROM task_events
            WHERE session_id = ?
            ORDER BY timestamp ASC
            """,
            (session_id,),
        ).fetchall()

    completed = sum(1 for r in rows if r["event_type"] == "task.complete")
    if completed < Config.SESSION_TRAJECTORY_MIN_TASKS:
        return {"metric": "session_trajectory", "session_id": session_id,
                "active": False, "tasks_completed": completed,
                "min_required": Config.SESSION_TRAJECTORY_MIN_TASKS}

    costs = [r["cost_cents"] or 0 for r in rows if r["event_type"] == "task.complete"]
    avg = statistics.fmean(costs) if costs else 0.0
    total_so_far = sum(costs)
    return {
        "metric": "session_trajectory",
        "session_id": session_id,
        "active": True,
        "tasks_completed": completed,
        "avg_cost_per_task_cents": round(avg, 2),
        "total_cost_so_far_cents": round(total_so_far, 2),
        "projected_next_task_cents": round(avg, 2),
        "projected_next_5_tasks_cents": round(avg * 5, 2),
    }


def cache_prewarm_targets() -> dict[str, Any]:
    """Identify high-frequency agents that should be pre-warmed."""
    cutoff = _now() - timedelta(days=7)
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT agent_id, COUNT(*) AS calls
            FROM task_events
            WHERE timestamp >= ? AND agent_id IS NOT NULL
            GROUP BY agent_id
            ORDER BY calls DESC
            LIMIT 20
            """,
            (cutoff.isoformat(),),
        ).fetchall()
    targets = [{"agent_id": r["agent_id"], "calls_7d": r["calls"]} for r in rows if r["calls"] > 5]
    return {"metric": "cache_prewarm_targets", "targets": targets, "scheduled_hour_utc": Config.CACHE_PREWARM_HOUR}


def mape_recent(metric: str = "cost", limit: int = 100) -> dict[str, Any]:
    """Mean of the recent prediction_quality errors.

    Not implemented end to end: no code writes prediction_quality, so this
    returns ``mape_pct: None, samples: 0, degraded: False`` until a scorer exists.
    """
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT abs_pct_error FROM prediction_quality
            WHERE metric = ?
            ORDER BY measured_at DESC LIMIT ?
            """,
            (metric, limit),
        ).fetchall()
    errors = [r["abs_pct_error"] for r in rows]
    if not errors:
        return {"metric": metric, "mape_pct": None, "samples": 0, "degraded": False}
    mape = statistics.fmean(errors)
    return {
        "metric": metric,
        "mape_pct": round(mape, 2),
        "samples": len(errors),
        "degraded": mape > Config.MAPE_DEGRADATION_THRESHOLD_PCT,
        "threshold_pct": Config.MAPE_DEGRADATION_THRESHOLD_PCT,
    }


def all_predictions() -> dict[str, Any]:
    return {
        "hourly_demand": hourly_demand_curve(),
        "weekly_demand": weekly_demand_curve(),
        "cost_forecast_24h": cost_forecast("24h"),
        "cost_forecast_7d": cost_forecast("7d"),
        "cost_forecast_30d": cost_forecast("30d"),
        "cache_prewarm_targets": cache_prewarm_targets(),
        "mape_quality": mape_recent("cost"),
    }
