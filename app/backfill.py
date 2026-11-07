"""Cost backfill for task_events (POST /api/backfill/costs; see docs/backfill-endpoint.md).

The bridge pushes every agent-economics cost_event whose ``created_at`` lies in a
window ``[start, end]``. Only task_events in the interior
``[start + 60 s, end - 60 s]`` are filled, so every eligible task_event sees all
candidates within 60 s of it and the closest-match result is the same as a
global search. The guarded UPDATE makes the call idempotent per ``event_id``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from . import db
from .config import Config

_SESSION_CHUNK = 500
_MAX_REPORTED_IDS = 500


class BackfillWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _check_span(self) -> "BackfillWindow":
        span = (self.end - self.start).total_seconds()
        if not 121 <= span <= 21600:
            raise ValueError("window end - start must be between 121 and 21600 seconds")
        return self


class CostCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cost_event_id: int = Field(ge=1)
    session_id: str = Field(min_length=1, max_length=100)
    created_at: AwareDatetime
    cost_cents: float = Field(ge=0, le=1e9, allow_inf_nan=False)
    input_tokens: int = Field(ge=0, le=2147483647)
    output_tokens: int = Field(ge=0, le=2147483647)


class BackfillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: BackfillWindow
    candidates: list[CostCandidate] = Field(max_length=Config.BACKFILL_MAX_CANDIDATES)

    @model_validator(mode="after")
    def _check_candidates(self) -> "BackfillRequest":
        start, end = self.window.start, self.window.end
        seen: set[int] = set()
        for c in self.candidates:
            if not start <= c.created_at <= end:
                raise ValueError(f"candidate {c.cost_event_id}: created_at outside window")
            if c.cost_event_id in seen:
                raise ValueError(f"duplicate cost_event_id {c.cost_event_id}")
            seen.add(c.cost_event_id)
        return self


def _parse_task_ts(raw: Any) -> datetime:
    """Parse a task_events.timestamp; 'Z' means UTC and naive values are UTC."""
    if not isinstance(raw, str):
        raise ValueError(f"timestamp is not text: {type(raw).__name__}")
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def apply_cost_candidates(req: BackfillRequest) -> dict[str, Any]:
    """Fill cost/tokens on unfilled task_events from the closest candidate.

    Synchronous; callers in the event loop must use ``asyncio.to_thread``.
    """
    start, end = req.window.start, req.window.end
    margin = timedelta(seconds=Config.BACKFILL_MATCH_WINDOW_SEC)
    eligible_from = start + margin
    eligible_through = end - margin
    max_gap = timedelta(seconds=Config.BACKFILL_MATCH_WINDOW_SEC)

    by_session: dict[str, list[CostCandidate]] = defaultdict(list)
    for c in req.candidates:
        by_session[c.session_id].append(c)
    for cands in by_session.values():
        cands.sort(key=lambda c: (c.created_at, c.cost_event_id))
    sessions = list(by_session)

    considered = outside = unparsable = no_match = unchanged = 0
    updated_ids: list[str] = []

    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for i in range(0, len(sessions), _SESSION_CHUNK):
            chunk = sessions[i:i + _SESSION_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                "SELECT event_id, correlation_id, timestamp, cost_cents, input_tokens, output_tokens"
                f" FROM task_events WHERE correlation_id IN ({placeholders})"
                " AND event_type IN ('task.dispatch','task.complete')"
                " AND (cost_cents IS NULL OR cost_cents = 0)",
                chunk,
            ).fetchall()
            for row in rows:
                considered += 1
                try:
                    ts = _parse_task_ts(row["timestamp"])
                except ValueError:
                    unparsable += 1
                    continue
                if not eligible_from <= ts <= eligible_through:
                    outside += 1
                    continue
                best = min(
                    by_session[row["correlation_id"]],
                    key=lambda c: (abs(c.created_at - ts), c.created_at, c.cost_event_id),
                )
                if abs(best.created_at - ts) > max_gap:
                    no_match += 1
                    continue
                cur = conn.execute(
                    "UPDATE task_events SET cost_cents=?, input_tokens=?, output_tokens=?"
                    " WHERE event_id=? AND (cost_cents IS NULL OR cost_cents = 0)"
                    " AND NOT (cost_cents IS ? AND input_tokens IS ? AND output_tokens IS ?)",
                    (
                        best.cost_cents, best.input_tokens, best.output_tokens,
                        row["event_id"],
                        best.cost_cents, best.input_tokens, best.output_tokens,
                    ),
                )
                if cur.rowcount == 1:
                    updated_ids.append(row["event_id"])
                else:
                    unchanged += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    print(
        f"[backfill] window={start.isoformat()}..{end.isoformat()} "
        f"candidates={len(req.candidates)} considered={considered} updated={len(updated_ids)}"
    )
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "eligible_from": eligible_from.isoformat(),
        "eligible_through": eligible_through.isoformat(),
        "candidates_received": len(req.candidates),
        "sessions": len(sessions),
        "task_events_considered": considered,
        "outside_eligible_window": outside,
        "unparsable_timestamp": unparsable,
        "no_match_within_60s": no_match,
        "unchanged": unchanged,
        "updated": len(updated_ids),
        "updated_event_ids": updated_ids[:_MAX_REPORTED_IDS],
        "updated_event_ids_truncated": len(updated_ids) > _MAX_REPORTED_IDS,
    }
