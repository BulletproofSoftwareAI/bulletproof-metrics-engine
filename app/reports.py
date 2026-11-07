"""Weekly digest reports."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .collectors import outcome, prediction
from .config import Config
from .db import transaction


def generate_weekly_digest() -> dict[str, Any]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=7)
    body = {
        "report_id": str(uuid.uuid4()),
        "title": "Weekly Outcome Digest",
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "generated_at": end.isoformat(),
        "outcomes": outcome.all_metrics("7d"),
        "predictions": {
            "demand": prediction.hourly_demand_curve(7),
            "cost_forecast_7d": prediction.cost_forecast("7d"),
            "mape_quality": prediction.mape_recent("cost"),
        },
    }

    artifact_dir = Path(Config.SQLITE_PATH).parent / "reports"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = artifact_dir / f"weekly_digest_{body['report_id']}.json"
    artifact_path.write_text(json.dumps(body, indent=2, default=str))

    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO digest_reports (report_id, period_start, period_end,
                                        generated_at, body_json, artifact_path)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                body["report_id"],
                start.isoformat(),
                end.isoformat(),
                body["generated_at"],
                json.dumps(body, default=str),
                str(artifact_path),
            ),
        )

    return {**body, "artifact_path": str(artifact_path)}


def list_reports(limit: int = 20) -> list[dict[str, Any]]:
    from contextlib import closing
    from .db import connect
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT report_id, period_start, period_end, generated_at, artifact_path "
            "FROM digest_reports ORDER BY generated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
