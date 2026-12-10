"""Concurrent SET/GET benchmark for the distributed KV cluster."""
import csv
import os
import sys
import threading
import time
import requests
from requests.adapters import HTTPAdapter

from consistent_hash import ConsistentHash

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
NUM_THREADS = int(os.getenv("NUM_THREADS", "16"))
OPS_PER_THREAD = int(os.getenv("OPS_PER_THREAD", "500"))
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "10"))
RUN_LABEL = os.getenv("RUN_LABEL", "manual")
CSV_FILE = os.getenv("CSV_FILE", "benchmark_results.csv")
MAX_LOGGED_PROBLEMS = 5

# "direct": hash each key on the same ring as the coordinator and send the
# request straight to the owning KV store. "coordinator": go through the proxy.
ROUTING = os.getenv("ROUTING", "direct")
NODE_MAP = {
    "http://kv1:8080": os.getenv("KV1_URL", "http://127.0.0.1:8081"),
    "http://kv2:8080": os.getenv("KV2_URL", "http://127.0.0.1:8082"),
    "http://kv3:8080": os.getenv("KV3_URL", "http://127.0.0.1:8083"),
}
hash_ring = ConsistentHash(list(NODE_MAP.keys()), replicas=100)


def url_for(key):
    if ROUTING == "coordinator":
        return f"{BASE_URL}/{key}"
    return f"{NODE_MAP[hash_ring.get_node(key)]}/{key}"


_log_lock = threading.Lock()
_logged = 0

if NUM_THREADS < 1 or OPS_PER_THREAD < 1:
    raise SystemExit("NUM_THREADS and OPS_PER_THREAD must be positive.")

def log_problem(message):
    global _logged
    with _log_lock:
        _logged += 1
        if _logged <= MAX_LOGGED_PROBLEMS:
            print(message)
        elif _logged == MAX_LOGGED_PROBLEMS + 1:
            print("(Further errors suppressed.)")

def make_session():
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=3, pool_maxsize=1, max_retries=0)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.trust_env = False
    return s

def run_worker(op, worker_id, barrier):
    session = make_session()
    latencies = []
    ok = mismatch = errors = 0
    start_index = worker_id * OPS_PER_THREAD
    barrier.wait()
    for i in range(start_index, start_index + OPS_PER_THREAD):
        key = f"key_{i}"
        value = f"value_{i}"
        started = time.perf_counter()
        try:
            if op == "set":
                response = session.put(
                    url_for(key), json={"value": value},
                    timeout=REQUEST_TIMEOUT
                )
                response.raise_for_status()
                ok += 1
            else:
                response = session.get(url_for(key), timeout=REQUEST_TIMEOUT)
                response.raise_for_status()
                if response.json().get("value") == value:
                    ok += 1
                else:
                    mismatch += 1
                    log_problem(f"Mismatch for {key}")
        except Exception as exc:
            errors += 1
            log_problem(f"{op.upper()} {key} failed: {exc}")
        finally:
            latencies.append(time.perf_counter() - started)
    session.close()
    return latencies, ok, mismatch, errors

def percentile(sorted_values, pct):
    if not sorted_values:
        return float("nan")
    return sorted_values[min(len(sorted_values)-1, int((pct/100)*(len(sorted_values)-1)))] * 1000

def run_phase(op):
    barrier = threading.Barrier(NUM_THREADS + 1)
    results = [None] * NUM_THREADS
    def target(i):
        results[i] = run_worker(op, i, barrier)
    threads = [threading.Thread(target=target, args=(i,)) for i in range(NUM_THREADS)]
    for t in threads:
        t.start()
    started = time.perf_counter()
    barrier.wait()
    for t in threads:
        t.join()
    elapsed = time.perf_counter() - started

    latencies = []
    ok = mismatch = errors = 0
    for result in results:
        values, good, bad, failed = result
        latencies.extend(values)
        ok += good
        mismatch += bad
        errors += failed
    latencies.sort()
    completed = len(latencies)
    avg = sum(latencies) * 1000 / completed if completed else float("nan")
    failed = mismatch + errors
    row = {
        "phase": op.upper(),
        "completed": completed,
        "successful": ok,
        "mismatches": mismatch,
        "errors": errors,
        "error_rate_pct": 100 * failed / completed if completed else 0,
        "elapsed_seconds": elapsed,
        "throughput_ops_sec": completed / elapsed if elapsed else 0,
        "avg_latency_ms": avg,
        "p50_latency_ms": percentile(latencies, 50),
        "p95_latency_ms": percentile(latencies, 95),
        "p99_latency_ms": percentile(latencies, 99),
    }
    print(
        f"{op.upper()}: completed={completed} ok={ok} mismatch={mismatch} "
        f"errors={errors} error_rate={row['error_rate_pct']:.2f}% "
        f"time={elapsed:.2f}s throughput={row['throughput_ops_sec']:.1f} ops/s "
        f"avg={avg:.2f} ms p50={row['p50_latency_ms']:.2f} ms "
        f"p95={row['p95_latency_ms']:.2f} ms p99={row['p99_latency_ms']:.2f} ms"
    )
    return row

def save_results(rows):
    fields = ["run_label", "threads", "operations_per_thread", "phase", "completed",
              "successful", "mismatches", "errors", "error_rate_pct", "elapsed_seconds",
              "throughput_ops_sec", "avg_latency_ms", "p50_latency_ms",
              "p95_latency_ms", "p99_latency_ms"]
    exists = os.path.exists(CSV_FILE)
    with open(CSV_FILE, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            writer.writeheader()
        for row in rows:
            writer.writerow({"run_label": RUN_LABEL, "threads": NUM_THREADS,
                             "operations_per_thread": OPS_PER_THREAD, **row})

if __name__ == "__main__":
    phases = sys.argv[1:] or ["set", "get"]
    if any(p not in ("set", "get") for p in phases):
        sys.exit("Usage: python benchmark.py [set] [get]")
    target = BASE_URL if ROUTING == "coordinator" else ", ".join(NODE_MAP.values())
    print(f"Routing: {ROUTING} -> {target} | threads={NUM_THREADS} | ops/thread={OPS_PER_THREAD}")
    rows = []
    for phase in phases:
        print(f"\nRunning {phase.upper()}...")
        rows.append(run_phase(phase))
    save_results(rows)
    total = sum(r["completed"] for r in rows)
    failures = sum(r["errors"] + r["mismatches"] for r in rows)
    elapsed = sum(r["elapsed_seconds"] for r in rows)
    weighted_avg = sum(r["avg_latency_ms"] * r["completed"] for r in rows) / total if total else float("nan")
    print(f"\nOVERALL: {total} operations | throughput={total/elapsed:.1f} ops/s "
          f"| avg_latency={weighted_avg:.2f} ms "
          f"| error_rate={100*failures/total if total else 0:.2f}%")
    print(f"Results saved to {CSV_FILE}")
