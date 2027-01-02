# Administrator Guide — bulletproof-metrics-engine

Operational reference for running the metrics engine: configuration, storage,
retention, background loops, security posture, and troubleshooting.

## Configuration (environment variables)

All configuration lives in [`app/config.py`](../app/config.py) and is read from the
environment. Defaults are container-oriented.

| Var | Default | Purpose |
|-----|---------|---------|
| `SQLITE_PATH` | `/data/metrics.sqlite` if `/data` is writable (the container), else `./data/metrics.sqlite` | Metrics database file. An explicit value always wins. |
| `EVENT_ROUTER_URL` | `http://localhost:8085` | event-router API base. Pull ingest reads `GET /events?after_id=N` here. Set it to an empty string to turn pull ingest off. Compose stacks typically set `http://event-router:8085`. |
| `METRICS_API_TOKEN` | *(unset)* | Shared token for this service's HTTP API (`Authorization: Bearer`). Read on every request; never logged. Unset = protected routes answer 503. |
| `API_MAX_BODY_BYTES` | `65536` | Largest request body accepted on the token-protected POST routes (413 above it). |
| `EVENT_ROUTER_TOKEN` | *(unset)* | The router's shared token (event-router's `EVENT_ROUTER_TOKEN`), sent as `Authorization: Bearer`. Read on every sync; never logged. |
| `EVENT_ROUTER_TOKEN_FILE` | *(unset)* | Path to a file holding the token, used when `EVENT_ROUTER_TOKEN` is unset (e.g. a Docker/Kubernetes secret mount). |
| `EVENT_ROUTER_TIMEOUT_SEC` | `5` | Connect/read timeout per router request. |
| `EVENT_ROUTER_PAGE_LIMIT` | `500` | Rows per `GET /events` page (router maximum 1000). |
| `EVENT_ROUTER_MAX_PAGES` | `10` | Pages read per sync; the next sync continues from the cursor. |
| `EVENT_ROUTER_BACKOFF_MAX_SEC` | `600` | Longest wait between syncs while the router is failing. |
| `AGGREGATE_INTERVAL_SEC` | `60` | Interval between event-router pull syncs (seconds). The roll-up runs in the retention loop instead (`RETENTION_INTERVAL_SEC`). |
| `GRANULAR_RETENTION_DAYS` | `90` | Age after which granular `task_events` are rolled up and purged. |
| `RETENTION_INTERVAL_SEC` | `3600` | Interval of the retention/roll-up loop (seconds). |
| `SQLITE_BUSY_TIMEOUT_SEC` | `15` | SQLite busy timeout applied to every metrics-DB connection. |
| `METRICS_BACKFILL_HMAC_SECRET` | *(unset)* | Shared secret for `POST /api/backfill/costs`. Unset/empty → endpoint answers 503 (off). Read per request; never stored on `Config`. |
| `BACKFILL_MAX_BODY_BYTES` | `1048576` | Maximum backfill request body (bytes); larger → 413. |
| `BACKFILL_SIGNATURE_MAX_SKEW_SEC` | `300` | Maximum age/future skew of the backfill timestamp header. |
| `HISTORY_DAYS_FOR_DEMAND_CURVE` | `30` | History window for the hourly/weekly demand curves. Cost forecasts use fixed lookbacks: 24h→7 d, 7d→30 d, 30d→90 d. |
| `SESSION_TRAJECTORY_MIN_TASKS` | `3` | Minimum completed tasks before a session trajectory is projected. |
| `MAPE_DEGRADATION_THRESHOLD_PCT` | `40.0` | A mean forecast error above this flags the forecasts as `degraded`. |
| `CACHE_PREWARM_HOUR` | `6` | UTC hour the daily pre-warm job computes the targets and logs their count. |
| `DASHBOARD_REFRESH_SEC` | `30` | Dashboard polling interval (seconds), advertised in `/api/dashboard` and used by the page. |

Bind host and port are uvicorn command-line flags (`--host`, `--port`; the image
uses `0.0.0.0:8086` inside the container, so publish it with
`-p 127.0.0.1:8086:8086`), not environment variables.

## Storage

- A single SQLite database at `SQLITE_PATH`, opened in **WAL** journal mode.
- The schema (see [`app/db.py`](../app/db.py)) is created idempotently on startup.
- Tables: `task_events`, `metric_rollups`, `forecasts`, `prediction_quality`,
  `digest_reports`, `sync_state`. See
  [OVERVIEW.md](OVERVIEW.md) for what each holds. A database made by 1.4.0 or earlier also has an empty
  `prewarm_runs` table. Nothing uses it, and the service leaves it alone.
- Weekly-digest JSON artifacts are written under `<SQLITE_PATH dir>/reports/`.

**Backups:** stop the service (or snapshot at a quiet moment) and copy
`metrics.sqlite` plus its `-wal`/`-shm` sidecars, or use `sqlite3 metrics.sqlite
".backup 'backup.sqlite'"`. Aggregate rollups are retained indefinitely, so a
lost granular window past `GRANULAR_RETENTION_DAYS` is not recoverable — back up
before long outages if the granular data matters.

## Background loops

Three asyncio loops are started in the app lifespan and cancelled on shutdown:

1. **ingest** (`_ingest_loop`) — every `AGGREGATE_INTERVAL_SEC`, calls
   `ingest.sync_from_router()`. No-op when `EVENT_ROUTER_URL` is empty. While the
   router is unreachable, slow or refusing the token, the loop logs one line per
   attempt and doubles its wait per consecutive failure, up to
   `EVENT_ROUTER_BACKOFF_MAX_SEC`; the first success restores the normal interval.
2. **retention** (`_retention_loop`) — every `RETENTION_INTERVAL_SEC` (default hourly), calls
   `retention.purge_old_granular()`: adds the daily `task.dispatch`,
   `task.complete` and cost totals of the events past the cutoff to
   `metric_rollups` (a day purged across several passes accumulates into one
   row), then deletes granular `task_events`, stored `forecasts` and their accuracy
   samples older than `GRANULAR_RETENTION_DAYS`. Before the purge it calls
   `prediction.score_forecasts()`, which compares the ended forecasts with the
   actual cost and corrects earlier scores. This reads all stored cost events of those
   periods into memory: with a million of them the pass used up to about 375 MB, so a
   container memory limit should leave room for that.
3. **prewarm** (`_prewarm_loop`) — computes cache pre-warm targets once daily at
   `CACHE_PREWARM_HOUR` UTC and logs how many there are. Nothing is stored or
   sent; fetch the list from `GET /api/predictions/prewarm`.

All blocking SQLite work in these loops (and in `POST /api/sync` and the backfill
handler) runs in worker threads via `asyncio.to_thread`, so `/health` and the APIs
stay responsive during a long sync. A lock serialises the ingest loop and
`POST /api/sync` so two syncs never overlap.

> The prewarm loop schedules the next run with a `timedelta(days=1)` roll-forward
> (not `replace(day=day+1)`) to avoid month-end date errors, and on error sleeps
> 60s before retrying so a fault can never hot-spin the loop. Both are deliberate
> hardening choices recorded in the code comments.

## Ingestion internals

- **The engine never opens the event-router database.** event-router 1.1.0+ is
  the single opener of its SQLite file; every other process reads through its
  API. Each sync calls `GET {EVENT_ROUTER_URL}/events?after_id=<cursor>&limit=<n>`
  with `Authorization: Bearer <token>` and receives
  `{"events": [<routing_log row>, ...], "count": n}`, oldest first. (Releases
  before 1.2.0 opened the file with `mode=ro&immutable=1`; on a live WAL database
  `immutable=1` skips locking and ignores the WAL, so it could read torn or stale
  data. That path is gone.)
- Numbers in a router row (`routing_latency_ms`, and `cost_cents`, `input_tokens`,
  `output_tokens` in its payload) are not validated by the router. A value that is
  not a number, is negative, non-finite or above the push-ingest bound (counts
  2,147,483,647, cost 1e9) is stored as NULL; the event itself is kept.
- Text fields are not validated by the router either. `agent_id`, `session_id`
  (payload) and `correlation_id` are stored only as strings of at most 256
  characters (an integer is stored as its decimal text); any other value (object,
  list, boolean, float, a longer string, text that is not valid UTF-8) is stored
  as NULL and the event is kept. Every router row that is not stored for being
  malformed is skipped, gets one `[ingest] skipped router row id=<n>: <reason>`
  log line, and adds one to the running total in `sync_state` key
  `skipped_rows`. That covers a row whose `event_id` (any row, mapped or not) is
  not a non-empty string of at most 256 characters in valid UTF-8 (a number,
  `""`, null, a list or an object included), a mapped row whose `timestamp` is
  not such a string of at most 64 characters, a row whose insert fails for any
  other per-row reason, and an entry with no usable `id` (not an object, or an
  `id` that is not an integer from 1 to 2^63-1, booleans included). Each row is
  inserted in its own savepoint, so a bad row never blocks its page or the
  cursor. The log lines are printed once the page commits; a database-level
  error (locked, disk I/O) rolls the page back with nothing counted, and the
  page is read again on the next sync.
- An entry with no usable `id` cannot move the cursor, so it is logged (as
  `id=?`) and counted only, and its event is not ingested. If a page holds
  nothing else, the cursor stays where it is and each later sync that reads the
  same entries logs and counts them again. A row at or below the cursor (resent
  by a router that ignores `after_id`) was examined on an earlier page: it is
  ignored, not counted, and the cursor never moves backwards.
- The cursor is the highest routing-log `id` on the page — mapped, unmapped or
  skipped, even when nothing on the page was stored — so neither a long run of
  unmapped events nor a page of malformed rows can stall ingestion. It is stored in
  `sync_state` (`last_router_id`, with that row's `event_id` in `last_event_id`) in
  the same transaction as the page's rows. A cursor left by a pre-1.2.0 release
  (`last_event_id` only) is translated once via `GET /events/{event_id}`; if the
  router has pruned that event, ingest re-reads from the oldest row and
  `INSERT OR IGNORE` skips events already stored.
- Each sync reads at most `EVENT_ROUTER_MAX_PAGES` × `EVENT_ROUTER_PAGE_LIMIT`
  rows (default 5000).
- Router failures never crash the service: connection errors, timeouts, non-200
  answers and unreadable replies are logged as `[ingest] event-router ...` and
  retried with backoff. `POST /api/sync` answers 503 with a generic message; the
  reason is in the service log.
- Requires event-router 1.1.0 or later (the `after_id` cursor and token auth).

## Security posture

- **Non-root container.** The Docker image runs as `appuser` (uid 10001). Mount
  `/data` to a location that user can write. Verify with:
  `docker run --rm --entrypoint sh <image> -c 'id -un'` → `appuser`.
- **No router database access.** The engine reads event-router only over its
  authenticated HTTP API and needs no volume from it. Keep the router token in a
  secret store and pass it as `EVENT_ROUTER_TOKEN` or `EVENT_ROUTER_TOKEN_FILE`.
- **Shared API token.** Every route needs `Authorization: Bearer <METRICS_API_TOKEN>`
  except `GET /health`, the dashboard page `GET /` (an HTML shell with no data),
  `/static/` and the signed backfill route. The token is compared in constant
  time, is not accepted in the query string, and is never logged. With
  `METRICS_API_TOKEN` unset the protected routes answer 503 (fail closed).
  Request bodies on the protected POST routes are capped at `API_MAX_BODY_BYTES`,
  text fields at 256 characters, and `timestamp` must be ISO-8601. It is one
  token for all callers, with no roles: anyone holding it can read and write.
  The service speaks plain HTTP, so **publish it on loopback (as the run commands
  do) or behind a TLS-terminating ingress** — do not expose it directly to
  untrusted networks.
- **Dashboard.** Open it as `/#token=<METRICS_API_TOKEN>`. The page script reads
  the token from the URL fragment (never sent to the server), keeps it in the
  tab's session storage, removes it from the address bar and sends it as the
  bearer header on its API calls.
- **Signed backfill.** `POST /api/backfill/costs` is the one write endpoint with
  its own auth: HMAC-SHA256 over `<timestamp>.<raw body>` with the shared backfill
  secret, within ±`BACKFILL_SIGNATURE_MAX_SKEW_SEC`, verified before the body is
  parsed or any row is written. Off (503) until the secret is set. See
  [backfill-endpoint.md](backfill-endpoint.md).
- **Pinned CI actions.** GitHub Actions in [`ci.yml`](../.github/workflows/ci.yml)
  are pinned to commit SHAs to resist mutable-tag supply-chain attacks.
- **Dashboard CDN integrity.** The dashboard's Chart.js `<script>` carries an SRI
  `integrity` hash + `crossorigin`.
- See [scan/scan-report.md](scan/scan-report.md) for the full security scan.

## Troubleshooting

| Symptom | Likely cause / action |
|---------|-----------------------|
| Metrics all zero / empty | No matching events ingested yet. Force `POST /api/sync`; confirm `EVENT_ROUTER_URL` and that router `category.type` values are in the map. |
| `[ingest] event-router unreachable` / `timed out` in logs | Router down, wrong `EVENT_ROUTER_URL`, or a network policy in the way. The loop retries with backoff; check `curl <EVENT_ROUTER_URL>/health` from the engine's host or container. |
| `[ingest] event-router refused the token (HTTP 401)` or `... is not set` | Token missing or different from the router's `EVENT_ROUTER_TOKEN`. Set `EVENT_ROUTER_TOKEN` or `EVENT_ROUTER_TOKEN_FILE`. |
| `POST /api/sync` answers 503 | Same causes as the two rows above; the service log has the reason. |
| Container cannot write DB | `/data` not writable by uid 10001. Fix host volume ownership/permissions (see the 1.1.0 upgrade note in [CHANGELOG](../CHANGELOG.md)). |
| Cost forecast returns `insufficient_data` | Fewer than 2 hourly cost buckets in the lookback window — needs more `cost_cents`-bearing events. |
| `[config] warning: these settings were removed` in logs | The environment still sets a `PRICING_*` value. It has no effect; remove it. |
| Session trajectory `active: false` | Session has fewer than `SESSION_TRAJECTORY_MIN_TASKS` completed tasks. |
| Router events ignored | Their `category.type` isn't in `EVENT_TYPE_MAP` (see [HOW-TO-USE.md](HOW-TO-USE.md)); this is by design. |

## Known gaps / notes for operators

- **Forecast accuracy covers stored forecasts only.** A forecast is stored when it is
  requested (dashboard, API or weekly digest), at most once per horizon and hour. An
  install where nobody asks for forecasts has no samples. A forecast
  is scored only while granular events cover its whole period, so the retention must be
  longer than the horizon plus the delay of one hour and the wait for the next retention
  pass: with `GRANULAR_RETENTION_DAYS=1` there is no score for 24h, with `7` none for
  7d, with `30` none for 30d. If the service is down for longer than that margin, the
  scores of that time are lost. `degraded` is a flag in the
  answer and on the dashboard; no alert is sent.
- **A forecast score can change.** Every retention pass computes it again from the events
  that are stored by then, so late events and backfilled costs count. When the start of
  the period leaves the retention time, the last score stays.
- **Cost forecasts run high when there are idle hours.** They multiply the median of
  the hours that had cost by all hours of the horizon. The accuracy value shows it.
- **Router events of older versions keep their time offset.** Up to 1.5.0 a router
  timestamp that was not in UTC was stored as received, and is compared as text. New
  events are stored in UTC.
- **Old roll-ups can be too low.** Rows of `metric_rollups` (`GET /api/rollups`)
  written by 1.2.0 and earlier hold only the last hourly slice of each day (fixed in
  1.2.1; existing rows are not recomputed).
- **`p95` on tiny samples.** Percentile helpers index into sorted lists; with only
  one or two samples they degrade gracefully to the min/single value. Treat p95 as
  meaningful only once sample counts are non-trivial.
- **No migrations.** Schema is create-if-not-exists only; there is no migration
  framework. Additive schema changes are safe; destructive ones need manual care.

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
