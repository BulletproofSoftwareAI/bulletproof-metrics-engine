# Cost Backfill Endpoint: `POST /api/backfill/costs`

The backfill endpoint fills missing cost and token data on `task_events` rows based on matched candidates from the agent-economics `cost_events` table. It is called by the observability bridge daemon (shipped in bulletproof-event-router as `runtime/bridge-daemon.py`) every 30 seconds. Any client that can compute the HMAC signature below can call it.

## Authentication

The endpoint requires HMAC-SHA256 request signing. No HMAC secret → HTTP 503 (no Retry-After header).

### Headers

| Header | Value | Required |
|--------|-------|----------|
| `X-Metrics-Backfill-Timestamp` | 10-digit Unix seconds (current time ±300 s) | Yes |
| `X-Metrics-Backfill-Signature` | `sha256=<hex>` or bare hex | Yes |
| `Content-Length` | Exact byte count of body, 0..1,048,576 | Yes |

### Signing

```
HMAC-SHA256 over: "<timestamp>." + raw_body_bytes
Key:              METRICS_BACKFILL_HMAC_SECRET (UTF-8 bytes)
Output:           lowercase hex, optionally prefixed with "sha256="
```

Example with secret `obs-test-secret` and body `{"window":{...}}`:

```bash
# Timestamp
ts="1760000000"

# Body (raw bytes, no whitespace normalization)
body='{"window":{"start":"2026-10-07T17:00:00+00:00","end":"2026-10-07T17:32:00+00:00"},"candidates":[]}'

# Signature
sig=$(printf '%s' "$ts.$body" | openssl dgst -sha256 -hmac "obs-test-secret" -hex | cut -d' ' -f2)
# curl will add: X-Metrics-Backfill-Signature: sha256=$sig
```

**Skew tolerance:** ±300 seconds (default `BACKFILL_SIGNATURE_MAX_SKEW_SEC`, configurable).

## Request Body

Content-Type: `application/json`

```json
{
  "window": {
    "start": "2026-10-07T17:00:00+00:00",
    "end": "2026-10-07T17:32:00+00:00"
  },
  "candidates": [
    {
      "cost_event_id": 812345,
      "session_id": "4f6c2a1e-0b7d-4c55-9a51-2f0d1c3b9e77",
      "created_at": "2026-10-07T17:10:03.120000+00:00",
      "cost_cents": 0.255,
      "input_tokens": 750,
      "output_tokens": 360
    }
  ]
}
```

### Constraints

| Field | Constraint | Error |
|-------|-----------|-------|
| `window.start`, `window.end` | Timezone-aware ISO-8601 | 422 |
| `end - start` | 121..21,600 seconds (2 min 1 sec to 6 hours) | 422 |
| `candidates` | 0..2,000 items | 422 |
| `cost_event_id` | Integer ≥ 1, unique per request | 422 |
| `session_id` | String 1..100 characters | 422 |
| `created_at` | Timezone-aware, within `[start, end]` | 422 |
| `cost_cents` | Float 0..1e9, not NaN/inf | 422 |
| `input_tokens`, `output_tokens` | Integer 0..2,147,483,647 | 422 |
| Total request body | ≤ 1,048,576 bytes (env `BACKFILL_MAX_BODY_BYTES`) | 413 |

## Response

### Success (HTTP 200)

```json
{
  "window": {
    "start": "2026-10-07T17:00:00+00:00",
    "end": "2026-10-07T17:32:00+00:00"
  },
  "eligible_from": "2026-10-07T17:01:00+00:00",
  "eligible_through": "2026-10-07T17:31:00+00:00",
  "candidates_received": 1,
  "sessions": 1,
  "task_events_considered": 2,
  "outside_eligible_window": 0,
  "unparsable_timestamp": 0,
  "no_match_within_60s": 1,
  "unchanged": 0,
  "updated": 1,
  "updated_event_ids": ["evt-abc123"],
  "updated_event_ids_truncated": false
}
```

**Fields:**

- **`eligible_from`, `eligible_through`**: The interior window `[start + 60s, end - 60s]` where task_events are eligible for filling. This ensures the endpoint sees all candidates within 60 s of each task's timestamp.
- **`candidates_received`**: Count of candidates in the request.
- **`sessions`**: Distinct `session_id` values among candidates.
- **`task_events_considered`**: Count of task_events with `event_type` `task.dispatch` or `task.complete`, `correlation_id` equal to a candidate `session_id`, and `cost_cents` NULL or 0.
- **`outside_eligible_window`**: task_events with `timestamp` outside the eligible window.
- **`unparsable_timestamp`**: task_events whose `timestamp` is not valid ISO-8601.
- **`no_match_within_60s`**: task_events with no candidate within 60 seconds.
- **`unchanged`**: task_events whose best candidate's values (`cost_cents`, `input_tokens`, `output_tokens`) equal the row's current values, so the guarded UPDATE changed nothing (e.g. a zero-cost replay).
- **`updated`**: task_events successfully filled.
- **`updated_event_ids`**: First 500 event IDs updated (capped; `truncated` flag indicates more).

### Error Responses

| Code | When | Body |
|------|------|------|
| **503** | Secret not set | `{"detail": "backfill endpoint disabled: METRICS_BACKFILL_HMAC_SECRET not set"}` |
| **411** | `Content-Length` header missing | `{"detail": "Content-Length required"}` |
| **413** | Body too large or `Content-Length` invalid | `{"detail": "request body too large or invalid Content-Length"}` |
| **401** | Missing, malformed, stale, or invalid signature | `{"detail": "invalid, missing or stale signature"}` |
| **400** | Not valid JSON | `{"detail": "request body is not valid JSON"}` |
| **422** | Schema violation (type, range, missing field) | `{"detail": [{"type": "...", "loc": [...], ...}]}` |
| **503** | SQLite store busy | `{"detail": "metrics store busy"}` with `Retry-After: 5` |

## Configuration

| Variable | Default | Type | Purpose |
|----------|---------|------|---------|
| `METRICS_BACKFILL_HMAC_SECRET` | (unset) | string | HMAC signing key. Unset → 503. |
| `BACKFILL_MAX_BODY_BYTES` | 1,048,576 | int | Maximum request body in bytes |
| `BACKFILL_SIGNATURE_MAX_SKEW_SEC` | 300 | int | Timestamp skew tolerance in seconds |
| `SQLITE_BUSY_TIMEOUT_SEC` | 15 | float | SQLite lock wait timeout |

All are read from the environment at startup and per-request (`METRICS_BACKFILL_HMAC_SECRET` only).

## Matching Algorithm

For each task_event in the eligible window that has `cost_cents IS NULL OR cost_cents = 0`, and where `event_type` is `'task.dispatch'` or `'task.complete'`:

1. Find all candidates from the same session (matching `correlation_id` to candidate `session_id`).
2. Pick the candidate with the smallest `|candidate.created_at - task.timestamp|`.
3. If the gap is ≤ 60 seconds, fill the task_event with the candidate's values and commit.
4. Otherwise, record as "no match within 60s".

**Idempotency:** The `UPDATE` is guarded:
```sql
UPDATE task_events SET cost_cents=?, input_tokens=?, output_tokens=?
WHERE event_id=? AND (cost_cents IS NULL OR cost_cents = 0)
AND NOT (cost_cents IS ? AND input_tokens IS ? AND output_tokens IS ?)
```
Replayed requests return `unchanged` if the row's current values already match the candidate values (idempotency guard).

## Bridge Integration

The bridge calls this endpoint every 30 seconds in two modes:

### Cursor Tracking (High-Water Mark)

The cursor is a **high-water mark**: the start of the first window the catch-up has not processed. It is **never** terminal ("done"). State key: `metrics_backfill_catchup_cursor` in the bridge state file.

- **Seeded** (no cursor yet, or an unreadable one): `earliest cost_events.created_at - 120 s` if any cost events exist; otherwise the rolling-window start (`now - 5 s - 32 min`).
- **Legacy `"done"`** values migrate to the rolling-window start (`now - 5 s - 32 min`) and log `metrics backfill catch-up: migrated legacy 'done' to high-water mark <ts>`.
- **Advanced by each catch-up chunk** to `chunk_end - 120 s` (the overlap), i.e. the cursor moves forward one 30-minute step per chunk.
- **Held** when a chunk POST fails; the next cycle retries the same chunk (the UPDATE is guarded, so a replay is harmless).
- **Jumped forward to `rolling_end - 120 s`** only when the catch-up has reached its target (`rolling_start - 60 s`) **and** the rolling window in the same cycle succeeded. A failed rolling window leaves the cursor where it is, so the next cycle catches that range up.

### Rolling Window
Runs first in every cycle: `end = now - 5 s`, `start = end - 32 min`. Picks the closest candidate within 60 seconds of each unfilled task_event.

### Catch-up (Chunked Backfill)
Runs in every cycle after the rolling window. Starting at the cursor, it walks **forward** in 30-minute steps (each chunk is `[cursor, cursor + 30 min + 120 s]`, clamped to the target plus the overlap) until the cursor reaches `rolling_start - 60 s`. Chunks with no candidates are scanned but not POSTed.

**Rate limit:** At most **4 backfilled chunks and 48 candidate scans per cycle**. A chunk with more than 2,000 candidates is split recursively (up to depth 4) and each piece is sent as its own POST, so one counted chunk can produce several HTTP requests.

**Outage recovery:** An outage longer than 32 minutes (the rolling window width) is caught up from the cursor, within the 4-chunk / 48-scan caps, without manual intervention.

Once caught up, each cycle whose rolling window succeeds moves the cursor to `rolling_end - 120 s`, so the catch-up loop has nothing to do until a rolling window fails or the bridge is stopped for longer than the window.

## Monitoring

The metrics-engine application logs each backfill window:

```
[backfill] window=2026-10-07T17:00:00+00:00..2026-10-07T17:32:00+00:00 candidates=100 considered=50 updated=42
```

The bridge logs results and errors:

```
metrics-engine: backfilled cost/tokens on 42 task_events rows (window 2026-10-07T17:00:00+00:00..2026-10-07T17:32:00+00:00, candidates 100, ids [...])
```

On an HTTP error status:
```
metrics backfill POST HTTP <code>: <first 120 bytes of the body>
```

On a timeout (10-second socket), connection or other OS error:
```
metrics backfill POST error: <exception>
```

Catch-up progress (one per cycle, if advancing):
```
metrics backfill catch-up: cursor=2026-05-21T12:00:00+00:00 target=2026-10-07T15:55:00+00:00 posts=2 scans=12
```

## Secret Configuration

The endpoint is **off by default**: it answers 503 until `METRICS_BACKFILL_HMAC_SECRET` is set.

- **Variable:** `METRICS_BACKFILL_HMAC_SECRET` — a long random string (for example `openssl rand -hex 32`),
  shared with the caller (the bridge reads the same variable name).
- **Where to set it:** the service's environment — for Docker Compose, an `environment:` entry fed from an
  untracked dotenv file or your secret manager. Never commit the value.
- The secret is read from the environment on every request; it is never stored on the `Config` class.

On startup, if unset or empty, the endpoint returns 503 until the secret is available and the container is restarted.
