# Bulletproof Metrics Engine: Strategic Briefing

> **Describes 1.0, not the current release (1.2.5).** This briefing, the deck
> (`bulletproof-metrics-engine-deck.pdf`) and the video (`system-overview.mp4`)
> were generated for 1.0 and have not been regenerated. Read them for the
> architecture, not for setup; the current docs are in [docs/](../docs/).
> **Ingestion in particular is out of date (since 1.2.0, 2026-10-29).** Pull ingest no longer opens the event-router
> database: there is no `immutable=1` / `mode=ro` connection, no `EVENT_ROUTER_DB`
> setting and no `:ro` mount. The engine reads the routing log through event-router's
> authenticated HTTP API (`GET /events?after_id=`). See
> [docs/ADMINISTRATOR.md](../docs/ADMINISTRATOR.md) and the [CHANGELOG](../CHANGELOG.md).
> **Not implemented:** the MAPE forecast-accuracy monitor this briefing, the deck and
> the video describe. Nothing records forecast errors, so `/api/predictions/mape`
> always reports no samples and `degraded: false`; there is nothing to monitor.

The **bulletproof-metrics-engine** is a specialized FastAPI service designed to transform raw agent task lifecycle events into actionable outcome metrics and predictive scaling forecasts. By acting as a secondary analysis layer—primarily reading from the `bulletproof-event-router`—it provides a comprehensive view of agent performance, operational costs, and future resource requirements without introducing machine learning complexity.

## Executive Summary

The engine serves as the centralized intelligence layer for agent-based systems, focusing on two primary domains:
1.  **Performance Auditing:** Calculating eight distinct outcome metrics that quantify task success, efficiency, and quality.
2.  **Predictive Operations:** Generating statistical forecasts for demand and cost to inform resource allocation and cache management.

The system is built for high reliability and low overhead, utilizing a single SQLite database with WAL (Write-Ahead Logging) and a stateless FastAPI architecture. It prioritizes data integrity through idempotent ingestion and maintains a clear separation of concerns by treating the source event stream as read-only.

---

## Detailed Analysis of Key Themes

### 1. Outcome Metric Taxonomy
The service derives eight specific metrics from task lifecycles (groups of events sharing a `correlation_id`). These metrics provide a holistic view of agent health:

| Metric | Business Value | Formula Basis |
| :--- | :--- | :--- |
| **Completion Rate** | Overall Reliability | Terminal `task.complete` vs. all terminal states. |
| **Time-to-Resolution (TTR)** | Operational Speed | Seconds between `task.dispatch` and terminal state. |
| **First-Pass Rate** | Accuracy/Efficiency | Percentage of completed lifecycles with zero retries. |
| **Rework Frequency** | Stability Analysis | Mean number of `task.retry` events per completion. |
| **Quality Trend** | Output Standards | Daily average of the `quality_score` field. |
| **Recovery Rate** | Resilience | Percentage of failed tasks that eventually reached completion. |
| **Context Efficiency** | Token Optimization | Ratio of output tokens to total tokens (input + output). |
| **Cost per Outcome** | Financial Efficiency | Total `cost_cents` divided by total completions. |

### 2. Statistical Predictive Scaling
Unlike traditional AI-driven forecasting, the engine uses **empirical statistical models** (quantiles and averages). This "no-ML" approach ensures transparency and reduces computational overhead.

*   **Demand Curves:** Identifies peaks by calculating average dispatches per hour-of-day and day-of-week based on a 30-day history window.
*   **Cost Forecasting:** Uses empirical quantiles (p25, p50, p75, p95) of hourly cost buckets to project future spending across 24-hour, 7-day, and 30-day horizons.
*   **Session Trajectories:** Projects the next task's and the next five tasks' cost from the session's average task cost, once a session has three completed tasks. There is no estimate of the session's remaining cost.
*   **Cache Pre-warming:** Identifies high-frequency agents (more than 5 calls in 7 days) to target for pre-warming at 06:00 UTC daily.

### 3. Data Integrity and Ingestion Architecture
The engine maintains a strict "Absolute Source Fidelity" posture through its dual-path ingestion:
*   **Pull Mechanism:** A background loop monitors the `bulletproof-event-router` database. It utilizes `immutable=1` and `mode=ro` flags to ensure it never interferes with the router’s operations.
*   **Push Mechanism:** An unauthenticated `/api/events/ingest` endpoint allows external producers like conductors or agents to submit lifecycle events directly.
*   **Retention Policy:** Granular `task_events` are retained for 90 days. After this window, they are rolled up into daily aggregates (`metric_rollups`) for indefinite historical tracking.

---

## Important Quotes and Context

> **"All forecasts are statistical only (empirical quantiles / averages) — there is no ML model."**
*Context: Found in HOW-TO-USE.md, this underscores the project's design philosophy of using historical data patterns rather than black-box models for predictability.*

> **"immutable=1 is required because the mount is read-only and the router runs WAL mode; a plain mode=ro connection would try to create -wal/-shm sidecars and fail."**
*Context: Found in ADMINISTRATOR.md, this highlights a critical technical requirement for operators mounting the event-router database in containerized environments.*

> **"Pricing constants are configuration, not yet applied in cost math. Metrics aggregate the cost_cents supplied on each event... Flagged here rather than silently 'fixed'."**
*Context: Found in ADMINISTRATOR.md, this serves as a warning that while pricing variables (Haiku, Sonnet, Opus) exist in the config, the engine currently relies on the cost data already embedded in the ingested events.*

> **"The service exposes no authentication or authorization of its own... Deploy behind your own network controls / ingress auth."**
*Context: A fundamental security warning in ADMINISTRATOR.md, emphasizing that the API is open by design and must be protected by the deployment environment.*

---

## Actionable Insights

### Deployment and Security Requirements
*   **Infrastructure Isolation:** Because the engine has no built-in authentication, it must be deployed within a private network or behind a reverse proxy that handles authorization.
*   **Permission Management:** The container runs as a non-root user (`uid 10001`). Host volumes for the `/data` directory must be explicitly permissioned to allow this user to write the SQLite database and JSON reports.
*   **Monitoring Forecast Health (not implemented):** The MAPE (Mean Absolute Percentage Error) monitor has no data source yet; `/api/predictions/mape` always reports no samples. Forecast accuracy is not measured.

### Operational Best Practices
*   **Manual Synchronization:** During initial setup or after a recovery, use `POST /api/sync` to force an immediate ingestion of events rather than waiting for the 60-second background loop.
*   **Backup Strategy:** Since rolled-up metrics are kept indefinitely, periodic backups of the SQLite database are essential. Use the `sqlite3 .backup` command to ensure sidecar files (`-wal`, `-shm`) are captured correctly.
*   **Volume Mounting:** When using the pull mechanism, the `EVENT_ROUTER_DB` must be mounted as read-only (`:ro`) to maintain the security posture and prevent accidental write attempts.

### Troubleshooting Workflow
*   **Zero-Metric States:** If the dashboard remains empty, verify that the `category.type` of events in the router database matches the engine's internal taxonomy (e.g., `agent.dispatch` mapping to `task.dispatch`).
*   **Trajectory Failures:** If session trajectories are inactive, ensure the session has completed the `SESSION_TRAJECTORY_MIN_TASKS` (default 3). The API provides a field indicating how many more tasks are required before the projection activates.