# Briefing Document: bulletproof-metrics-engine 1.3.0

This document describes bulletproof-metrics-engine 1.3.0 in Bulletproof suite v1.0.0, released 2026-11-28, public at github.com/BulletproofSoftwareAI/bulletproof-metrics-engine, open for anyone to install.

---

## Executive Summary

**bulletproof-metrics-engine** is a specialized FastAPI service within the Bulletproof software suite that converts agent and task lifecycle event streams into actionable outcome metrics and empirical predictive scaling forecasts. Designed to operate alongside `bulletproof-event-router` (version 1.1.0 or later), the engine ingests system events, calculates operational health and efficiency metrics, rolls up historical task records, builds demand curves, and generates cost projections. It also serves an interactive single-page HTML dashboard backed by Chart.js.

Version 1.3.0 introduces crucial security review fixes tagged on 2026-11-10. This minor release enforces bearer token authentication (`Authorization: Bearer <METRICS_API_TOKEN>`) across all HTTP API endpoints except health checks, the static dashboard shell, and the HMAC-signed cost backfill endpoint. Furthermore, default run commands now restrict host publishing strictly to loopback (`127.0.0.1:8086`), strict input validation boundaries are enforced on direct event ingestion, and malformed ISO timestamps are safely handled without causing database corruption or upstream API outages.

---

## Key Themes Analysis

### 1. Architectural Purpose and System Overview
`bulletproof-metrics-engine` operates as the telemetry aggregation and analytical engine for agentic workflows. It translates low-level execution signals into two distinct functional domains:
*   **Outcome Metrics:** High-level performance indicators summarizing system success, speed, retry overhead, quality, token usage, and unit cost per completed task.
*   **Predictive Scaling:** Statistical forecasting tools that project hourly/weekly workload volume, estimate future token expenses, project multi-task session trajectories, and identify candidate agent types for cache pre-warming.

```
┌────────────────────────────────┐
│  bulletproof-event-router      │  GET /events?after_id=
│  (:8085)                       ├────────────────────────┐
└────────────────────────────────┘                        │
                                                          ▼
┌────────────────────────────────┐       ┌────────────────────────────────┐
│  External Push Producers       │       │  bulletproof-metrics-engine    │
│  (Conductor, Agents)           ├──────►│  (:8086)                       │
└────────────────────────────────┘       └────────────────────────────────┘
    POST /api/events/ingest
```

#### Event Taxonomy and Mapping
The engine accepts events via background pulling from `bulletproof-event-router` or direct push ingestion via `POST /api/events/ingest`. Event lifecycles are evaluated per `correlation_id`. The taxonomy maps router events to internal representations:

| Router `category.type` | Internal `event_type` | Operational Definition |
| :--- | :--- | :--- |
| `agent.dispatch` | `task.dispatch` | Task dispatched to an agent |
| `agent.complete` | `task.complete` | Task completed successfully (terminal) |
| `agent.fail` | `task.fail` | Task failed execution (terminal if not retried) |
| `agent.retry` | `task.retry` | Task re-attempted after failure |
| `agent.escalate` | `task.escalate` | Task escalated to manual/higher tier (terminal) |
| `agent.validate` | `task.validate` | Intermediate validation check |
| `governance.gate_pass` | `gate.pass` | Governance policy check passed |
| `governance.gate_fail` | `gate.fail` | Governance policy check failed |
| `recovery.recovery_attempt` | `recovery.attempt` | System recovery loop initiated |
| `recovery.recovery_outcome` | `recovery.outcome` | Result of recovery attempt |
| `cost.recorded` | `cost.recorded` | Discrete token/financial cost measurement |

---

### 2. Ingestion Infrastructure and Operational Mechanics

The engine features dual ingestion pipelines designed for resilience and idempotency.

#### Pull Ingestion (from `bulletproof-event-router`)
*   **HTTP Decoupling:** The engine **never** opens the router's SQLite database directly. It communicates exclusively over the router's HTTP API (`GET /events?after_id=<cursor>&limit=<n>`) using bearer authentication (`EVENT_ROUTER_TOKEN` or `EVENT_ROUTER_TOKEN_FILE`).
*   **Cursor Persistence:** The synchronization high-water mark (`last_router_id`) is stored in `sync_state` within the same transaction as ingested rows, preventing duplicate processing.
*   **Batching & Backoff:** Ingests up to `EVENT_ROUTER_MAX_PAGES` (default 10) of `EVENT_ROUTER_PAGE_LIMIT` (default 500) rows per cycle (5,000 total rows max per sync). If the router is unreachable or returns HTTP errors, the background loop executes exponential backoff up to `EVENT_ROUTER_BACKOFF_MAX_SEC` (default 600s), restoring the normal interval (`AGGREGATE_INTERVAL_SEC`, default 60s) upon recovery.
*   **Malformed Row Isolation:** Non-numeric or out-of-bound metric values from router payloads are set to `NULL` without rejecting the event. Text fields (`agent_id`, `session_id`, `correlation_id`) exceeding 256 characters or containing invalid UTF-8 are truncated or set to `NULL`. Invalid `event_id` structures or malformed timestamps are logged (`[ingest] skipped router row id=<n>: <reason>`), incrementing the `skipped_rows` counter in `sync_state` while allowing the cursor to advance safely.

#### Push Ingestion (`POST /api/events/ingest`)
External components (conductors or agents) push events directly. The payload requires `event_id` and `event_type`. Numeric parameters are bound strictly to prevent database corruption:
*   `duration_ms`, `input_tokens`, `output_tokens`, `rework_count`: Integer range `0` to `2,147,483,647` (4-byte signed integer cap).
*   `cost_cents`: Float range `0.0` to `1e9`.
*   `quality_score`: Float range `0.0` to `1.0`.
*   `timestamp`: Strictly formatted ISO-8601 string (invalid values trigger an HTTP 422 error without echoing input values).

---

### 3. Design and Safety Properties

#### Asynchronous Non-Blocking Execution
All blocking SQLite database operations (ingestion syncs, hourly retention purges, backfill writes, manual sync requests) execute in dedicated worker threads via `asyncio.to_thread`. A synchronization lock prevents overlapping sync runs. Synchronous FastAPI handlers run inside the framework's thread pool, ensuring that `GET /health` remains responsive even during heavy database transactions.

#### Data Retention and Storage Schema
Data persists in a single SQLite file configured for Write-Ahead Logging (`WAL` mode) at `SQLITE_PATH` with a connection busy timeout (`SQLITE_BUSY_TIMEOUT_SEC`, default 15s).

The database contains seven core tables:
1.  `task_events`: Granular task execution logs retained for `GRANULAR_RETENTION_DAYS` (default 90 days).
2.  `metric_rollups`: Daily totals of dispatches, completions, and costs generated prior to granular purging (retained indefinitely).
3.  `forecasts`: Hourly cost forecasts cached for fast retrieval; purged past 90 days.
4.  `prewarm_runs`: Reserved schema table for cache pre-warm history.
5.  `prediction_quality`: Reserved schema table for error metric evaluation.
6.  `digest_reports`: Historical weekly outcome summary reports and JSON artifact paths.
7.  `sync_state`: Ingestion cursors (`last_router_id`, `last_event_id`) and operational skip counters (`skipped_rows`).

#### Security Posture
*   **Non-Root Container Containerization:** The official Docker container builds on `python:3.12-slim` (Debian 13) and executes as unprivileged `appuser` (uid 10001). `pip`, `setuptools`, and `wheel` are removed post-install to minimize vulnerability surfaces.
*   **Base OS Risk Management:** Unfixed Debian base image vulnerabilities are formally documented and tracked in `docs/SECURITY-ACCEPTED-RISK.md` (45 accepted HIGH OS-level findings, 0 application or Python package vulnerabilities).
*   **Constant-Time Token Verification:** The shared bearer token (`METRICS_API_TOKEN`) is evaluated in constant time to prevent timing attacks. It is never logged and is rejected if passed via URL query strings.
*   **Dashboard Fragment Auth:** The dashboard shell (`/`) retrieves its authentication context from browser location fragments (`/#token=<token>`). The JavaScript client stores the key in tab-scoped session storage, strips the fragment from the address bar, and attaches it as a Bearer header during background polling.

---

### 4. Installation, Dependencies, and Operational Deployment

#### Runtime Dependencies
`bulletproof-metrics-engine` requires **Python 3.12**. Direct runtime packages declared in `requirements.txt` are:
*   `fastapi` (0.140.7) — Web framework
*   `starlette` (1.3.1) — Underpinning ASGI toolkit
*   `uvicorn[standard]` (0.34.0) — ASGI application server
*   `httpx` (0.28.1) — HTTP client for pull ingestion
*   `pyyaml` (6.0.2) — Transitive dependency pin for Uvicorn
*   `jinja2` (3.1.6) — Dashboard template rendering (includes patch for CVE-2025-27516)
*   `pydantic` (2.10.4) — Request model validation

#### Local Python Deployment
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export SQLITE_PATH=./metrics.sqlite
export EVENT_ROUTER_URL=http://localhost:8085
export EVENT_ROUTER_TOKEN_FILE=/path/to/event-router-token
export METRICS_API_TOKEN="$(openssl rand -hex 32)"

uvicorn app.main:app --host 127.0.0.1 --port 8086
```

#### Docker Deployment
Container deployments require mounting host storage writable by UID 10001:
```bash
docker build -t bulletproof-metrics-engine .

docker run -p 127.0.0.1:8086:8086 --network bulletproof \
  -e METRICS_API_TOKEN \
  -e EVENT_ROUTER_URL=http://event-router:8085 \
  -e EVENT_ROUTER_TOKEN_FILE=/run/secrets/event_router_token \
  -v /path/to/event-router-token:/run/secrets/event_router_token:ro \
  -v "$(pwd)/data:/data" \
  bulletproof-metrics-engine
```

---

### 5. API Usage, Outcome Metrics, and Predictive Scaling

All protected endpoints require the HTTP header `Authorization: Bearer $METRICS_API_TOKEN`.

#### Outcome Metrics (`GET /api/outcomes` & `GET /api/outcomes/{metric}`)
Supported time windows (`period` query parameter): `24h`, `7d` (default), or `30d`.

```
           [Total Completed Lifecycles]
Completion Rate = ──────────────────────────────────────────────────
                  [Completed] + [Failed] + [Escalated Lifecycles]

           Sum(output_tokens)
Context Efficiency = ───────────────────────────────────────────────
                     Sum(input_tokens) + Sum(output_tokens)
```

1.  **`completion_rate`**: Proportion of lifecycles ending in `task.complete` versus terminal failure (`task.fail`, `task.escalate`).
2.  **`ttr` (Time To Resolution)**: Duration between `task.dispatch` and terminal event. Returns median, p95, mean, and sample size.
3.  **`first_pass_rate`**: Percentage of completed lifecycles executed with zero retries.
4.  **`rework_frequency`**: Average count of `task.retry` events per completed lifecycle.
5.  **`quality_trend`**: Daily average `quality_score`. For pulled router events, this evaluates to 1.0 for successful delivery and 0.0 otherwise.
6.  **`recovery_rate`**: Proportion of tasks that experienced at least one `task.fail` but ultimately achieved `task.complete`.
7.  **`context_efficiency`**: Ratio of output tokens to total tokens (`output / (input + output)`).
8.  **`cost_per_outcome`**: Total cost in cents and USD incurred by completed lifecycles divided by successful completions.

#### Statistical Predictions (`GET /api/predictions/*`)
Forecasts utilize empirical quantiles and historical averages (no machine learning algorithms):
*   **Cost Forecasts (`/api/predictions/cost?horizon={24h|7d|30d}`):** Groups historical expenses into hourly buckets across lookback windows (7 days for 24h forecast, 30 days for 7d forecast, 90 days for 30d forecast). Calculates p25, p50, p75, and p95 quantiles multiplied by total horizon hours.
*   **Demand Curves (`/api/predictions/demand/hourly`, `/api/predictions/demand/weekly`):** Aggregates dispatch averages by hour-of-day and day-of-week over `HISTORY_DAYS_FOR_DEMAND_CURVE` (default 30 days).
*   **Session Trajectories (`/api/predictions/session/{session_id}`):** Requires at least `SESSION_TRAJECTORY_MIN_TASKS` (default 3) completed tasks in a session to project the cost for the next task ($1\times\text{avg}$) and next 5 tasks ($5\times\text{avg}$).
*   **Cache Pre-warm Targeting (`/api/predictions/prewarm`):** Identifies agent types called more than 5 times in the preceding 7 days to prioritize prompt caching.

#### Signed Cost Backfill (`POST /api/backfill/costs`)
Allows external bridge processes (such as `runtime/bridge-daemon.py`) to backfill missing cost/token metrics onto `task.dispatch` and `task.complete` records from economic telemetry.
*   **Authentication:** Requires HMAC-SHA256 signature generated over `<timestamp>.<raw_body>` using `METRICS_BACKFILL_HMAC_SECRET`. Headers: `X-Metrics-Backfill-Timestamp` (within ±300s skew) and `X-Metrics-Backfill-Signature`.
*   **Matching Rules:** Evaluates unfilled events within an interior eligible window (`[start + 60s, end - 60s]`). Matches candidate sessions within a 60-second timestamp delta.
*   **Status:** Endpoint returns HTTP 503 if `METRICS_BACKFILL_HMAC_SECRET` is left unset.

---

### 6. Configuration Surface and System Administration

All configuration parameters are defined in `app/config.py` and read from environment variables.

| Environment Variable | Default Value | Administrative Purpose |
| :--- | :--- | :--- |
| `SQLITE_PATH` | `/data/metrics.sqlite` (or `./data/metrics.sqlite`) | Primary SQLite database file location |
| `METRICS_API_TOKEN` | *(unset)* | Shared Bearer token for API access (Required for operation) |
| `API_MAX_BODY_BYTES` | `65536` | Maximum allowed request body byte limit on push routes |
| `EVENT_ROUTER_URL` | `http://localhost:8085` | Base HTTP endpoint for router pull ingest (empty disables pull) |
| `EVENT_ROUTER_TOKEN` | *(unset)* | Bearer auth token for accessing event-router |
| `EVENT_ROUTER_TOKEN_FILE` | *(unset)* | File path containing event-router bearer token |
| `EVENT_ROUTER_TIMEOUT_SEC` | `5` | Request timeout per event-router HTTP call |
| `EVENT_ROUTER_PAGE_LIMIT` | `500` | Target rows returned per router page pull (max 1000) |
| `EVENT_ROUTER_MAX_PAGES` | `10` | Maximum pages processed per sync iteration |
| `EVENT_ROUTER_BACKOFF_MAX_SEC` | `600` | Upper limit for exponential error retry backoff |
| `AGGREGATE_INTERVAL_SEC` | `60` | Schedule interval between background pull syncs |
| `GRANULAR_RETENTION_DAYS` | `90` | Purge cutoff limit for detailed event records |
| `RETENTION_INTERVAL_SEC` | `3600` | Schedule interval for retention and rollup execution |
| `SQLITE_BUSY_TIMEOUT_SEC` | `15` | Database file lock timeout setting |
| `METRICS_BACKFILL_HMAC_SECRET` | *(unset)* | HMAC secret key enabling `/api/backfill/costs` |
| `BACKFILL_MAX_BODY_BYTES` | `1048576` | Maximum size cap for cost backfill payloads |
| `BACKFILL_SIGNATURE_MAX_SKEW_SEC` | `300` | Max timestamp drift for HMAC backfill requests |
| `HISTORY_DAYS_FOR_DEMAND_CURVE` | `30` | Historical day window analyzed for demand curves |
| `SESSION_TRAJECTORY_MIN_TASKS` | `3` | Completion threshold required for session projections |
| `MAPE_DEGRADATION_THRESHOLD_PCT` | `40.0` | Configured degradation threshold for MAPE alerts |
| `CACHE_PREWARM_HOUR` | `6` | Daily UTC hour for logging pre-warm agent targets |
| `DASHBOARD_REFRESH_SEC` | `30` | Client polling interval value sent to dashboard UI |

---

### 7. What is New in Version 1.3.0

Version 1.3.0 implements systemic security and stability enhancements resulting from the 2026-11-10 organizational security audit:

1.  **Mandatory Shared Bearer Token Authentication (Breaking Change):**
    *   Every API endpoint under `/api/*` now requires an `Authorization: Bearer <METRICS_API_TOKEN>` header.
    *   If `METRICS_API_TOKEN` is not configured on the server, protected routes fail closed with HTTP 503 (`API disabled`).
    *   Invalid tokens return HTTP 401.
    *   Exempted paths: `GET /health`, the dashboard shell `GET /`, static assets under `/static/`, and the independently signed `/api/backfill/costs`.
2.  **Loopback Interface Binding:**
    *   Standard operational instructions and documentation commands now bind Uvicorn strictly to loopback (`127.0.0.1:8086`) rather than binding to all network interfaces (`0.0.0.0`).
3.  **Ingestion Request Bounds & Timestamp Enforcement:**
    *   Direct ingestion payloads (`POST /api/events/ingest`) exceeding `API_MAX_BODY_BYTES` (default 64 KiB) receive an HTTP 413 error.
    *   Text fields are capped at 256 characters.
    *   Timestamps must be valid ISO-8601 strings. Non-ISO timestamps are rejected immediately with HTTP 422, resolving a critical defect where malformed push timestamps caused downstream 500 internal server errors across demand curves, predictions, and dashboard rendering.
4.  **CodeQL Static Analysis Integration:**
    *   Updated workflow checks if repository accessibility environment variables (`CODEQL_ON_PRIVATE`) are enabled to prevent build failures during static security analysis runs.

---

## Important Quotes with Context

> *"Outcome metrics + predictive scaling from your event stream."*
> — **README.md & OVERVIEW.md**
> **Context:** Establishes the core mission of `bulletproof-metrics-engine`. It highlights that the engine does not merely store logs; it converts raw task lifecycle telemetry into executive operational metrics and operational scaling signals.

> *"This release breaks every existing caller of the API until a token is configured; read the next section before upgrading."*
> — **CHANGELOG.md (Version 1.3.0 Release Notes)**
> **Context:** Explicitly warns system administrators regarding the breaking authentication changes introduced in version 1.3.0. Upgrading installations without supplying `METRICS_API_TOKEN` immediately causes all metrics endpoints to return HTTP 503.

> *"The HTTP API now requires a shared token (breaking). Every route except GET /health, the dashboard page, /static/ and the HMAC-signed backfill needs Authorization: Bearer <METRICS_API_TOKEN>... Before, every read and write route was open to any host that could reach the port."*
> — **CHANGELOG.md (Security Section)**
> **Context:** Explains the security vulnerability present in pre-1.3.0 releases where API routes were fully exposed to any network entity capable of reaching port 8086, justifying the breaking token requirement.

> *"The engine never opens the event-router database. event-router 1.1.0+ is the single opener of its SQLite file; every other process reads through its API."*
> — **ADMINISTRATOR.md (Ingestion Internals)**
> **Context:** Clarifies the architectural decoupling enforced in version 1.2.0+. Previous iterations attempted direct SQLite WAL read-access (`mode=ro&immutable=1`), which led to torn or stale reads. Version 1.3.0 strictly uses HTTP-based API streaming.

> *"All forecasts are statistical only (empirical quantiles / averages) — there is no ML model."*
> — **HOW-TO-USE.md (Predictions Section)**
> **Context:** Defines the underlying methodology of the predictive scaling subsystem. Operational managers are advised that forecasts rely on transparent empirical calculations (p25–p95 historical distributions) rather than black-box machine learning models.

---

## Actionable Insights

### Operational & Deployment Recommendations
1.  **Configure `METRICS_API_TOKEN` Immediately Upon Upgrade:**
    Generate a cryptographically secure 256-bit token (e.g., `openssl rand -hex 32`) and inject it into the engine's environment. Update all agent conductors, ingest scripts, and dashboards to send the `Authorization: Bearer` header.
2.  **Verify Loopback and Proxy Topologies:**
    Because default startup flags publish strictly to `127.0.0.1:8086`, external microservices requiring metrics access must either reside on a shared user-defined Docker network (`--network bulletproof`) or route traffic through a TLS-terminating reverse proxy (e.g., NGINX, Traefik).
3.  **Establish Active Storage Backups:**
    Because SQLite is configured in WAL mode, active snapshot backups must be taken using the official SQLite backup API (`sqlite3 metrics.sqlite ".backup 'backup.sqlite'"`) or by stopping the container service before copying `metrics.sqlite`, `metrics.sqlite-wal`, and `metrics.sqlite-shm`.

### Integration & Configuration Guidelines
1.  **Deploy Behind Authenticated Networks:**
    The service relies on a single, global API token without granular Role-Based Access Control (RBAC). The engine must be hosted inside isolated network segments or protected behind ingress proxies that enforce fine-grained client identity verification.
2.  **Set HMAC Secrets for Economic Backfills:**
    If using the `agent-economics` backfill pipeline, define `METRICS_BACKFILL_HMAC_SECRET` on both the metrics engine and the caller daemon (`runtime/bridge-daemon.py`). Ensure system clocks are synchronized within 300 seconds to prevent signature rejection.
3.  **Account for Known System Gaps:**
    *   **MAPE Forecast Monitoring:** The `/api/predictions/mape` route and dashboard card currently return `null` values because error tracking tables (`prediction_quality`) are unwritten. Do not rely on automated forecast degradation alerts.
    *   **Model Pricing Overrides:** The pricing parameters (`PRICING_HAIKU_*`, `PRICING_SONNET_*`, `PRICING_OPUS_*`) are configuration placeholders and are not currently applied to recompute raw event costs. Cost metrics aggregate the `cost_cents` explicit payload field directly.
    *   **Rollup APIs:** The `metric_rollups` table stores long-term purge totals, but no external HTTP API endpoint currently exposes these rows.