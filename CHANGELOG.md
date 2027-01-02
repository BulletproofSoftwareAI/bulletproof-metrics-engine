# Changelog

All notable changes to bulletproof-metrics-engine. Versions follow
[Semantic Versioning](https://semver.org/). The single version source is
`app/__init__.py` (`__version__`); FastAPI metadata and `GET /health` read it.

## Unreleased

## 1.6.0 - 2027-01-01 Cost forecasts say how accurate they were

A minor bump: a new field in the cost forecasts, one new query parameter and one new database column. No dependency change.

### Upgrade

- **By itself, at the first start:** the database gets the column `prediction_quality.forecast_id`. Nothing is deleted. Forecasts that are
  already stored are compared with the actual cost at the first hourly pass, so the accuracy card can show numbers after about an hour.
- **To do, for a Compose install:** run this in the folder of your `compose.yaml` (on macOS, write `shasum -a 256` for `sha256sum`). It
  replaces `compose.yaml`, so carry over your own changes to that file. The data volume and `.env` stay.

  ```bash
  base=https://github.com/BulletproofSoftwareAI/bulletproof-metrics-engine/releases/download/v1.6.0
  curl -fsSLO "$base/bulletproof-metrics-engine-docker-compose.yml"
  curl -fsSLO "$base/SHA256SUMS"
  sha256sum -c --ignore-missing SHA256SUMS &&
    mv bulletproof-metrics-engine-docker-compose.yml compose.yaml &&
    docker compose up -d
  ```

- **To do, for an install from source or a self-built image:** `git fetch --tags && git checkout v1.6.0`, then restart the service or build
  the image again.
- **The `compose.yaml` in the repository still starts 1.5.0.** The file attached to the release starts 1.6.0.
- **Check your callers and limits:** `start` and `end` of `GET /api/rollups` must be `YYYY-MM-DD`; remove `PRICING_*` settings that the log
  names; a container memory limit needs room for the hourly pass (about 375 MB with a million cost events).
- **To go back to 1.5.0**, start the `compose.yaml` of the 1.6.0 tag, which names the 1.5.0 image. 1.5.0 ignores the new column. Scores
  that exist stay stored, but 1.5.0 counts a period without cost as 0% error, so its average error can be lower than the one
  1.6.0 shows. For an install from source: `git checkout v1.5.0`, then restart the service or build the image again. For Compose:

  ```bash
  curl -fsSLO https://raw.githubusercontent.com/BulletproofSoftwareAI/bulletproof-metrics-engine/v1.6.0/compose.yaml &&
    docker compose up -d
  ```

### Added

- **Cost forecasts say how accurate they were.** Once the period of a stored forecast has ended, it is compared with the actual cost.
  `/api/predictions/mape`, the dashboard card and the new `accuracy` field of each cost forecast show the mean error; they used to show
  no value. `/api/predictions/mape` accepts `horizon` and also returns `zero_actual`, the periods without cost. A score can change
  until its period leaves the retention time, because late events and backfilled costs count. The card can now say
  DEGRADED: forecasts run high when there are idle hours. At start, an existing database gets one new column, `prediction_quality.forecast_id`.
- **A removed `PRICING_*` setting that is still set is named in a warning at start.** It still has no effect.

### Changed

- **`start` and `end` of `GET /api/rollups` accept only `YYYY-MM-DD`.** A number such as `0` was read as a Unix timestamp; it is now a 422.
- **Events from event-router are stored with their time in UTC**, as pushed events already were. A time with another offset was compared as
  text and could land in the wrong period. Stored events are not changed.
- **The colour of the accuracy card follows `MAPE_DEGRADATION_THRESHOLD_PCT`** (yellow from half of it) instead of a fixed 40.
- **`compose.yaml` starts the 1.5.0 image**; in the 1.5.0 tag it still starts 1.4.0, which has no `GET /api/rollups`.
- **Each release attaches a compose file that starts exactly that release**,
  `bulletproof-metrics-engine-docker-compose.yml`, pinned by digest and listed in the checksum file. The `compose.yaml` inside
  a tag names the release before it. See docs/INSTALL.md.

## 1.5.0 — 2027-01-01 Daily totals can be read

A minor bump: one new read route. Two things that never had an effect are gone. No dependency change.

### Added

- **`GET /api/rollups` reads the daily totals** that are kept after the granular events were deleted: dispatches, completions and cost per
  day, agent and tier. It filters by `metric`, `start` and `end`, and needs the API token like every other metrics route.

### Removed

- **The `PRICING_*` settings.** They were read but had no effect: every metric uses the `cost_cents` of the event. One that is still in your
  environment is ignored; remove it when convenient.
- **The `prewarm_runs` table, in new databases.** Nothing ever wrote or read it. An existing database keeps its table.

### Changed

- **New briefing and slide deck.** They describe 1.4.0 (before: 1.3.0). The video is still the one for 1.3.0.

## 1.4.0 — 2026-12-20 GET /health speaks health/v1

A minor bump (1.3.2 to 1.4.0): `GET /health` gains the health/v1 fields and can now answer
`degraded` or `down` (HTTP 503), a new public behaviour; the older fields stay, so no reader
of them breaks.

### Added
- **`GET /health` speaks health/v1** (bulletproof-marketplace `contracts/health-v1.md`):
  `contract`, `name`, `status` (`ok`/`degraded`/`down`) and `checks`: `store` (required) and
  `event_router` (optional: `off` unless a router URL and token are configured, `degraded`
  after a failed pull, never `down`). Built from in-process state, so it still never touches
  SQLite or the network. The older `service` and `prds` fields are kept.
  `tests/test_health_v1.py` covers the contract's conformance list.

### Changed
- **`status` in `GET /health` now follows health/v1.** Up to 1.3.2 it was always `"ok"`
  (with HTTP 200). Now it is the worst check: `ok`; `degraded` (HTTP 200) when pull ingest is
  configured (`EVENT_ROUTER_URL` and a router token set) and the last pull from event-router
  failed, until a pull succeeds; `down` (HTTP 503) when the store check is down, that is while
  the database is not initialised, or after a SQLite error during pull ingest until the next
  pull succeeds. An unconfigured router is `off` and never lowers the status. A monitor that
  checks for `"status":"ok"` will alert in those states (one that checks only for HTTP 200
  alerts on `down` alone). Adopting health/v1 needed
  no v2 of the contract (bulletproof-marketplace `contracts/health-v1.md`), and the
  bulletproofsoftware installer's check treats only `ok` as healthy. The `service` field is
  kept, as are `version` and `prds`.
- **`GET /health` answers 503 while the database is not initialised, or after a SQLite error
  during pull ingest until the next pull succeeds.** It used to answer 200 regardless.

### Tests
- `tests/test_health_v1.py`: the client fixture idles the ingest loop, so the loop's first pull
  can no longer overwrite the health state a test has set (it raced on CI) (#22). No app change.

### CI
- Pull requests that change only docs or media (`docs/`, `media/`, `*.md`, `.gitignore`,
  `LICENSE`) skip the build and test jobs; every other pull request, push and API error runs
  them as before (#20).

### Documentation
- `compose.yaml` pulls the released 1.3.2 image by digest, from the organisation's GHCR
  namespace, and the README's compose quick-start `/health` example says 1.3.2 (#17).
- README infographic regenerated (#19).
- `docs/HOW-TO-USE.md` describes the health/v1 `/health` answer (#18); `docs/INSTALL.md`'s
  `/health` example shows the 1.4.0 health/v1 response.

## 1.3.2 — 2026-12-11 events/v1 consumer contract test

### Added
- **events/v1 consumer contract test.** `tests/test_events_v1_consumer_contract.py` validates what
  pull ingest reads from event-router (`GET /events?after_id=`, `GET /events/{event_id}`) against
  a vendored copy of event-router's `contracts/events-v1.schema.json`
  (`tests/contracts/events-v1.schema.json`), pinned by sha256. It fails when the copy is edited,
  when the router source in `EVENT_ROUTER_SRC` (or a sibling `bulletproof-event-router` checkout)
  publishes a different file, when ingest starts reading a field the contract does not require,
  or when the suite's stub router stops answering per the contract.
- `requirements-dev.txt`: test-only dependencies (`jsonschema`, pinned with its dependencies). CI
  installs it. The image is unchanged.
- `.github/workflows/events-contract-drift.yml`: weekly (Mondays 06:23 UTC), on demand, and on
  pull requests that touch the vendored contract or its test. It checks out event-router `main`
  and fails, with an error annotation and a job summary naming the router commit and the hash it
  found, when the router's `contracts/events-v1.schema.json` differs from the pinned copy or is
  missing.
- An explicit `EVENT_ROUTER_SRC` without `contracts/events-v1.schema.json` now fails the drift
  test instead of skipping it.

## 1.3.1 — 2026-11-28 standalone compose install

### Added
- `compose.yaml`: the standalone install. One container, push ingest only (`EVENT_ROUTER_URL`
  empty), `METRICS_API_TOKEN` read from `.env`, data in the named volume `metrics-data`, host
  port `${METRICS_PORT:-8086}` (the suite's shared port table).
- README Quick start: the standalone path first, with a working `POST /api/events/ingest`
  example and the metric it produces.

### Fixed
- The Docker examples no longer assume a `bulletproof` network that nothing creates: the
  standalone `docker run` has no `--network`, and the event-router variant creates the
  network first.

## 1.3.0 — 2026-11-10 security review fixes

Fixes from the 2026-11-10 org security review. This release breaks every existing caller of
the API until a token is configured; read the next section before upgrading. This is a
minor bump (1.2.4 to 1.3.0), not a patch, because the bearer-token requirement on `/api/*`
is a breaking change.

### Changes that break existing setups

- **Every `/api/*` call needs `Authorization: Bearer <METRICS_API_TOKEN>`.** Until
  `METRICS_API_TOKEN` is set on the server those routes answer 503 (`API disabled`); with
  it set, a call without the right token answers 401. Only `GET /health`, the dashboard
  page `/`, `/static/` and the HMAC-signed `/api/backfill/costs` stay open.
- **Producers** that POST to `/api/events/ingest` must send the header, keep bodies within
  `API_MAX_BODY_BYTES` (default 65536, else 413) and text fields within 256 characters, and
  send `timestamp` as an ISO-8601 date-time (else 422).
- **The dashboard** shows no data until it is opened once as `/#token=<token>`; the token is
  kept for that browser tab.
- **The documented run commands publish on `127.0.0.1:8086`**, not on all interfaces. A
  deployment started from the old commands is unchanged until it is restarted with the new
  ones; other hosts then need a reverse proxy or an explicit bind address.

### Security
- **The HTTP API now requires a shared token (breaking).** Every route except
  `GET /health`, the dashboard page, `/static/` and the HMAC-signed backfill
  needs `Authorization: Bearer <METRICS_API_TOKEN>`; without a configured token
  those routes answer 503. Before, every read and write route was open to any
  host that could reach the port. The dashboard takes the token from the URL
  fragment (`/#token=<token>`). Producers that POST to `/api/events/ingest`
  must send the header.
- **Run commands publish on loopback** (`127.0.0.1:8086`) instead of all interfaces.
- **Request bounds on the push route.** Bodies above `API_MAX_BODY_BYTES`
  (default 65536) are refused (413), text fields are capped at 256 characters.

### Fixed
- **A non-ISO `timestamp` no longer breaks the dashboard and prediction APIs.**
  One pushed event with a junk timestamp made `/api/predictions`,
  `/api/predictions/demand/*`, `/api/dashboard` and the weekly digest answer 500
  until the database was edited by hand. Push now refuses it (422) and stores
  valid values as UTC ISO-8601; pull skips and counts such a router row; and the
  demand curves ignore any such row already stored.

### Tests
- `tests/test_api_token_and_timestamps.py`: the token gate (503 unset, 401 wrong, open
  paths), the body and field bounds, and the timestamp handling on push, pull and read.
  The existing suites send the token.

### CI
- The CodeQL workflow first asks whether the repository is private. While it is (and the
  repository variable `CODEQL_ON_PRIVATE` is not `true`) the analysis is skipped instead of
  failing at the upload.

### Documentation
- README, INSTALL, ADMINISTRATOR, HOW-TO-USE and `.env.example` describe
  `METRICS_API_TOKEN` and the loopback run commands.
- Repository links point at the `BulletproofSoftwareAI` organization.

## 1.2.4 — 2026-11-04 release-audit fix round 4

### Fixed
- **Every malformed router row is now logged and counted, and a page of them no
  longer stalls the cursor.** 1.2.3 still dropped a row whose `event_id` was not
  a non-empty string (a number, `""`, null, a list or an object), and any entry
  without a usable integer `id`, before the skip logic ran: no log line, no
  `skipped_rows` count. When every row of a page was dropped that way the sync
  stopped without writing the cursor, so every later sync re-read the same page
  and nothing behind it was ingested. Now each such row gets the
  `[ingest] skipped router row id=<n>: <reason>` line and is counted in
  `skipped_rows`, and the cursor moves to the highest valid id on the page even
  when nothing on it was stored. An `id` above 2^63-1 is no longer taken as the
  cursor. An entry with no usable `id` (not an object, or an `id` that is not an
  integer from 1 to 2^63-1) cannot advance the cursor: it is logged as `id=?` and
  counted only. A row at or below the cursor, resent by a router that ignores
  `after_id`, is ignored and not counted. The log lines are printed once the
  page commits; a database-level error still rolls the page back with nothing
  counted.

### Corrected
- The 1.2.3 entry below said a row with an unusable `event_id` is "skipped,
  logged and counted". In 1.2.3 that held only for a string `event_id` longer
  than 256 characters or not valid UTF-8; a non-string or empty `event_id` was
  dropped silently, as described above.

### Tests
- `tests/test_pull_row_isolation.py` sections 4-5: a page of bad `event_id`s, a
  mixed page, entries without a usable `id`, replayed rows, database errors and
  a failed commit on a bad page, and an integer too long to convert to text.

## 1.2.3 — 2026-11-04 release-audit fix round 3

### Fixed
- **A malformed router row can no longer stall pull ingest.** event-router
  accepts any JSON payload. A routing-log row whose payload `agent_id` or
  `session_id` was an object, a list or an integer above int64 (or whose text was
  not valid UTF-8) raised at bind time inside the page's transaction, so the
  whole page rolled back, the cursor was not written, and every later sync failed
  on the same row: no event after it was ever ingested, while `/health` still
  said ok. Now `agent_id`, `session_id` and `correlation_id` are stored only as
  strings of at most 256 characters (an integer as its decimal text), else NULL,
  and the event is kept. A row with an unusable `event_id` or `timestamp` is
  skipped, logged (`[ingest] skipped router row id=<n>: <reason>`) and counted in
  `sync_state` (`skipped_rows`). Each row is inserted in its own savepoint, so any
  other per-row insert error skips that row only; database-level errors still
  roll the page back for a retry.

### Corrected
- The 1.2.2 entry below said the pull path "applies the same bounds" and that a
  bad row no longer aborts its page. That was true only for the four numeric
  fields (`routing_latency_ms`, `cost_cents`, `input_tokens`, `output_tokens`);
  non-numeric `agent_id`/`session_id` values still aborted the page until this
  release.

### Documentation
- ADMINISTRATOR states the pull-path text-field rules and the skip counter.

## 1.2.2 — 2026-11-04 release-audit fix round 2

### Fixed
- **Oversized counts no longer break the dashboard.** `POST /api/events/ingest`
  bounded counts only below (`ge=0`). Two posts with an int64-max `input_tokens`
  were accepted, and every later `SUM(input_tokens)` raised SQLite "integer
  overflow", so `/api/outcomes`, `/api/dashboard` and
  `/api/outcomes/context_efficiency` answered 500 until the rows aged out; a
  `10**30` count made the POST itself 500. `duration_ms`, `input_tokens`,
  `output_tokens` and `rework_count` are now capped at 2,147,483,647 and
  `cost_cents` at 1e9, as in the backfill model (422 otherwise).
- **Reads survive rows already stored.** `context_efficiency` sums with SQLite
  `TOTAL()`, which cannot overflow, so oversized rows written before this release
  no longer make any read answer 500.
- **Pull path applies the same bounds.** Numbers from router rows that are not
  numbers, negative, non-finite or above those bounds are stored as NULL. A
  `10**30` count used to raise OverflowError and abort its whole page, so the
  cursor never moved past it.

### Documentation
- media/system-overview.md no longer says session trajectories predict the
  remaining cost; they project the next task's and next five tasks' cost.
- HOW-TO-USE and ADMINISTRATOR state the ingest bounds and the pull-path NULLing.

## 1.2.1 — 2026-11-04 release-audit fixes

### Fixed
- **Daily roll-ups no longer lose data.** The retention pass runs hourly with a
  sliding cutoff, so each day is rolled up in several slices. `INSERT OR REPLACE`
  kept only the last slice; the three roll-up statements now add each slice to the
  day's row (`ON CONFLICT ... DO UPDATE SET value = value + excluded.value`).
  Rows written by earlier releases are not recomputed.
- **`POST /api/events/ingest` validates numbers** like the backfill endpoint:
  `duration_ms`, `cost_cents`, `input_tokens`, `output_tokens`, `rework_count` ≥ 0,
  `quality_score` in 0–1, no `Infinity`/`NaN` (422). Negative or infinite values
  were stored and summed into every metric and forecast.
- **422 responses no longer echo input values.** FastAPI's default handler echoed
  them and returned 500 when the rejected value was `Infinity`/`NaN`.
- **`GET /api/cost-events` enforces `limit` 1–200.** A negative limit returned
  every row (SQLite treats a negative `LIMIT` as none).
- **Forecast reads no longer grow the database without bound.** Each read (the
  dashboard polls every 30 s) inserted a row per horizon; now one row per horizon
  per hour is kept and refreshed, and the retention pass purges rows older than
  `GRANULAR_RETENTION_DAYS`.
- **The dashboard polls at `DASHBOARD_REFRESH_SEC`** (advertised by
  `/api/dashboard`) instead of a hard-coded 30 s.
- FastAPI `regex=` query constraints replaced with `pattern=` (deprecation warning).

### Removed
- `numpy` from `requirements.txt` (never imported). `pyyaml` stays pinned: it is a
  dependency of `uvicorn[standard]`.
- Unused `Config.HOST` / `Config.PORT` and their doc rows; host and port are
  uvicorn flags.
- `docs/scan/bulletproof-metrics-engine-scan-report.pdf` (a duplicate of
  `scan-report-full.md` whose footer marked a public artifact "Confidential").

### Docs
- Features that do not exist are labelled: the MAPE accuracy monitor (nothing writes
  `prediction_quality`), stored pre-warm runs (`prewarm_runs` is never written) and
  a roll-up API. `AGGREGATE_INTERVAL_SEC`, `HISTORY_DAYS_FOR_DEMAND_CURVE`, session
  trajectory, pre-warm scheduling, `quality_score` on the pull path, the sync cursor,
  the dependency tables and the repo tree are described as the code behaves.
- SBOM regenerated in requirements mode (7 direct packages, starlette included).
- `docs/SECURITY-ACCEPTED-RISK.md` re-scanned on the 1.2.1 image: 45 no-fix Debian HIGH
  (one new since 1.2.0: libsqlite3-0 CVE-2026-119373), 0 fixable, 0 in Python packages.
- Tests run with `python -m pytest -q` (a bare `pytest` cannot import `app`).

## 1.2.0 — 2026-10-29 ingest over the event-router API

### Changed
- **Pull ingest reads event-router over HTTP, never its database.** event-router
  1.1.0 is the only process that opens its SQLite file. Each sync now calls
  `GET {EVENT_ROUTER_URL}/events?after_id=<cursor>&limit=<n>` with
  `Authorization: Bearer <token>` and pages forward by routing-log `id`
  (at most `EVENT_ROUTER_MAX_PAGES` × `EVENT_ROUTER_PAGE_LIMIT` rows per sync,
  default 5000). The cursor (`sync_state.last_router_id`) is written in the same
  transaction as each page's rows.
- **Fixed: unsafe read of a live database.** 1.1.0 and earlier opened the router's
  database with `mode=ro&immutable=1`. On a live WAL database `immutable=1` makes
  SQLite skip locking and ignore the WAL, so ingest could read torn or stale data.
  That code path is removed; there is no direct-read fallback.
- **The service survives a router outage.** Connection errors, timeouts
  (`EVENT_ROUTER_TIMEOUT_SEC`, default 5 s), a refused token (401/403), non-200
  answers and unreadable replies are logged and retried. The background loop
  doubles its wait per consecutive failure, up to `EVENT_ROUTER_BACKOFF_MAX_SEC`
  (default 600 s), and returns to `AGGREGATE_INTERVAL_SEC` on the first success.
  `POST /api/sync` answers 503 with a generic message (the reason stays in the log).
- `EVENT_ROUTER_URL` defaults to `http://localhost:8085`; set it to an empty string
  to turn pull ingest off.
- The sync count is now the number of task events actually stored; replayed rows
  that `INSERT OR IGNORE` skips are not counted.
- The image no longer sets `EVENT_ROUTER_DB`.

### Added
- `EVENT_ROUTER_TOKEN`, `EVENT_ROUTER_TOKEN_FILE` (read on every sync, never
  logged), `EVENT_ROUTER_TIMEOUT_SEC`, `EVENT_ROUTER_PAGE_LIMIT`,
  `EVENT_ROUTER_MAX_PAGES`, `EVENT_ROUTER_BACKOFF_MAX_SEC`.
- Tests against an in-process stub router (pagination, bearer token, 401, timeout,
  unreachable router, backoff) and an end-to-end test that starts a real
  event-router from source on a free port and ingests exactly the events posted.
- `test_no_module_opens_the_router_database`: a static scan of every file under
  `app/` (and `runtime/`, `scripts/` if they appear) that fails on any
  `EVENT_ROUTER_DB` / `immutable=1` / `mode=ro` / `ATTACH DATABASE` text, any raw
  `sqlite3`/`aiosqlite` connect outside `app/db.py:connect()`, and any call to the
  `db.connect()`/`transaction()` wrappers that names a database. The older check
  covered `app/ingest.py` only.
- README and INSTALL: the `docker run` examples use `--network`, and explain how
  the container reaches the router (shared user-defined network, Compose service
  name, or `host.docker.internal` for a router on the host).
- `media/system-overview.md` carries a "Describes 1.0" banner covering the briefing,
  deck and video.

### Removed
- `EVENT_ROUTER_DB` and the read-only `/events` volume mount.

### Upgrade / migration (config)
1. **Requires event-router 1.1.0 or later** (the `after_id` cursor and token auth).
   Upgrade the router first.
2. **Replace `EVENT_ROUTER_DB` with `EVENT_ROUTER_URL` plus the token.** Set
   `EVENT_ROUTER_URL` to the router's base URL (in a compose stack, e.g.
   `http://event-router:8085`; inside a container `localhost` is not the host), and
   give the engine the router's `EVENT_ROUTER_TOKEN` value as `EVENT_ROUTER_TOKEN`
   or as a file named by `EVENT_ROUTER_TOKEN_FILE`. Remove `EVENT_ROUTER_DB` and the
   router-data volume from the engine's container.
3. **No data migration.** The existing `metrics.sqlite` is used as-is. The first
   sync translates the old cursor (`last_event_id`) to a routing-log id through
   `GET /events/{event_id}`; if the router has pruned that event, ingest re-reads
   from the oldest row and skips events already stored.
4. Check the log after the upgrade: `[ingest] pulled N events from event-router`
   means it works; `refused the token` or `is not set` means step 2 is incomplete.

## 1.1.0 — 2026-10-29 signed cost backfill

### Added
- **Signed cost backfill endpoint** `POST /api/backfill/costs`: fills missing
  `cost_cents` / token counts on `task.dispatch` / `task.complete` rows from
  agent-economics cost candidates. HMAC-SHA256 over `<timestamp>.<raw body>`
  (`X-Metrics-Backfill-Timestamp`, `X-Metrics-Backfill-Signature`), ±300 s skew,
  1 MiB body cap, idempotent replays. **Off by default** — answers 503 until
  `METRICS_BACKFILL_HMAC_SECRET` is set. A missing, wrong or stale signature is
  refused with 401 before the body is parsed or any row is written.
  See [docs/backfill-endpoint.md](docs/backfill-endpoint.md).
- New settings: `METRICS_BACKFILL_HMAC_SECRET`, `BACKFILL_MAX_BODY_BYTES`,
  `BACKFILL_SIGNATURE_MAX_SKEW_SEC`, `RETENTION_INTERVAL_SEC`,
  `SQLITE_BUSY_TIMEOUT_SEC` (all documented in README, docs/ADMINISTRATOR.md and
  `.env.example`).
- `GET /health` now includes `"version"`.
- `CHANGELOG.md` (this file).

### Changed
- **Non-blocking service.** Ingest, retention and pre-warm loops, `POST /api/sync`
  and the backfill write run in worker threads (`asyncio.to_thread`); a lock keeps
  the ingest loop and `POST /api/sync` from overlapping. Synchronous DB handlers are
  plain `def` routes, so FastAPI runs them in its threadpool. `/health` stays
  responsive during long syncs.
- Every metrics-DB connection uses a SQLite busy timeout (default 15 s).
- `EVENT_ROUTER_URL` now defaults to empty (off). The service never called it; it
  only gates the optional live end-to-end test. Set it explicitly if you used it.
- **`SQLITE_PATH` default works outside a container.** When it is unset, the
  service uses `/data/metrics.sqlite` only if `/data` is writable (or creatable),
  and otherwise `./data/metrics.sqlite` under the working directory. Before, the
  README run steps crashed at startup with `OSError: [Errno 30] Read-only file
  system: '/data'`. The image sets `SQLITE_PATH=/data/metrics.sqlite` explicitly,
  so container behaviour is unchanged.
- `GET /api/outcomes/{metric}` validates `period` (`24h|7d|30d`, else 422), the
  same as `GET /api/outcomes`.
- **Container image hardening.** The `python:3.12-slim` base is pinned by digest;
  the build applies Debian updates (`apt-get upgrade`) and upgrades
  pip/setuptools/wheel, then removes pip, setuptools and wheel from the final
  image once dependencies are installed. Remaining base-OS HIGH CVEs with no
  Debian fix are recorded in
  [docs/SECURITY-ACCEPTED-RISK.md](docs/SECURITY-ACCEPTED-RISK.md). If you
  extended the image and relied on `pip` inside it, install it in your own layer.
- Dashboard route uses the Starlette 1.x `TemplateResponse(request, name, ctx)`
  signature (the old form raised `TypeError` → 500 on `GET /` under the pinned
  Starlette 1.3.1).

### Kept from 1.0.x (unchanged by this port)
- Container runs as non-root `appuser` (uid 10001).
- Ingest cursor advances past every examined event, mapped or not, so a run of
  unmapped events can never stall ingestion.
- Single metric allowlist `outcome.METRIC_FUNCTIONS`; non-metric module attributes
  (and the aggregate `all_metrics`) answer 404 on `/api/outcomes/{metric}` — use
  `GET /api/outcomes` for the aggregate.
- Dependency pins: fastapi 0.140.7, starlette 1.3.1, jinja2 3.1.6.

### Upgrade / migration
- **Data-directory ownership (one time, Docker only).** Images before the non-root
  change ran as root, so an existing `/data` volume (`metrics.sqlite`, its `-wal` /
  `-shm` sidecars and `reports/`) is owned by root and the uid-10001 container
  cannot write it. Before starting 1.1.0 on an existing volume, stop the old
  container and hand the directory to uid 10001, for example:

  ```bash
  # bind mount
  sudo chown -R 10001:10001 /path/to/metrics-data
  # named volume
  docker run --rm -v <volume>:/data alpine chown -R 10001:10001 /data
  ```

  Symptom if skipped: `sqlite3.OperationalError: attempt to write a readonly
  database` / `unable to open database file` in the logs. Docker Desktop (macOS /
  Windows) presents bind-mount ownership through its file-sharing layer, so host
  `ls -l` may not show what the container sees; check from the new image before
  cutover:
  `docker run --rm -v /path/to/metrics-data:/data --entrypoint sh <image> -c 'id -un; touch /data/.w && rm /data/.w && echo writable'`.
- **Schema:** no change; the existing `metrics.sqlite` is used as-is.
- **Backfill:** to enable it, set `METRICS_BACKFILL_HMAC_SECRET` on both the
  metrics engine and the calling bridge, then restart both.
