# Briefing Document: bulletproof-metrics-engine 1.4.0

This document describes bulletproof-metrics-engine 1.4.0, released 2026-12-20, public at github.com/BulletproofSoftwareAI/bulletproof-metrics-engine, open for anyone to install.

## What it is

A small service that turns the events of your AI agents into metrics and forecasts. It answers questions such as: How many tasks were completed? How long did they take? What did a completed task cost? It has a dashboard and an API.

## How it works

Events come in two ways: the service pulls them from bulletproof-event-router (1.1.0 or later) through its API, or any program sends them to `POST /api/events/ingest`. It never opens the router's database. The events are stored in SQLite, and the metrics are computed at each request.

Detailed events are kept for 90 days by default. Daily totals are kept longer, but no page or API shows them yet.

## The eight metrics

| Metric | What it answers |
|---|---|
| `completion_rate` | Share of ended tasks that were completed |
| `ttr` | Time from dispatch to the end: median, p95 and mean |
| `first_pass_rate` | Share of completed tasks without a retry |
| `rework_frequency` | Average number of retries for each completed task |
| `quality_trend` | Average quality score for each day |
| `recovery_rate` | Share of tasks that failed at least once and were still completed |
| `context_efficiency` | Output tokens as a share of all tokens |
| `cost_per_outcome` | Cost for each completed task |

Each can be read for 24 hours, 7 days or 30 days.

## Forecasts

- Demand for each hour of the day and each day of the week
- Cost for the next 24 hours, 7 days and 30 days
- Cost of the next tasks in a session

These are plain statistics from past events, not machine learning.

## What is new in 1.4.0

`GET /health` uses the suite's common format, `health/v1`. It says `degraded` after a failed pull from event-router, and `down` with HTTP 503 while the database is not initialized or after a database error during such a pull, until the next pull succeeds. Other database errors do not change it. Before, it always said `ok`, so check your monitoring rules.

## Install

Clone the repository and set the token as the [README](../README.md#quick-start-standalone-no-event-router) shows. Then:

```
docker compose up -d
curl -s http://127.0.0.1:8086/health
```

The README also shows how to send a first task and read its metric.

## Known limits

- For events from event-router, the quality score only says whether a delivery succeeded.
- The forecast accuracy covers only forecasts that somebody requested, and starts about a day after the first one.
- One shared token; there are no user accounts. Without a token set, the API answers 503.
- It speaks plain HTTP. Keep it on this computer or behind a TLS proxy.
