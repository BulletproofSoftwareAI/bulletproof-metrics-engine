# bulletproof-metrics-engine

**Outcome metrics + predictive scaling from your event stream.**

![bulletproof-metrics-engine — overview](docs/media/infographic.png)

`bulletproof-metrics-engine` ingests events from
[bulletproof-event-router](https://github.com/BulletproofSoftwareAI/bulletproof-event-router),
rolls them up into outcome metrics, and produces demand forecasts for predictive
scaling. It's a small FastAPI service with a dashboard.

## What it does

- **Ingest** — reads the event-router routing log through the router's
  authenticated HTTP API (`GET /events?after_id=`) and maps `category.type` events
  into task metrics. It never opens the router's database.
- **Metrics** — computes outcome metrics (completion rate, time to resolution,
  rework, cost per outcome, …) from the granular events on each request.
- **Retain** — keeps granular events for `GRANULAR_RETENTION_DAYS`; before purging,
  it adds daily dispatch/complete/cost totals to `metric_rollups` (stored, not yet
  served by any API).
- **Forecast** — builds hourly/weekly demand curves and 24h/7d/30d cost forecasts.
- **Serve** — a `/health` endpoint, JSON metrics APIs, and an HTML dashboard.
- **Backfill** — optional HMAC-signed `POST /api/backfill/costs` that fills missing
  cost/token data from agent-economics candidates (off until a secret is set;
  see [docs/backfill-endpoint.md](docs/backfill-endpoint.md)).

## Quick start (standalone, no event-router)

The service runs on its own: producers push events to it and it computes the
metrics. Docker and `openssl` are the only prerequisites.

```bash
git clone https://github.com/BulletproofSoftwareAI/bulletproof-metrics-engine.git
cd bulletproof-metrics-engine
printf 'METRICS_API_TOKEN=%s\n' "$(openssl rand -hex 32)" > .env
docker compose up -d   # pulls the published image (pinned by digest in compose.yaml)
curl -s http://127.0.0.1:8086/health
# {"status":"ok","service":"metrics-engine","version":"1.4.0",...}
```

Push one task's lifecycle (a dispatch, then a completion, joined by
`correlation_id`) and read the metric back:

```bash
TOKEN=$(sed -n 's/^METRICS_API_TOKEN=//p' .env)
for evt in dispatch complete; do
  curl -s -X POST http://127.0.0.1:8086/api/events/ingest \
    -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    -d '{"event_id":"demo-'"$evt"'","correlation_id":"demo-task-1","agent_id":"demo-agent","event_type":"task.'"$evt"'","cost_cents":1.5}'
  echo
done
# {"event_id":"demo-dispatch","stored":true}
# {"event_id":"demo-complete","stored":true}
curl -s -H "Authorization: Bearer $TOKEN" \
  'http://127.0.0.1:8086/api/outcomes/completion_rate?period=24h'
# {"metric":"completion_rate","period":"24h","value":1.0,"completed":1,"total":1}
```

The dashboard is `http://127.0.0.1:8086/#token=<your METRICS_API_TOKEN>`. Event
types and fields are in [docs/HOW-TO-USE.md](docs/HOW-TO-USE.md). Port 8086 is
this repo's row in the suite's shared [port table](https://github.com/BulletproofSoftwareAI/bulletproof-marketplace/blob/main/PORTS.md); move it with
`METRICS_PORT=<port>` in `.env`. Stop with `docker compose down` (add `-v` to
delete the stored metrics).

To also pull from event-router, add `EVENT_ROUTER_URL` (for a router on the
Docker host, `http://host.docker.internal:8085`) and `EVENT_ROUTER_TOKEN` to
`.env` and run `docker compose up -d` again.

## Run it

```bash
pip install -r requirements.txt
export EVENT_ROUTER_URL=http://localhost:8085            # event-router 1.1.0+
export EVENT_ROUTER_TOKEN_FILE=/path/to/event-router-token  # or EVENT_ROUTER_TOKEN
export METRICS_API_TOKEN="$(openssl rand -hex 32)"        # required: the API answers 503 without it
uvicorn app.main:app --host 127.0.0.1 --port 8086
```

Or via Docker, standalone (push ingest only):

```bash
docker build -t bulletproof-metrics-engine .
docker run -p 127.0.0.1:8086:8086 -e METRICS_API_TOKEN -e EVENT_ROUTER_URL= \
  -v "$(pwd)/data:/data" bulletproof-metrics-engine
```

With a containerised event-router, both containers need one user-defined
network. Nothing creates it for you, so create it first:

```bash
docker network create bulletproof        # once; skip if it already exists
docker build -t bulletproof-metrics-engine .
docker run -p 127.0.0.1:8086:8086 --network bulletproof \
  -e METRICS_API_TOKEN \
  -e EVENT_ROUTER_URL=http://event-router:8085 \
  -e EVENT_ROUTER_TOKEN_FILE=/run/secrets/event_router_token \
  -v /path/to/event-router-token:/run/secrets/event_router_token:ro \
  -v "$(pwd)/data:/data" \
  bulletproof-metrics-engine
```

`EVENT_ROUTER_URL` is resolved from **inside the container**, where `localhost` is
the container itself. Pick the setup that matches where the router runs:

- **Router in a container** (as above): the router must be on the same network
  under the name `event-router` (`docker run --network bulletproof --name event-router …`,
  or `docker network connect --alias event-router bulletproof <router-container>`).
  The default `bridge` network has no name resolution, so without `--network` the
  hostname `event-router` does not resolve.
- **Router in the same Compose project:** omit `--network`; Compose puts services
  on a shared network where the service name (`http://event-router:8085`) resolves.
- **Router on the Docker host:** `-e EVENT_ROUTER_URL=http://host.docker.internal:8085`
  (Docker Desktop). On Linux also add `--add-host=host.docker.internal:host-gateway`,
  and the router must listen on an address the container can reach, not only
  `127.0.0.1`.

If the URL is wrong the service still starts; the log shows
`[ingest] event-router unreachable` and it retries with backoff.

It's designed to run alongside
[event-router](https://github.com/BulletproofSoftwareAI/bulletproof-event-router)
**1.1.0 or later**, which is the only process that opens its own database; this
service reads the router's API with the router's token. No router? Set
`EVENT_ROUTER_URL=` (empty) to turn pull ingest off and push events to
`POST /api/events/ingest` instead. If the router is down or refuses the token, the
service keeps running, logs the reason and retries with backoff.

Upgrading from 1.1.x: `EVENT_ROUTER_DB` is gone — see the
[CHANGELOG](CHANGELOG.md) migration steps.

## Configuration (env vars)

| Var | Default | Purpose |
|-----|---------|---------|
| `SQLITE_PATH` | `/data/metrics.sqlite` if `/data` is writable (the container), else `./data/metrics.sqlite` | Metrics store |
| `METRICS_API_TOKEN` | *(unset)* | Shared token for the HTTP API, sent as `Authorization: Bearer`. Required: every route except `/health`, the dashboard page and the signed backfill answers 503 until it is set |
| `API_MAX_BODY_BYTES` | `65536` | Largest request body on the token-protected POST routes |
| `EVENT_ROUTER_URL` | `http://localhost:8085` | event-router API base for pull ingest; empty = pull ingest off |
| `EVENT_ROUTER_TOKEN` | *(unset)* | The router's `EVENT_ROUTER_TOKEN`, sent as `Authorization: Bearer`; never logged |
| `EVENT_ROUTER_TOKEN_FILE` | *(unset)* | File holding the token, used when `EVENT_ROUTER_TOKEN` is unset |
| `EVENT_ROUTER_TIMEOUT_SEC` | `5` | Timeout per router request |
| `EVENT_ROUTER_PAGE_LIMIT` | `500` | Rows per `GET /events` page (router max 1000) |
| `EVENT_ROUTER_MAX_PAGES` | `10` | Pages per sync; the next sync continues from the cursor |
| `EVENT_ROUTER_BACKOFF_MAX_SEC` | `600` | Longest wait between syncs while the router is failing |
| `AGGREGATE_INTERVAL_SEC` | `60` | Interval between event-router pull syncs (seconds) |
| `GRANULAR_RETENTION_DAYS` | `90` | How long granular events are kept |
| `RETENTION_INTERVAL_SEC` | `3600` | How often the retention/roll-up pass runs |
| `SQLITE_BUSY_TIMEOUT_SEC` | `15` | SQLite busy timeout for every metrics-DB connection |
| `METRICS_BACKFILL_HMAC_SECRET` | *(unset — endpoint off, 503)* | Shared HMAC secret for `POST /api/backfill/costs` |
| `BACKFILL_MAX_BODY_BYTES` | `1048576` | Max backfill request body |
| `BACKFILL_SIGNATURE_MAX_SKEW_SEC` | `300` | Allowed clock skew for backfill signatures |
| `HISTORY_DAYS_FOR_DEMAND_CURVE` | `30` | History window for the hourly/weekly demand curves (cost forecasts use fixed lookbacks) |
| `MAPE_DEGRADATION_THRESHOLD_PCT` | `40.0` | Threshold for the `degraded` flag of `/api/predictions/mape` (see Not implemented) |
| `SESSION_TRAJECTORY_MIN_TASKS` | `3` | Completed tasks a session needs before `/api/predictions/session/{session_id}` projects its trajectory |
| `CACHE_PREWARM_HOUR` | `6` | UTC hour at which the daily pre-warm job computes the targets and logs their count |
| `DASHBOARD_REFRESH_SEC` | `30` | Dashboard polling interval, advertised by `GET /api/dashboard` |

Model-pricing constants (`PRICING_*`) are read from the environment but not yet
applied: metrics use the `cost_cents` carried on each event (see
[ADMINISTRATOR known gaps](docs/ADMINISTRATOR.md)).

## Not implemented

- **Forecast-accuracy (MAPE) monitoring.** `/api/predictions/mape` and the dashboard
  card read the `prediction_quality` table, but nothing writes it, so they always
  report no samples (`mape_pct: null`, `degraded: false`). No degradation alert fires.
- **Stored pre-warm runs.** Pre-warm targets are computed on request and logged daily;
  the `prewarm_runs` table exists in the schema but is never written.
- **Roll-up API.** `metric_rollups` is written at purge time but no endpoint reads it.

## Place in the Bulletproof suite

[bulletproofsoftware](https://github.com/BulletproofSoftwareAI/bulletproofsoftware) runs
the Bulletproof tools as one Docker Compose stack.
Bulletproof suite v1.0.7 (in preparation; the latest published release is
[v1.0.6](https://github.com/BulletproofSoftwareAI/bulletproofsoftware/releases/tag/v1.0.6))
records:

- **Pinned release.** `components.lock` pins this repo at tag `v1.3.1`, commit
  `a91adeda3a105ee33f15d68281a3727917f777f2`, for the `python-services` image. `v1.3.2`
  and later are not in that release.
- **How it is built there.** `build/components/metrics-engine.sh` installs the app under
  `/opt/bp/metrics-engine` in a venv filled from a hash-pinned requirements file, and
  checks that the app imports with the stack's settings.
- **How it runs there.** It has its own container, `bulletproofsoftware-metrics-engine` by
  default, from the `python-services` image. The service listens on `127.0.0.1:8086`
  inside it and is reached only through that container's relay on port 8180, by the front
  door and the home app (its light and the System view). Its SQLite store is on the
  `metrics-engine-data` volume, and it pulls the routing log from the stack's event-router.
- **API access there.** The front door routes `/api/metrics-engine/*` to this service
  only for a signed-in admin, and this service's own `METRICS_API_TOKEN` still applies.
  The dashboard page (`/`) answers 404 through the front door.

## Documentation

- [Overview](docs/OVERVIEW.md) — what it is, data model, metrics, where it fits.
- [Install Guide](docs/INSTALL.md) — run locally or via Docker.
- [How To Use](docs/HOW-TO-USE.md) — every endpoint, metric formula, and example.
- [Administrator Guide](docs/ADMINISTRATOR.md) — configuration, operations, security.
- [Cost Backfill Endpoint](docs/backfill-endpoint.md) — HMAC signing, matching rules, bridge integration.
- [CHANGELOG](CHANGELOG.md) — release notes and upgrade steps.
- [SBOM](docs/SBOM.md) — software bill of materials.
- [Security Scan Report](docs/scan/scan-report.md) — Code Hardener source scan of 1.0.0
  (2026-07-24): 0 critical / 0 high in the code and its Python dependencies.
  It predates 1.1.0 and does not cover the container image.
- [Accepted Security Risk](docs/SECURITY-ACCEPTED-RISK.md) — the container image is
  **not** free of HIGH findings: its Debian base packages carry HIGH CVEs for which
  Debian has published no fix yet. They are listed there, dated, and accepted until a
  fix ships. The image has no fixable HIGH/CRITICAL and none in Python packages.

## Media

A system-overview media set (generated with NotebookLM) lives in [`media/`](media/):
a slide deck, an explainer video, and a briefing document. It describes 1.3.0 as
shipped in Bulletproof suite v1.0.0 (2026-11-28); `docs/` describes the current release.
The overview infographic embedded above (in [`docs/media/`](docs/media/)) was regenerated
on 2026-12-17.

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
