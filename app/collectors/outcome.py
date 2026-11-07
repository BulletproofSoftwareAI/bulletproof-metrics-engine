"""Outcome metrics — 8 metrics computed from task_events.

1. completion_rate — % tasks that ended in task.complete (vs fail/escalate)
2. ttr — time from task.dispatch → terminal state (median, p95)
3. first_pass_rate — % tasks with rework_count == 0 at completion
4. rework_frequency — mean rework_count per task
5. quality_trend — Gemini PASS rate over rolling 7-day window
6. recovery_rate — % failed tasks that succeeded after retry
7. context_efficiency — output_tokens / (input_tokens + output_tokens)
8. cost_per_outcome — sum(cost_cents) / count(task.complete)
"""

from __future__ import annotations

import statistics
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import connect


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _bucket(period: str) -> tuple[datetime, datetime]:
    now = _now()
    if period == "24h":
        return now - timedelta(hours=24), now
    if period == "7d":
        return now - timedelta(days=7), now
    if period == "30d":
        return now - timedelta(days=30), now
    return now - timedelta(days=7), now


def _correlation_lifecycles(period_start: datetime, period_end: datetime) -> dict[str, list[dict[str, Any]]]:
    """Group events by correlation_id within window."""
    lifecycles: dict[str, list[dict[str, Any]]] = {}
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT correlation_id, event_type, timestamp, duration_ms, cost_cents,
                   input_tokens, output_tokens, rework_count, quality_score
            FROM task_events
            WHERE timestamp BETWEEN ? AND ?
              AND correlation_id IS NOT NULL
            ORDER BY timestamp ASC
            """,
            (period_start.isoformat(), period_end.isoformat()),
        ).fetchall()
    for row in rows:
        cid = row["correlation_id"]
        lifecycles.setdefault(cid, []).append(dict(row))
    return lifecycles


def _terminal_event(events: list[dict[str, Any]]) -> str | None:
    for evt in reversed(events):
        if evt["event_type"] in ("task.complete", "task.fail", "task.escalate"):
            return evt["event_type"]
    return None


def completion_rate(period: str = "7d") -> dict[str, Any]:
    s, e = _bucket(period)
    lifecycles = _correlation_lifecycles(s, e)
    total = 0
    completed = 0
    for evts in lifecycles.values():
        terminal = _terminal_event(evts)
        if not terminal:
            continue
        total += 1
        if terminal == "task.complete":
            completed += 1
    rate = (completed / total) if total else 0.0
    return {"metric": "completion_rate", "period": period, "value": round(rate, 4),
            "completed": completed, "total": total}


def ttr(period: str = "7d") -> dict[str, Any]:
    s, e = _bucket(period)
    lifecycles = _correlation_lifecycles(s, e)
    durations: list[float] = []
    for evts in lifecycles.values():
        dispatch = next((x for x in evts if x["event_type"] == "task.dispatch"), None)
        terminal_evt = next((x for x in reversed(evts)
                             if x["event_type"] in ("task.complete", "task.fail", "task.escalate")), None)
        if not dispatch or not terminal_evt:
            continue
        try:
            t0 = datetime.fromisoformat(dispatch["timestamp"].replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(terminal_evt["timestamp"].replace("Z", "+00:00"))
            durations.append((t1 - t0).total_seconds())
        except (ValueError, AttributeError):
            continue
    if not durations:
        return {"metric": "ttr", "period": period, "median_sec": None, "p95_sec": None, "samples": 0}
    durations.sort()
    return {
        "metric": "ttr",
        "period": period,
        "median_sec": round(statistics.median(durations), 2),
        "p95_sec": round(durations[int(len(durations) * 0.95) - 1] if len(durations) > 1 else durations[0], 2),
        "mean_sec": round(statistics.fmean(durations), 2),
        "samples": len(durations),
    }


def first_pass_rate(period: str = "7d") -> dict[str, Any]:
    s, e = _bucket(period)
    lifecycles = _correlation_lifecycles(s, e)
    completed = 0
    first_pass = 0
    for evts in lifecycles.values():
        terminal = _terminal_event(evts)
        if terminal != "task.complete":
            continue
        completed += 1
        retries = sum(1 for x in evts if x["event_type"] == "task.retry")
        if retries == 0:
            first_pass += 1
    rate = (first_pass / completed) if completed else 0.0
    return {"metric": "first_pass_rate", "period": period, "value": round(rate, 4),
            "first_pass": first_pass, "completed": completed}


def rework_frequency(period: str = "7d") -> dict[str, Any]:
    s, e = _bucket(period)
    lifecycles = _correlation_lifecycles(s, e)
    counts = []
    for evts in lifecycles.values():
        if _terminal_event(evts) != "task.complete":
            continue
        counts.append(sum(1 for x in evts if x["event_type"] == "task.retry"))
    return {
        "metric": "rework_frequency",
        "period": period,
        "mean": round(statistics.fmean(counts), 3) if counts else 0.0,
        "samples": len(counts),
    }


def quality_trend(period: str = "30d") -> dict[str, Any]:
    s, e = _bucket(period)
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT date(timestamp) AS day,
                   AVG(quality_score) AS avg_quality,
                   COUNT(*) AS samples
            FROM task_events
            WHERE timestamp BETWEEN ? AND ?
              AND quality_score IS NOT NULL
            GROUP BY day
            ORDER BY day ASC
            """,
            (s.isoformat(), e.isoformat()),
        ).fetchall()
    return {
        "metric": "quality_trend",
        "period": period,
        "series": [{"date": r["day"], "value": round(r["avg_quality"], 4) if r["avg_quality"] else None,
                    "samples": r["samples"]} for r in rows],
    }


def recovery_rate(period: str = "7d") -> dict[str, Any]:
    s, e = _bucket(period)
    lifecycles = _correlation_lifecycles(s, e)
    failed_at_least_once = 0
    eventually_succeeded = 0
    for evts in lifecycles.values():
        had_fail = any(x["event_type"] == "task.fail" for x in evts)
        if not had_fail:
            continue
        failed_at_least_once += 1
        if _terminal_event(evts) == "task.complete":
            eventually_succeeded += 1
    rate = (eventually_succeeded / failed_at_least_once) if failed_at_least_once else 0.0
    return {"metric": "recovery_rate", "period": period, "value": round(rate, 4),
            "recovered": eventually_succeeded, "failed_initially": failed_at_least_once}


def context_efficiency(period: str = "7d") -> dict[str, Any]:
    s, e = _bucket(period)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT TOTAL(input_tokens) AS in_tot, TOTAL(output_tokens) AS out_tot
            FROM task_events
            WHERE timestamp BETWEEN ? AND ?
              AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL
            """,
            (s.isoformat(), e.isoformat()),
        ).fetchone()
    # TOTAL() sums as a float and never raises "integer overflow" the way SUM() does,
    # so rows stored before the ingest bounds cannot break this read.
    in_tot = int(row["in_tot"])
    out_tot = int(row["out_tot"])
    total = in_tot + out_tot
    eff = (out_tot / total) if total else 0.0
    return {"metric": "context_efficiency", "period": period, "value": round(eff, 4),
            "input_tokens": in_tot, "output_tokens": out_tot}


def cost_per_outcome(period: str = "7d") -> dict[str, Any]:
    s, e = _bucket(period)
    lifecycles = _correlation_lifecycles(s, e)
    completed_count = 0
    total_cents = 0.0
    for evts in lifecycles.values():
        if _terminal_event(evts) != "task.complete":
            continue
        completed_count += 1
        for evt in evts:
            if evt["cost_cents"]:
                total_cents += evt["cost_cents"]
    cost_per = (total_cents / completed_count) if completed_count else 0.0
    return {"metric": "cost_per_outcome", "period": period,
            "cents_per_outcome": round(cost_per, 2),
            "usd_per_outcome": round(cost_per / 100, 4),
            "total_cost_cents": round(total_cents, 2),
            "successful_outcomes": completed_count}


# Explicit allowlist of externally addressable metrics. API handlers must resolve
# a caller-supplied metric name through this mapping — never getattr() on the
# module, which would also expose private helpers (_bucket) and imported symbols
# (connect, statistics) to remote callers.
METRIC_FUNCTIONS = {
    "completion_rate": completion_rate,
    "ttr": ttr,
    "first_pass_rate": first_pass_rate,
    "rework_frequency": rework_frequency,
    "quality_trend": quality_trend,
    "recovery_rate": recovery_rate,
    "context_efficiency": context_efficiency,
    "cost_per_outcome": cost_per_outcome,
}


def all_metrics(period: str = "7d") -> dict[str, Any]:
    return {name: fn(period) for name, fn in METRIC_FUNCTIONS.items()}
