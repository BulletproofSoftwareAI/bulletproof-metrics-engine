# Install Guide — bulletproof-metrics-engine

This service is a single [FastAPI](https://fastapi.tiangolo.com/) application with
one SQLite database and no other backing services. You can run it locally with
Python or as a container.

## Requirements

- **Python 3.12** (the CI matrix and the Docker base image both use 3.12).
- No database server — persistence is a local SQLite file.
- Optional: a running
  [bulletproof-event-router](https://github.com/BulletproofSoftwareAI/bulletproof-event-router)
  **1.1.0 or later** and its token. The engine reads the router's routing log over
  the router's HTTP API (`GET /events?after_id=`); it never opens the router's
  database. Without a router, set `EVENT_ROUTER_URL=` (empty) to turn pull ingest
  off and feed events via `POST /api/events/ingest`.

## Runtime dependencies

Pinned in [`requirements.txt`](../requirements.txt):

| Package | Version | Role |
|---------|---------|------|
| fastapi | 0.140.7 | Web framework |
| starlette | 1.3.1 | ASGI toolkit under FastAPI (pinned directly) |
| uvicorn[standard] | 0.34.0 | ASGI server |
| httpx | 0.28.1 | HTTP client (event-router pull ingest) |
| pyyaml | 6.0.2 | Pins the YAML dependency of `uvicorn[standard]`; the app does not import it |
| jinja2 | 3.1.6 | Dashboard templating |
| pydantic | 2.10.4 | Request models / validation |

See [SBOM.md](SBOM.md) for the full software bill of materials.

## Option A — local (Python)

```bash
git clone https://github.com/BulletproofSoftwareAI/bulletproof-metrics-engine.git
cd bulletproof-metrics-engine

python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Where the metrics database lives (a local file is fine for dev):
export SQLITE_PATH=./metrics.sqlite

# Pull ingest from event-router 1.1.0+ (default URL http://localhost:8085).
# The token is the router's EVENT_ROUTER_TOKEN; a file works too:
export EVENT_ROUTER_URL=http://localhost:8085
export EVENT_ROUTER_TOKEN_FILE=/path/to/event-router-token   # or EVENT_ROUTER_TOKEN
# No router? Turn pull ingest off instead:  export EVENT_ROUTER_URL=

# The HTTP API needs a shared token; without it every data route answers 503.
export METRICS_API_TOKEN="$(openssl rand -hex 32)"        # required: the API answers 503 without it

uvicorn app.main:app --host 127.0.0.1 --port 8086
```

Then open `http://localhost:8086/#token=<your METRICS_API_TOKEN>` for the dashboard
(the part after `#` stays in the browser; it is not sent to the server), or check health:

```bash
curl -s http://localhost:8086/health
# {"service":"metrics-engine","prds":["15-outcome-measurement","16-predictive-scaling"],"contract":"health/v1","name":"metrics-engine","version":"1.5.0","status":"ok","checks":[{"name":"store","status":"ok","detail":"initialised"},{"name":"event_router","status":"off","detail":"pull ingest not configured"}]}
```

> **Note on `SQLITE_PATH`:** when it is not set, the service uses
> `/data/metrics.sqlite` if `/data` is writable (as in the container), and
> otherwise `./data/metrics.sqlite` under the directory you start it from, so
> setting it for a local run is optional. An explicit value always wins. The
> service creates the parent directory on startup and initialises the schema
> automatically.

## Option B — Docker Compose (standalone)

`compose.yaml` runs the service on its own, with push ingest and pull ingest off:

```bash
printf 'METRICS_API_TOKEN=%s\n' "$(openssl rand -hex 32)" > .env
docker compose up -d   # pulls the published image (pinned by digest in compose.yaml)
curl -s http://127.0.0.1:8086/health
```

The metrics database lives in the named volume `metrics-data`. Set
`METRICS_PORT` in `.env` to publish on another host port, and `EVENT_ROUTER_URL`
plus `EVENT_ROUTER_TOKEN` to add pull ingest from event-router. The README's
Quick start shows a working `POST /api/events/ingest` example.

The `compose.yaml` inside a release tag names the image of the release before it, because an image
digest exists only after the release. Every release after 1.5.0 therefore attaches
`bulletproof-metrics-engine-docker-compose.yml`: the same file, set to exactly that release's
image. To install one release, check out its tag and put that file in place of `compose.yaml`.
Set `v` to the release, newer than 1.5.0. On macOS, write `shasum -a 256` for `sha256sum`:

```bash
v=X.Y.Z
base=https://github.com/BulletproofSoftwareAI/bulletproof-metrics-engine/releases/download/v$v
curl -fsSLO "$base/bulletproof-metrics-engine-docker-compose.yml"
curl -fsSLO "$base/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS &&
  mv bulletproof-metrics-engine-docker-compose.yml compose.yaml &&
  docker compose up -d
```

## Option C — Docker, with a containerised event-router

The router network is not created by anything else; create it once first:

```bash
docker network create bulletproof        # skip if it already exists
docker build -t bulletproof-metrics-engine .

docker run -p 127.0.0.1:8086:8086 --network bulletproof \
  -e METRICS_API_TOKEN \
  -v "$(pwd)/data:/data" \
  -e EVENT_ROUTER_URL=http://event-router:8085 \
  -e EVENT_ROUTER_TOKEN_FILE=/run/secrets/event_router_token \
  -v /path/to/event-router-token:/run/secrets/event_router_token:ro \
  bulletproof-metrics-engine
```

`http://event-router:8085` assumes both containers share a user-defined Docker
network (here `bulletproof`, created once with `docker network create bulletproof`)
on which the router answers to the name `event-router` (`--name event-router`, or
`docker network connect --alias event-router bulletproof <router-container>`). The
default `bridge` network has no name resolution. In one Compose project, drop
`--network`: the service name resolves on the project network. For a router on the
Docker host, use `http://host.docker.internal:8085` (on Linux add
`--add-host=host.docker.internal:host-gateway`, and have the router listen on an
address the container can reach). Inside a container, `localhost` is the container
itself, not the host.

The image:

- is based on `python:3.12-slim`, pinned by digest, with Debian updates applied at
  build time and `pip`/`setuptools`/`wheel` removed from the final image,
- **runs as a non-root user** (`appuser`, uid 10001),
- exposes port **8086**,
- defines a `HEALTHCHECK` that hits `/health`,
- defaults `SQLITE_PATH=/data/metrics.sqlite`; set `EVENT_ROUTER_URL` and the
  token at run time (the image carries no router address or token).

Because the container runs as a non-root user, mount `/data` to a host path (or a
named volume) that the container user can write to, so the SQLite database
survives restarts.

## First-run behaviour

On startup the app:

1. Ensures the `SQLITE_PATH` parent directory exists.
2. Creates all tables (idempotent `CREATE TABLE IF NOT EXISTS`).
3. Starts three background loops:
   - **ingest** — pulls new event-router rows every `AGGREGATE_INTERVAL_SEC`
     (default 60s) over the router's API. With `EVENT_ROUTER_URL` empty this is a
     no-op; while the router is unreachable it logs and backs off, and the
     service keeps running.
   - **retention** — hourly purge of granular events (and stored forecasts) older
     than `GRANULAR_RETENTION_DAYS`, adding their daily totals to
     `metric_rollups` first.
   - **prewarm** — computes cache pre-warm targets once daily at
     `CACHE_PREWARM_HOUR` (UTC) and logs how many; nothing is stored.

With no events yet, metric endpoints return well-formed empty responses (zeros /
`null` / empty series) rather than errors.

## Running the tests

```bash
pip install pytest
python -m pytest -q
```

Run it as `python -m pytest` from the repository root (as CI does): a bare
`pytest` does not put the root on `sys.path`, so `import app` fails.

The suite is self-contained. Ingest tests run against an in-process stub of the
event-router read API on a free local port
([`tests/conftest.py`](../tests/conftest.py) `StubRouter`): pagination by
`after_id`, the bearer token, 401 handling, timeouts and an unreachable router
([`tests/test_router_http_ingest.py`](../tests/test_router_http_ingest.py)), plus
the `cost.recorded` path
([`tests/test_cost_ingest_integration.py`](../tests/test_cost_ingest_integration.py)).
[`tests/test_router_live_integration.py`](../tests/test_router_live_integration.py)
starts a real event-router 1.1.0+ from source on a free port above 18100 with a
temp database, posts three events and asserts exactly three are ingested; a second
test posts rows with malformed payload ids and asserts they do not stall the
cursor. They find the router at `EVENT_ROUTER_SRC` or a sibling checkout named
`bulletproof-event-router`, and are skipped when there is none.

## Configuration

All configuration is via environment variables — see the full table in
[ADMINISTRATOR.md](ADMINISTRATOR.md).

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
