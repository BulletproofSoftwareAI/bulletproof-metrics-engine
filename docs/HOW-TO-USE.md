# How To Use — bulletproof-metrics-engine

Every endpoint below is served by the FastAPI app in [`app/main.py`](../app/main.py).
The default port is **8086**. Examples assume the service is running locally.

Every `/api/` call below needs the shared token (see
[ADMINISTRATOR.md](ADMINISTRATOR.md)), except `POST /api/backfill/costs`, which is
HMAC-signed instead; `/health` and the dashboard page `/` need none. Add this header
to each `curl` example:

```bash
-H "Authorization: Bearer $METRICS_API_TOKEN"
```

Without it the answer is 401 (or 503 when the server has no token set). The
dashboard is opened as `http://localhost:8086/#token=<token>`.

## Getting events in

The engine only computes metrics over events it has ingested. There are two paths.

### 1. Pull from event-router (automatic)

With `EVENT_ROUTER_URL` pointing at event-router 1.1.0+ (default
`http://localhost:8085`) and the router's token in `EVENT_ROUTER_TOKEN` or
`EVENT_ROUTER_TOKEN_FILE`, a background loop pulls new routing-log rows every
`AGGREGATE_INTERVAL_SEC` (default 60s) through `GET /events?after_id=`. The
router's `category.type` events are mapped into the internal task taxonomy:

| event-router `category.type` | internal `event_type` |
|------------------------------|-----------------------|
| `agent.dispatch` | `task.dispatch` |
| `agent.complete` | `task.complete` |
| `agent.fail` | `task.fail` |
| `agent.retry` | `task.retry` |
| `agent.escalate` | `task.escalate` |
| `agent.validate` | `task.validate` |
| `governance.gate_pass` | `gate.pass` |
| `governance.gate_fail` | `gate.fail` |
| `recovery.recovery_attempt` | `recovery.attempt` |
| `recovery.recovery_outcome` | `recovery.outcome` |
| `cost.recorded` | `cost.recorded` |

Router events whose `category.type` is not in this map are skipped. Ingestion is
idempotent: the routing-log `id` of the last row examined is stored in
`sync_state` (`last_router_id`), and inserts use `INSERT OR IGNORE`, so re-runs
never double-count.

Force an immediate sync (instead of waiting for the loop):

```bash
curl -s -X POST http://localhost:8086/api/sync
# {"ingested": 12}
```

### 2. Push directly

Producers (conductor, agents) can POST a task lifecycle event:

```bash
curl -s -X POST http://localhost:8086/api/events/ingest \
  -H 'Content-Type: application/json' \
  -d '{
    "event_id": "evt-0001",
    "correlation_id": "task-42",
    "session_id": "sess-7",
    "agent_id": "builder",
    "tier": "STANDARD",
    "event_type": "task.complete",
    "timestamp": "2026-07-24T12:00:00Z",
    "duration_ms": 4200,
    "cost_cents": 3.5,
    "input_tokens": 1800,
    "output_tokens": 600,
    "rework_count": 0,
    "quality_score": 1.0
  }'
# 202 Accepted → {"event_id": "evt-0001", "stored": true}
```

Only `event_id` and `event_type` are strictly required; everything else is
optional. Numbers are validated as the backfill endpoint does: `duration_ms`,
`input_tokens`, `output_tokens` and `rework_count` must be integers 0–2,147,483,647,
`cost_cents` must be 0–1e9, `quality_score` must be within 0.0–1.0, and
`Infinity`/`NaN` are rejected (**422**, without echoing the values). `stored` is `false` if the `event_id` already existed (idempotent).

## Health & dashboard

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Public health in the suite's [health/v1](https://github.com/BulletproofSoftwareAI/bulletproof-marketplace/blob/main/contracts/health-v1.md) shape: `contract`, `name`, `version`, `status` (`ok`/`degraded`/`down`) and `checks`: `store` (required; `down` and HTTP 503 when the database is not initialised or a background write failed) and `event_router` (optional; `off` unless `EVENT_ROUTER_URL` and a router token are set, `degraded` with the error class after a failed pull). Read from in-process state only. The older `service` and `prds` fields are kept. |
| `GET` | `/` | HTML dashboard (Chart.js). |
| `GET` | `/api/dashboard` | Combined JSON: 7-day outcomes + predictions + refresh interval. |

## Outcome metrics

```bash
GET /api/outcomes?period=7d          # all 8 metrics for the window
GET /api/outcomes/{metric}?period=7d # a single metric
```

`period` ∈ `{24h, 7d, 30d}` (default `7d`). `{metric}` is one of the function
names below; an unknown metric returns **404**.

| Metric | Formula (over lifecycles = events sharing a `correlation_id`) |
|--------|--------------------------------------------------------------|
| `completion_rate` | `count(terminal == task.complete) / count(any terminal state)`. Terminal = last of `task.complete`/`task.fail`/`task.escalate`. |
| `ttr` | For each lifecycle with both a `task.dispatch` and a terminal event, the seconds between them. Reports `median_sec`, `p95_sec`, `mean_sec`, `samples`. |
| `first_pass_rate` | Of completed lifecycles, the fraction with **zero** `task.retry` events. |
| `rework_frequency` | Mean number of `task.retry` events per completed lifecycle. |
| `quality_trend` | `AVG(quality_score)` grouped by day (series of `{date, value, samples}`). For events pulled from event-router, `quality_score` is 1.0 when at least one delivery succeeded and 0.0 otherwise, `duration_ms` is the routing latency and `tier` is empty, so on that path this is the delivery-success rate. |
| `recovery_rate` | Of lifecycles that had at least one `task.fail`, the fraction that still ended in `task.complete`. |
| `context_efficiency` | `sum(output_tokens) / (sum(input_tokens) + sum(output_tokens))` over the window. |
| `cost_per_outcome` | `sum(cost_cents over completed lifecycles) / count(task.complete)`. Reports cents + USD per outcome. |

Example:

```bash
curl -s 'http://localhost:8086/api/outcomes/completion_rate?period=30d'
# {"metric":"completion_rate","period":"30d","value":0.94,"completed":47,"total":50}

curl -s 'http://localhost:8086/api/outcomes?period=7d'   # returns all 8 keyed by name
```

With no matching events, metrics return neutral values (`0.0`, `null` durations,
empty series) rather than errors.

## Daily totals of purged events

```bash
curl -s 'http://localhost:8086/api/rollups?metric=task_dispatches_daily&start=2026-01-01&end=2026-01-31'
# {"rollups":[{"metric":"task_dispatches_daily","day":"2026-01-31","agent_id":"builder","tier":"STANDARD","value":12.0,"sample_count":12}, ...]}
```

Before events older than `GRANULAR_RETENTION_DAYS` are deleted, their totals are added per
day (UTC), agent and tier. This route reads those totals, newest day first. Events
that are still stored are not in it, so the newest day it shows can be incomplete.

| Parameter | Meaning |
|-----------|---------|
| `metric` | `task_dispatches_daily`, `task_completes_daily` or `task_cost_cents_daily`. Default: all three. |
| `start`, `end` | First and last day, `YYYY-MM-DD`, both included. Any other form, such as a Unix timestamp, is a 422. |
| `limit`, `offset` | 1–5000 rows (default 1000), and how many to skip. |

## Predictions

All forecasts are **statistical only** (empirical quantiles / averages) — there is
no ML model.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/predictions` | All predictions in one payload. |
| `GET` | `/api/predictions/cost?horizon=24h` | Cost forecast. `horizon` ∈ `{24h,7d,30d}`. |
| `GET` | `/api/predictions/session/{session_id}` | Next-task and next-5-tasks cost from the session's average. |
| `GET` | `/api/predictions/demand/hourly` | Avg dispatches per hour-of-day. |
| `GET` | `/api/predictions/demand/weekly` | Avg dispatches per day-of-week. |
| `GET` | `/api/predictions/prewarm` | High-frequency agents to pre-warm. |
| `GET` | `/api/predictions/mape?horizon=24h` | How far past cost forecasts were off (see below). Without `horizon`: all horizons. |

**Cost forecast** buckets historical `cost_cents` into hourly totals over a
horizon-dependent lookback (24h→7d, 7d→30d, 30d→90d), takes empirical
p25/p50/p75/p95, multiplies by the horizon's hours, and returns both cents and
USD. The `forecasts` table keeps one row per horizon per clock hour (later reads
in the same hour refresh that row and return its `forecast_id`), with a
`confidence` proportional to the number of hourly buckets (capped at 1.0). Rows
older than `GRANULAR_RETENTION_DAYS` are purged by the retention pass. Fewer than 2
buckets → `{"method":"insufficient_data"}`.

```bash
curl -s 'http://localhost:8086/api/predictions/cost?horizon=7d'
```

**Session trajectory** requires at least `SESSION_TRAJECTORY_MIN_TASKS` (default 3)
completed tasks in the session. It then returns the average cost per completed
task, the total so far, and `projected_next_task_cents` / `projected_next_5_tasks_cents`
(the average × 1 and × 5); there is no estimate of the session's remaining cost.
Below the minimum it returns `{"active": false, "tasks_completed": N, "min_required": M}`.

**Cache pre-warm** returns agents with more than 5 calls in the last 7 days, most
frequent first, plus the scheduled UTC hour.

**Forecast accuracy (MAPE).** One hour after the period of a stored cost forecast has
ended, the next retention pass compares its p50 with the cost recorded in that period.
The result is the mean absolute percentage error of the last 100 comparisons, for all
horizons together or for one `horizon`. Each cost forecast carries the value of its own
horizon as `accuracy`. A score can change until its period leaves the retention time
(`GRANULAR_RETENTION_DAYS`): each pass computes it again, so late events and backfilled
costs count. A period with a very small cost can have a very large percentage and
dominate the mean.

```json
{"metric": "cost", "horizon": "24h", "mape_pct": 31.5, "samples": 42, "zero_actual": 3, "degraded": false, "threshold_pct": 40.0}
```

- `zero_actual`: periods without any cost. A percentage of zero does not exist, so they
  are counted here and left out of `mape_pct` and `samples`.
- `degraded`: `mape_pct` is above `MAPE_DEGRADATION_THRESHOLD_PCT` (default 40).
- `mape_pct` is `null` until the first comparison, for a 24h forecast about a day after it was made.

## Reports

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/reports/weekly-digest` | Generate a 7-day outcome + prediction digest. Persists the body and writes a JSON artifact under `<SQLITE_PATH dir>/reports/`. |
| `GET` | `/api/reports` | List recent digest reports. |

```bash
curl -s -X POST http://localhost:8086/api/reports/weekly-digest
curl -s http://localhost:8086/api/reports
```

## Cost events

```bash
GET /api/cost-events?limit=25   # 1–200; outside that range → 422
```

Returns recent `cost.recorded` events (`event_id`, `correlation_id`, `agent_id`,
`session_id`, `timestamp`, `cost_cents`, `input_tokens`, `output_tokens`). The
`correlation_id` is join-compatible with event-router's `/events` and
agent-economics' `cost_events`, so a single task can be traced across services.

## Cost backfill (optional, signed)

```bash
POST /api/backfill/costs   # HMAC-signed; 503 until the backfill secret is set
```

Fills missing `cost_cents` / token counts on `task.dispatch` / `task.complete`
rows from agent-economics cost candidates. Requests must carry
`X-Metrics-Backfill-Timestamp` and `X-Metrics-Backfill-Signature`; a missing,
wrong or stale signature is refused with 401 before anything is written. Full
contract, signing example and matching rules: [backfill-endpoint.md](backfill-endpoint.md).

## Interactive API docs

FastAPI serves auto-generated docs while the app is running, at `/docs` (Swagger UI),
`/redoc` (ReDoc) and `/openapi.json`. They are behind the same bearer token as the API,
so a plain browser visit gets 401. Fetch the schema with the token instead:

```bash
curl -s -H "Authorization: Bearer $METRICS_API_TOKEN" http://localhost:8086/openapi.json
```

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
