# Overview — bulletproof-metrics-engine

**Outcome metrics + predictive scaling from your event stream.**

`bulletproof-metrics-engine` is a small [FastAPI](https://fastapi.tiangolo.com/)
service that turns a stream of agent/task lifecycle events into two things:

1. **Outcome metrics** — how well work is actually getting done (completion,
   time-to-resolution, first-pass rate, rework, quality trend, recovery, context
   efficiency, cost per outcome).
2. **Predictive scaling** — statistical (no ML) forecasts of demand and cost, plus
   cache pre-warm targeting. (A forecast-accuracy (MAPE) monitor is not
   implemented yet; see below.)

It is designed to sit next to
[bulletproof-event-router](https://github.com/BulletproofSoftwareAI/bulletproof-event-router),
read that router's routing log through the router's authenticated HTTP API, and
expose JSON APIs plus an HTML
dashboard. Every integration point is environment-configurable, so it can also be
fed directly by any producer that POSTs task lifecycle events.

## Where it fits

```
                 ┌────────────────────────┐
  agents /       │  bulletproof-event-     │   routing_log
  conductor ───► │  router  (:8085)        │──────────────┐
                 └────────────────────────┘  GET /events  │
                                                ?after_id= │
                                                           ▼
                                          ┌─────────────────────────────┐
   external      POST /api/events/ingest  │ bulletproof-metrics-engine  │
   producers ──────────────────────────► │  (:8086)                    │
                                          │   • ingest + retention      │
                                          │   • outcome metrics         │
                                          │   • forecasts               │
                                          │   • dashboard + JSON APIs   │
                                          └─────────────────────────────┘
```

The engine ingests events two ways:

- **Pull** — a background loop reads new rows from the event-router routing log
  (`GET {EVENT_ROUTER_URL}/events?after_id=`, with the router token) every
  `AGGREGATE_INTERVAL_SEC`, mapping
  the router's `category.type` events into an internal task-lifecycle taxonomy.
- **Push** — external producers (e.g. conductor, agents) can `POST` task
  lifecycle events directly to `/api/events/ingest`.

## Data model

Everything is persisted in a single SQLite database (`SQLITE_PATH`). The core
tables are:

| Table | Purpose |
|-------|---------|
| `task_events` | Granular task lifecycle events (90-day retention by default). |
| `metric_rollups` | Daily dispatch/complete/cost totals added when granular events are purged (indefinite retention; no API reads it yet). |
| `forecasts` | Cost forecasts (p25/p50/p75/p95 + confidence): at most one row per horizon per hour, purged after `GRANULAR_RETENTION_DAYS`. |
| `prewarm_runs` | Reserved: in the schema but never written. |
| `prediction_quality` | Reserved for forecast-vs-actual error samples; read by `/api/predictions/mape`, never written. |
| `digest_reports` | Weekly outcome-digest report bodies + artifact paths. |
| `sync_state` | Last-seen event-router cursor (makes pull ingestion idempotent). |

A `task_event` carries: `event_id`, `correlation_id`, `session_id`, `agent_id`,
`tier`, `event_type`, `timestamp`, `duration_ms`, `cost_cents`, `input_tokens`,
`output_tokens`, `rework_count`, `quality_score`, and an arbitrary JSON payload.

The event taxonomy (`event_type`) covers the task lifecycle:
`task.dispatch`, `task.complete`, `task.fail`, `task.retry`, `task.escalate`,
`task.validate`, `gate.pass`, `gate.fail`, `recovery.attempt`,
`recovery.outcome`, and `cost.recorded`. A **lifecycle** is the set of events
sharing one `correlation_id`; metrics are computed per lifecycle.

For events pulled from event-router, `quality_score` is 1.0 when at least one
delivery succeeded and 0.0 otherwise, `duration_ms` is the router's routing latency,
`tier` is empty and `rework_count` is 0. Pushed events carry whatever the producer sends.

## Outcome metrics

Eight metrics, all derived from `task_events`. See
[HOW-TO-USE.md](HOW-TO-USE.md) for the exact formulas and API shapes.

| Metric | What it answers |
|--------|-----------------|
| `completion_rate` | % of tasks that ended in `task.complete` (vs fail/escalate). |
| `ttr` | Time-to-resolution: dispatch → terminal state (median, p95, mean). |
| `first_pass_rate` | % of completed tasks that had zero retries. |
| `rework_frequency` | Mean retry count per completed task. |
| `quality_trend` | Average `quality_score` per day over the window (for events pulled from event-router, the delivery-success rate; see below). |
| `recovery_rate` | % of tasks that failed at least once but eventually completed. |
| `context_efficiency` | `output_tokens / (input_tokens + output_tokens)`. |
| `cost_per_outcome` | `sum(cost_cents) / count(task.complete)`. |

## Predictive scaling

Purely statistical — empirical quantiles and averages over historical events, no
machine learning:

- **Demand curves** — average dispatches per hour-of-day and per day-of-week.
- **Cost forecast** — 24h / 7d / 30d horizons via empirical quantiles
  (p25/p50/p75/p95) of hourly cost buckets; the latest forecast per horizon per
  hour is stored with a confidence proportional to sample count.
- **Session trajectory** — once a session has `SESSION_TRAJECTORY_MIN_TASKS`
  completions, projects the next task's and next five tasks' cost from the
  session's average so far.
- **Cache pre-warm targets** — the highest-frequency `agent_id`s over the last
  7 days, computed on request (`/api/predictions/prewarm`); a daily job at
  `CACHE_PREWARM_HOUR` computes them and logs how many. Nothing is stored or sent.

**Not implemented:** the MAPE monitor. `/api/predictions/mape` averages
`prediction_quality` rows, but nothing writes that table, so it always reports
`mape_pct: null`, `samples: 0`, `degraded: false`.

## What this repo is **not**

- It does not train or run ML models — forecasts are statistical only.
- It does not open the event-router database at all; it reads the router's API.
- It has no per-user accounts or roles: the API is guarded by one shared bearer token
  (`METRICS_API_TOKEN`; every route except `/health`, the dashboard page `/`,
  `/static/*` and the HMAC-signed backfill answers 503 until it is set). It speaks plain
  HTTP, so keep it on loopback or behind a TLS-terminating ingress (see
  [ADMINISTRATOR.md](ADMINISTRATOR.md#security-posture)).

## Contents of this repo

```
app/
  main.py            FastAPI app: routes, background loops, lifespan
  api_auth.py        Shared bearer-token gate (METRICS_API_TOKEN)
  config.py          Env-driven configuration
  db.py              SQLite schema + connection/transaction helpers
  ingest.py          Pull-from-router + push ingestion
  backfill.py        Cost backfill request model + matching
  hmac_auth.py       HMAC signature check for the backfill endpoint
  collectors/
    outcome.py       outcome metrics
    prediction.py    forecasts
  reports.py         Weekly digest generation
  retention.py       90-day granular purge + roll-up
  templates/
    dashboard.html   HTML dashboard (Chart.js)
tests/               pytest suite (conftest.py + 14 test modules; the live
                     router tests need an event-router checkout, see INSTALL.md)
Dockerfile           python:3.12-slim, runs as non-root appuser
compose.yaml         standalone install: one container, push ingest, port 8086
.github/workflows/ci.yml       compile + pytest CI
.github/workflows/codeql.yml   CodeQL static analysis
```

## Documentation index

- [INSTALL.md](INSTALL.md) — install and run (local + Docker).
- [HOW-TO-USE.md](HOW-TO-USE.md) — every endpoint, metric formula, and example.
- [ADMINISTRATOR.md](ADMINISTRATOR.md) — configuration, operations, retention, security.
- [SBOM.md](SBOM.md) — software bill of materials.
- [scan/scan-report.md](scan/scan-report.md) — security scan results.

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
