"""Metrics Engine — outcome metrics + predictive scaling."""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, BeforeValidator, Field, ValidationError, field_validator

from . import __version__, api_auth, backfill, db, health_v1, ingest, reports, retention
from .collectors import outcome, prediction
from .config import Config, ensure_dirs, removed_settings_in_use
from .hmac_auth import verify_signed_request

# /api/outcomes/{metric} dispatches only through outcome.METRIC_FUNCTIONS, the
# single allowlist of externally addressable metrics. Never getattr() on the
# module: that reached db.connect and created files. The aggregate is served by
# GET /api/outcomes, so all_metrics is deliberately not individually addressable.
_OUTCOME_METRICS: dict[str, Callable[[str], dict[str, Any]]] = outcome.METRIC_FUNCTIONS


# --- Models ---

class TaskEventIn(BaseModel):
    # Numbers are bounded like the backfill model (app/backfill.py): a negative or
    # non-finite value would be summed into every outcome metric and forecast, and
    # counts are capped at 2**31-1 so token sums stay far inside SQLite's int64.
    # Text is bounded like the pull path (ingest.MAX_TEXT_LEN); the payload is
    # bounded by the request-body cap (Config.API_MAX_BODY_BYTES).
    event_id: str = Field(min_length=1, max_length=ingest.MAX_TEXT_LEN)
    correlation_id: str | None = Field(default=None, max_length=ingest.MAX_TEXT_LEN)
    session_id: str | None = Field(default=None, max_length=ingest.MAX_TEXT_LEN)
    agent_id: str | None = Field(default=None, max_length=ingest.MAX_TEXT_LEN)
    tier: str | None = Field(default=None, max_length=ingest.MAX_TEXT_LEN)
    event_type: str = Field(min_length=1, max_length=ingest.MAX_TEXT_LEN)
    timestamp: str | None = Field(default=None, max_length=ingest.MAX_TIMESTAMP_LEN)
    duration_ms: int | None = Field(default=None, ge=0, le=ingest.MAX_COUNT)
    cost_cents: float | None = Field(default=None, ge=0, le=ingest.MAX_COST_CENTS, allow_inf_nan=False)
    input_tokens: int | None = Field(default=None, ge=0, le=ingest.MAX_COUNT)
    output_tokens: int | None = Field(default=None, ge=0, le=ingest.MAX_COUNT)
    rework_count: int = Field(default=0, ge=0, le=ingest.MAX_COUNT)
    quality_score: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    payload: dict[str, Any] | None = None

    @field_validator("timestamp")
    @classmethod
    def _iso_timestamp(cls, value: str | None) -> str | None:
        # Stored as UTC ISO-8601, the same form as the server-side default. Anything
        # else would break the time-bucketed queries and never be purged.
        if value is None:
            return None
        parsed = ingest.parse_timestamp(value)
        if parsed is None:
            raise ValueError("timestamp must be an ISO-8601 date-time")
        return parsed.isoformat()


# --- Background tasks ---
# All blocking SQLite work runs in worker threads (asyncio.to_thread) so the
# event loop keeps serving requests such as /health.

_SYNC_LOCK = threading.Lock()

# What GET /health reports, kept in process so /health never touches SQLite or the network
# (NB-01/NB-02). Written by lifespan and the background loops.
_HEALTH: dict[str, Any] = {
    "store_ready": False,      # db.init() finished
    "store_error": None,       # class name of the last SQLite error in a background loop
    "router_last": None,       # None (no pull yet), "ok", or the class name of the last failure
}


def _sync_locked() -> int:
    """Run one event-router sync; the loop and POST /api/sync never overlap."""
    with _SYNC_LOCK:
        return ingest.sync_from_router()


async def _run_retention_once() -> int:
    return await asyncio.to_thread(retention.purge_old_granular)


async def _run_scoring_once() -> int:
    return await asyncio.to_thread(prediction.score_forecasts)


async def _run_prewarm_once() -> dict:
    return await asyncio.to_thread(prediction.cache_prewarm_targets)


async def _ingest_loop() -> None:
    # A router that is down, slow or refusing the token never stops the service:
    # the sync raises, the loop logs one line and waits longer before the next try
    # (ingest.next_sync_delay doubles the interval per consecutive failure, capped).
    failures = 0
    while True:
        try:
            count = await asyncio.to_thread(_sync_locked)
            _HEALTH["router_last"] = "ok"
            _HEALTH["store_error"] = None
            if failures:
                print("[ingest] event-router reachable again")
            failures = 0
            if count:
                print(f"[ingest] pulled {count} events from event-router")
        except ingest.RouterUnavailable as exc:
            failures += 1
            _HEALTH["router_last"] = type(exc).__name__
            if exc.ingested:
                print(f"[ingest] pulled {exc.ingested} events from event-router before the error")
            print(f"[ingest] {exc}; next try in {ingest.next_sync_delay(failures):.0f}s")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            if isinstance(exc, sqlite3.Error):
                _HEALTH["store_error"] = type(exc).__name__
            else:
                _HEALTH["router_last"] = type(exc).__name__
            print(f"[ingest] error: {exc}; next try in {ingest.next_sync_delay(failures):.0f}s")
        await asyncio.sleep(ingest.next_sync_delay(failures))


async def _retention_loop() -> None:
    # Run once per RETENTION_INTERVAL_SEC (default one hour)
    while True:
        try:
            await asyncio.sleep(Config.RETENTION_INTERVAL_SEC)
            # Before the purge, which deletes the events a forecast is compared with.
            # A failure here must not stop the purge.
            try:
                scored = await _run_scoring_once()
                if scored:
                    print(f"[accuracy] compared {scored} forecasts with the actual cost")
            except Exception as exc:  # noqa: BLE001
                print(f"[accuracy] error: {exc}")
            purged = await _run_retention_once()
            if purged:
                print(f"[retention] purged {purged} stale events")
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            print(f"[retention] error: {exc}")


async def _prewarm_loop() -> None:
    """Daily at CACHE_PREWARM_HOUR (UTC): compute pre-warm targets and log the count."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            target = now.replace(hour=Config.CACHE_PREWARM_HOUR, minute=0, second=0, microsecond=0)
            if target <= now:
                # Roll to the same hour tomorrow. Use timedelta, NOT
                # replace(day=day+1), which raises "day is out of range for
                # month" on month-end (e.g. Jun 30 -> day 31).
                target = target + timedelta(days=1)
            seconds = max(60, (target - now).total_seconds())
            await asyncio.sleep(seconds)
            targets = await _run_prewarm_once()
            print(f"[prewarm] {len(targets['targets'])} agents identified for pre-warming at {now.isoformat()}")
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            # Defensive: never let an error here spin the loop with no sleep;
            # a tight error loop fills the disk with log lines.
            print(f"[prewarm] error: {exc}")
            await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    removed = removed_settings_in_use()
    if removed:
        print(f"[config] warning: these settings were removed and have no effect: {', '.join(removed)}")
    ensure_dirs()
    db.init()
    _HEALTH["store_ready"] = True
    ingest_task = asyncio.create_task(_ingest_loop())
    retention_task = asyncio.create_task(_retention_loop())
    prewarm_task = asyncio.create_task(_prewarm_loop())
    yield
    for t in (ingest_task, retention_task, prewarm_task):
        t.cancel()
    await asyncio.gather(ingest_task, retention_task, prewarm_task, return_exceptions=True)


app = FastAPI(title="Metrics Engine", version=__version__, lifespan=lifespan)

STATIC_DIR = Path(__file__).parent / "static"
TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# --- API token and request-size gate ---

@app.middleware("http")
async def _api_gate(request: Request, call_next):
    """Bearer token on every route except api_auth.is_open_path; body cap on POSTs.

    Fails closed: with METRICS_API_TOKEN unset the protected routes answer 503.
    The checks run before the body is read or any handler is called.
    """
    if api_auth.is_open_path(request.url.path):
        return await call_next(request)
    token = api_auth.configured_token()
    if not token:
        return JSONResponse(
            {"detail": f"API disabled: {api_auth.TOKEN_ENV} not set"}, status_code=503
        )
    if not api_auth.verify_bearer(request.headers.get("authorization"), token):
        return JSONResponse(
            {"detail": "missing or invalid bearer token"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    if request.method in ("POST", "PUT", "PATCH"):
        content_length = request.headers.get("content-length")
        if content_length is None:
            # No Content-Length and no Transfer-Encoding means no body (RFC 9112).
            if "transfer-encoding" in request.headers:
                return JSONResponse({"detail": "Content-Length required"}, status_code=411)
        elif (
            not (content_length.isascii() and content_length.isdigit())
            or int(content_length) > Config.API_MAX_BODY_BYTES
        ):
            return JSONResponse(
                {"detail": "request body too large or invalid Content-Length"}, status_code=413
            )
    return await call_next(request)


# --- Health & dashboard ---

@app.get("/health")
async def health() -> JSONResponse:
    """health/v1 (app/health_v1.py) from in-process state only: no SQLite, no network.
    The store is required; the event-router pull is optional. Older fields are kept."""
    checks = []
    if not _HEALTH["store_ready"]:
        checks.append(health_v1.check("store", "down", "not initialised"))
    elif _HEALTH["store_error"]:
        checks.append(health_v1.check("store", "down", _HEALTH["store_error"]))
    else:
        checks.append(health_v1.check("store", "ok", "initialised"))
    token_set = bool(os.environ.get("EVENT_ROUTER_TOKEN", "").strip()
                     or os.environ.get("EVENT_ROUTER_TOKEN_FILE", "").strip())
    last = _HEALTH["router_last"]
    if not (Config.EVENT_ROUTER_URL or "").strip() or not token_set:
        checks.append(health_v1.check("event_router", "off", "pull ingest not configured"))
    elif last is None:
        checks.append(health_v1.check("event_router", "ok", "first pull pending"))
    elif last == "ok":
        checks.append(health_v1.check("event_router", "ok", "last pull ok"))
    else:
        checks.append(health_v1.check("event_router", "degraded", f"last pull failed ({last})"))
    body, code = health_v1.document("metrics-engine", __version__, checks, extra={
        "service": "metrics-engine",
        "prds": ["15-outcome-measurement", "16-predictive-scaling"],
    })
    return JSONResponse(body, status_code=code, headers=health_v1.HEADERS)


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    return templates.TemplateResponse(request, "dashboard.html", {})


# --- Ingestion ---

@app.post("/api/events/ingest")
def post_event(evt: TaskEventIn) -> JSONResponse:
    accepted = ingest.ingest_external_task_event(
        event_id=evt.event_id,
        correlation_id=evt.correlation_id,
        session_id=evt.session_id,
        agent_id=evt.agent_id,
        tier=evt.tier,
        event_type=evt.event_type,
        timestamp=evt.timestamp,
        duration_ms=evt.duration_ms,
        cost_cents=evt.cost_cents,
        input_tokens=evt.input_tokens,
        output_tokens=evt.output_tokens,
        rework_count=evt.rework_count,
        quality_score=evt.quality_score,
        payload=evt.payload,
    )
    return JSONResponse({"event_id": evt.event_id, "stored": accepted}, status_code=202)


@app.post("/api/sync")
def force_sync() -> dict[str, int]:
    try:
        return {"ingested": _sync_locked()}
    except ingest.RouterUnavailable as exc:
        # The reason (router address, auth failure) goes to the service log, not
        # to the caller.
        print(f"[ingest] POST /api/sync: {exc}")
        raise HTTPException(
            status_code=503,
            detail={"error": "event-router unavailable; see the service log", "ingested": exc.ingested},
        ) from None


# --- Outcome metrics ---

@app.get("/api/outcomes")
def get_outcomes(period: str = Query(default="7d", pattern="^(24h|7d|30d)$")) -> dict[str, Any]:
    return outcome.all_metrics(period)


@app.get("/api/outcomes/{metric}")
def get_one_outcome(metric: str, period: str = Query(default="7d", pattern="^(24h|7d|30d)$")) -> dict[str, Any]:
    fn = _OUTCOME_METRICS.get(metric)
    if fn is None:
        raise HTTPException(404, f"unknown metric: {metric}")
    return fn(period)


# --- Daily totals of purged events ---

def _day_text(value: Any) -> Any:
    # pydantic also reads a number as a Unix timestamp, so "0" would be 1970-01-01.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("must be a day as YYYY-MM-DD")
    return value


Day = Annotated[date, BeforeValidator(_day_text)]


@app.get("/api/rollups")
def daily_rollups(
    metric: Literal["task_dispatches_daily", "task_completes_daily", "task_cost_cents_daily"] | None = None,
    start: Day | None = None,
    end: Day | None = None,
    limit: int = Query(default=1000, ge=1, le=5000),
    offset: int = Query(default=0, ge=0, le=2**31 - 1),
) -> dict[str, Any]:
    """Daily totals kept after the granular events were purged, newest day first."""
    return {"rollups": db.daily_rollups(metric, start and start.isoformat(), end and end.isoformat(), limit, offset)}


# --- Predictions ---

@app.get("/api/predictions")
def get_predictions() -> dict[str, Any]:
    return prediction.all_predictions()


@app.get("/api/predictions/cost")
def get_cost_forecast(horizon: str = Query(default="24h", pattern="^(24h|7d|30d)$")) -> dict[str, Any]:
    return prediction.cost_forecast(horizon)


@app.get("/api/predictions/session/{session_id}")
def get_session_trajectory(session_id: str) -> dict[str, Any]:
    return prediction.session_trajectory(session_id)


@app.get("/api/predictions/demand/hourly")
def hourly_demand() -> dict[str, Any]:
    return prediction.hourly_demand_curve()


@app.get("/api/predictions/demand/weekly")
def weekly_demand() -> dict[str, Any]:
    return prediction.weekly_demand_curve()


@app.get("/api/predictions/prewarm")
def prewarm() -> dict[str, Any]:
    return prediction.cache_prewarm_targets()


@app.get("/api/predictions/mape")
def mape(
    metric: str = "cost", horizon: str | None = Query(default=None, pattern="^(24h|7d|30d)$"),
) -> dict[str, Any]:
    return prediction.mape_recent(metric, horizon=horizon)


# --- Reports ---

@app.post("/api/reports/weekly-digest")
def post_weekly_digest() -> dict[str, Any]:
    return reports.generate_weekly_digest()


@app.get("/api/reports")
def list_reports() -> dict[str, Any]:
    return {"reports": reports.list_reports()}


# --- Combined dashboard data ---

@app.get("/api/dashboard")
def dashboard_data() -> dict[str, Any]:
    return {
        "outcomes_7d": outcome.all_metrics("7d"),
        "predictions": prediction.all_predictions(),
        "refresh_interval_sec": Config.DASHBOARD_REFRESH_SEC,
    }


@app.get("/api/cost-events")
def cost_events(limit: int = Query(default=25, ge=1, le=200)) -> dict[str, Any]:
    """Cost events ingested from Event Router — correlation_id-joinable against
    Event Router's /events and Agent Economics' cost_events."""
    return {"events": db.recent_cost_events(limit=limit)}


# --- Cost backfill (POST /api/backfill/costs; see docs/backfill-endpoint.md) ---

_JSON_SCALARS = (str, int, float, bool, type(None))


def _validation_detail(exc: ValidationError) -> list[dict[str, Any]]:
    """Pydantic errors without input values; ctx values made JSON-safe."""
    errors = exc.errors(include_input=False, include_url=False)
    for err in errors:
        ctx = err.get("ctx")
        if ctx:
            err["ctx"] = {k: (v if isinstance(v, _JSON_SCALARS) else str(v)) for k, v in ctx.items()}
    return errors


@app.exception_handler(RequestValidationError)
async def _request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 without echoing input values. FastAPI's default handler echoes them,
    and a rejected ``Infinity``/``NaN`` cannot be rendered as JSON (it raised 500)."""
    errors = []
    for err in exc.errors():
        err = {k: v for k, v in err.items() if k not in ("input", "url")}
        ctx = err.get("ctx")
        if ctx:
            err["ctx"] = {k: (v if isinstance(v, _JSON_SCALARS) else str(v)) for k, v in ctx.items()}
        errors.append(err)
    return JSONResponse({"detail": errors}, status_code=422)


@app.post("/api/backfill/costs")
async def backfill_costs(request: Request) -> JSONResponse:
    secret = os.environ.get("METRICS_BACKFILL_HMAC_SECRET", "")
    if not secret:
        return JSONResponse(
            {"detail": "backfill endpoint disabled: METRICS_BACKFILL_HMAC_SECRET not set"},
            status_code=503,
        )

    max_bytes = Config.BACKFILL_MAX_BODY_BYTES
    content_length = request.headers.get("content-length")
    if content_length is None:
        return JSONResponse({"detail": "Content-Length required"}, status_code=411)
    if not (content_length.isascii() and content_length.isdigit()) or int(content_length) > max_bytes:
        return JSONResponse({"detail": "request body too large or invalid Content-Length"}, status_code=413)

    raw = await request.body()
    if len(raw) > max_bytes:
        return JSONResponse({"detail": "request body too large or invalid Content-Length"}, status_code=413)

    if not verify_signed_request(
        raw,
        request.headers.get("x-metrics-backfill-timestamp"),
        request.headers.get("x-metrics-backfill-signature"),
        secret,
        time.time(),
        Config.BACKFILL_SIGNATURE_MAX_SKEW_SEC,
    ):
        return JSONResponse({"detail": "invalid, missing or stale signature"}, status_code=401)

    try:
        req = backfill.BackfillRequest.model_validate_json(raw)
    except ValidationError as exc:
        if {e["type"] for e in exc.errors()} == {"json_invalid"}:
            return JSONResponse({"detail": "request body is not valid JSON"}, status_code=400)
        return JSONResponse({"detail": _validation_detail(exc)}, status_code=422)

    try:
        result = await asyncio.to_thread(backfill.apply_cost_candidates, req)
    except sqlite3.OperationalError as exc:
        print(f"[backfill] metrics store busy: {exc}")
        return JSONResponse(
            {"detail": "metrics store busy"}, status_code=503, headers={"Retry-After": "5"}
        )
    return JSONResponse(result, status_code=200)
