"""Load-test event ingestion and the asynchronous pipeline behind it.

Standard library only. Sends ``--batches`` batches of ``--batch-size`` order events to
``POST /api/v1/events/batch`` from ``--concurrency`` threads, then (with
``--watch-pipeline``) polls PostgreSQL through ``docker compose`` until every outbox
row from this run is published and every workflow has reached a terminal state.

Example (local Docker stack, token from ``manage.py client_credentials create``):

    python scripts/loadtest/ingest_load.py --token "$TOKEN" \\
        --batches 100 --concurrency 8 --watch-pipeline

The report in docs/load-test-report.md was produced with this script.
"""

import argparse
import json
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

DOMAIN_TOPIC = "eventflow.domain.events.v1"
TERMINAL_STATES = ("SUCCEEDED", "FAILED", "CANCELLED", "DEAD_LETTERED")


def make_event(run_id, index):
    sku = "ITEM-KEYBOARD" if index % 2 == 0 else "ITEM-MOUSE"
    return {
        "event_type": "order.created",
        "schema_version": 1,
        "source": "loadtest",
        "idempotency_key": f"loadtest-{run_id}-{index}",
        "occurred_at": datetime.now(UTC).isoformat(),
        "correlation_id": f"loadtest-{run_id}",
        "payload": {
            "order_id": f"LT-{run_id}-{index}",
            "currency": "USD",
            "total_minor_units": 1000 + index,
            "items": [{"sku": sku, "quantity": 1}],
        },
    }


def post_batch(url, token, events):
    body = json.dumps({"events": events}).encode()
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        exc.read()
        status = exc.code
    except (urllib.error.URLError, TimeoutError):
        status = 0
    return status, (time.perf_counter() - started) * 1000


def percentile(values, pct):
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def psql(sql, *, db_user, db_name):
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", "db", "psql", "-U", db_user, "-d", db_name, "-tAc"]
        + [sql],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def watch_pipeline(run_id, started, *, db_user, db_name, timeout, relay_only=False):
    """Poll PostgreSQL and record when each stage of the pipeline finished for this run.

    * domain outbox drained: every ingested event was relayed to Kafka (relay throughput)
    * workflows terminal: every workflow finished its saga (worker throughput)
    * pipeline drained: all outbox rows, lifecycle events included, are published
    """
    tag = f"loadtest-{run_id}"
    terminal = ",".join(f"'{state}'" for state in TERMINAL_STATES)
    run_rows = "JOIN events_event e ON e.id = o.event_id WHERE e.correlation_id = '" + tag + "'"
    counts_sql = (
        "SELECT "
        "(SELECT count(*) FROM processing_outboxmessage o "
        + run_rows
        + f" AND o.topic = '{DOMAIN_TOPIC}' AND o.published_at IS NULL), "
        "(SELECT count(*) FROM workflows_workflow w JOIN events_event e ON e.id = w.event_id "
        f"WHERE e.correlation_id = '{tag}' AND w.state NOT IN ({terminal})), "
        "(SELECT count(*) FROM processing_outboxmessage o "
        + run_rows
        + " AND o.published_at IS NULL)"
    )
    done = {"domain_outbox": None, "workflows": None, "pipeline": None}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and done["pipeline"] is None:
        if relay_only and done["domain_outbox"] is not None:
            break
        domain_left, workflows_left, outbox_left = map(
            int, psql(counts_sql, db_user=db_user, db_name=db_name).split("|")
        )
        elapsed = time.perf_counter() - started
        if done["domain_outbox"] is None and domain_left == 0:
            done["domain_outbox"] = elapsed
        if done["workflows"] is None and workflows_left == 0:
            done["workflows"] = elapsed
        if done["workflows"] is not None and outbox_left == 0:
            done["pipeline"] = elapsed
        else:
            time.sleep(0.5)
    states = psql(
        "SELECT w.state, count(*) FROM workflows_workflow w "
        f"JOIN events_event e ON e.id = w.event_id WHERE e.correlation_id = '{tag}' "
        "GROUP BY w.state ORDER BY w.state",
        db_user=db_user,
        db_name=db_name,
    )
    return done, dict(line.split("|") for line in states.splitlines())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--token", required=True, help="Bearer API client token.")
    parser.add_argument("--batches", type=int, default=100)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--watch-pipeline", action="store_true")
    parser.add_argument(
        "--relay-only",
        action="store_true",
        help="With --watch-pipeline, stop once every event is relayed to Kafka "
        "(use when the downstream consumers are paused to isolate ingestion).",
    )
    parser.add_argument("--pipeline-timeout", type=float, default=900)
    parser.add_argument("--db-user", default="eventflow-user")
    parser.add_argument("--db-name", default="eventflow")
    args = parser.parse_args()

    run_id = uuid.uuid4().hex[:8]
    url = f"{args.base_url.rstrip('/')}/api/v1/events/batch"
    batches = [
        [make_event(run_id, b * args.batch_size + i) for i in range(args.batch_size)]
        for b in range(args.batches)
    ]
    latencies, statuses, lock = [], {}, threading.Lock()

    def send(events):
        status, ms = post_batch(url, args.token, events)
        with lock:
            statuses[status] = statuses.get(status, 0) + 1
            if status == 200:
                latencies.append(ms)

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        list(pool.map(send, batches))
    ingest_seconds = time.perf_counter() - started

    accepted = len(latencies) * args.batch_size
    report = {
        "run_id": run_id,
        "batches": args.batches,
        "batch_size": args.batch_size,
        "concurrency": args.concurrency,
        "http_statuses": {str(k): v for k, v in sorted(statuses.items())},
        "events_accepted": accepted,
        "ingest_seconds": round(ingest_seconds, 2),
        "ingest_events_per_second": round(accepted / ingest_seconds, 1),
    }
    if latencies:
        report["request_latency_ms"] = {
            "p50": round(statistics.median(latencies)),
            "p95": round(percentile(latencies, 95)),
            "p99": round(percentile(latencies, 99)),
            "max": round(max(latencies)),
        }
    if args.watch_pipeline and accepted:
        done, states = watch_pipeline(
            run_id,
            started,
            db_user=args.db_user,
            db_name=args.db_name,
            timeout=args.pipeline_timeout,
            relay_only=args.relay_only,
        )
        for stage, seconds in done.items():
            report[f"{stage}_done_seconds"] = seconds and round(seconds, 1)
        if done["domain_outbox"]:
            report["relay_events_per_second"] = round(accepted / done["domain_outbox"], 1)
        if done["workflows"]:
            report["end_to_end_events_per_second"] = round(accepted / done["workflows"], 1)
        report["workflow_states"] = states
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
