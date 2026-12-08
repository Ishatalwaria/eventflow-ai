# Load-Test Report: Event Ingestion and Outbox Relay

**Date:** 2026-12-08 · **Commits compared:** `5d12409` (baseline) vs the `perf/ingestion-throughput` branch

This report measures how fast EventFlow AI accepts events and relays them to Kafka, before and
after three changes:

1. **Batched Kafka publishing.** The outbox relay used to call `produce()` then `flush()` for
   every message (one broker round trip each) and update each row separately. It now produces a
   whole leased batch, flushes once, and marks every confirmed row in one `UPDATE`.
2. **SHA-256 API key checks.** API secrets were verified with PBKDF2 on every request. They are
   256-bit random values, so a single SHA-256 digest compared in constant time is enough.
3. **A per-client ingestion rate limit** (`EVENT_INGEST_RATE_LIMIT`, default `600/minute`). It
   protects the outbox from one noisy client. It was not reached in these runs (100 requests per run).

It also covers two problems the load test exposed, both fixed on the same branch (see
[Findings](#findings)).

## Environment

| Item | Value |
|---|---|
| Host | Windows 11, Docker Desktop (WSL 2), VM limited to 16 vCPU / 3.9 GB RAM |
| Topology | Single-node `docker compose` stack from this repository |
| API | gunicorn, 2 sync workers |
| Relay / workers | 1 `outbox-publisher`, 1 `kafka-consumer`, 1 `workflow-worker` |
| Kafka | 1 broker (KRaft), `acks=all`, idempotent producer |
| PostgreSQL | 16.6, default settings, 3 s statement timeout |

This is a development laptop, not production hardware. Absolute numbers will differ elsewhere.
The before/after ratios are what matter.

## Method

The script is [`scripts/loadtest/ingest_load.py`](../scripts/loadtest/ingest_load.py) (standard
library only). Each run:

- sends 100 batches of 50 `order.created` events (5,000 events) to `POST /api/v1/events/batch`
  from 4, 8 or 16 concurrent threads
- polls PostgreSQL until every event's domain outbox row is published to Kafka

**Isolation.** Only the `api` and `outbox-publisher` containers changed between variants. Both
images ran against the same database, broker and data, back to back. The services these
measurements don't touch were paused so their background CPU didn't skew the results:

- `kafka-consumer`, `workflow-worker`, `analytics-consumer`
- RabbitMQ and ClickHouse

A first attempt without pausing them gave unusable numbers: ClickHouse background merges took
300–500% CPU and results swung by 3× between identical runs.

**Auth cost** is the median latency of 40 sequential authenticated requests to an endpoint that
does almost no work (`GET /api/v1/events/<random uuid>`, which returns 404 after authentication).

## Results

### API key authentication

| | Baseline (PBKDF2) | New (SHA-256) | Change |
|---|---:|---:|---:|
| Median latency, authenticated no-op request | 242 ms | 30 ms | **8× faster** |
| Fastest request | 210 ms | 10 ms | 21× faster |

Each API request used to spend about 0.2–0.37 s of CPU just checking the key: 242–374 ms across
runs, depending on host load. With 2 gunicorn workers, that alone capped the API at about 5–8
requests per second.

### Ingestion and relay (5,000 events per run)

| Concurrency | Variant | Ingest (events/s) | Batch latency p50 / p95 | Relay to Kafka (events/s) | Relay finished after ingest |
|---:|---|---:|---:|---:|---:|
| 4 | Baseline | 219 | 0.88 s / 1.12 s | 124 | +17.5 s |
| 4 | **New** | **236** | 0.77 s / 1.26 s | **224** | **+1.2 s** |
| 8 | Baseline | 111 | 3.44 s / 4.37 s | 104 | +3.0 s |
| 8 | **New** | **258** | **1.47 s / 1.90 s** | **247** | **+0.9 s** |
| 16 | Baseline | 115 | 6.78 s / 7.16 s | 112 | +1.3 s |
| 16 | **New** | **264** | **2.73 s / 3.59 s** | **252** | **+0.8 s** |

All 600 requests returned `200`, and every event was accepted and relayed.

**Ingestion.** At realistic concurrency (8–16), throughput rose from about 113 to about 260
events/s (**2.3×**), and median batch latency fell by about 60%.

**Relay.** The baseline relay topped out at about 104–124 events/s and fell behind whenever
ingestion was faster (17.5 s behind at concurrency 4). The new relay kept up with ingestion in
every run and finished within about 1 s of the last request. So these runs never reached its
ceiling. Relay logs show batches of 100 confirmed in 0.1–0.3 s when the database is quiet, which
works out to roughly 300–700 events/s.

**Throughput no longer rises with concurrency.** Above 8 concurrent clients, extra concurrency
only adds latency, because the 2 API workers are saturated. Ingestion is now bound by per-event
database work in the API (each event inserts an event, a workflow, a log entry and an outbox row),
not by authentication or the relay.

### End-to-end processing (for context; not changed by this work)

A separate baseline run took 1,000 events through the whole pipeline: Kafka → RabbitMQ →
workflow saga → lifecycle analytics. It completed in 291 s, about **3.4 events/s end to end**,
with every workflow `SUCCEEDED`.

The bottleneck is the single `workflow-worker`, which processes one RabbitMQ task at a time
across six saga stages per order. Kafka consumer lag stayed at zero throughout, and RabbitMQ
held the backlog. None of the changes above affect this stage. Scaling it means running more
worker replicas, which is safe because stage attempts are idempotent per
`(workflow, stage, direction, attempt)`. This repository's Compose file doesn't do that yet.

## Findings

1. **The outbox backlog gauge crashed the relay under load.** Every 15 s the relay counted
   unpublished rows for a Prometheus gauge. No index covered `published_at IS NULL`, so under
   load the count scanned the whole table and hit the 3 s statement timeout. The exception
   escaped the loop and restarted the publisher container. Fixes:
   - a partial index, `outbox_unpublished_idx` (migration `processing/0004`)
   - a failed sample is now logged and skipped instead of stopping the relay
2. **Compose didn't pass the rate-limit settings.** `AUTH_RATE_LIMIT` and `NUM_PROXIES` existed
   in settings and `.env.example` but weren't in `docker-compose.yml`, so they couldn't be
   changed in Docker. They are now passed through, along with `EVENT_INGEST_RATE_LIMIT`.

## Rollout note

API keys with an old PBKDF2 hash keep working. The first successful request replaces the
stored hash with the SHA-256 digest. Code from before this change can't verify the new digests,
so if you ever roll back past it, rotate the affected keys.

## Reproducing

```bash
docker compose up -d --build
TOKEN=$(docker compose exec -T api python manage.py client_credentials create --name loadtest \
  | sed -n 's/.*Token (shown once): //p')

# Ingestion + relay only (pause the downstream services first, as in this report)
docker compose stop kafka-consumer workflow-worker analytics-consumer clickhouse rabbitmq
python scripts/loadtest/ingest_load.py --token "$TOKEN" --batches 100 --concurrency 8 \
  --watch-pipeline --relay-only
docker compose start clickhouse rabbitmq kafka-consumer workflow-worker analytics-consumer

# Whole pipeline: seed the catalog (and raise stock) so orders can succeed
docker compose exec -T api python manage.py seed_commerce_demo
python scripts/loadtest/ingest_load.py --token "$TOKEN" --batches 20 --concurrency 8 --watch-pipeline
```

Load-test events use the correlation ID `loadtest-<run id>`. With the workflow worker paused,
relay-only runs leave their workflows queued. Start the worker to process them, or delete that
client's test data afterwards.
