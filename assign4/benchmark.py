
"""
Distributed KV-store benchmark.

Usage:
    python benchmark.py
    python benchmark.py set
    python benchmark.py get

Configuration:
    BASE_URL=http://127.0.0.1:8080
    NUM_THREADS=3
    OPS_PER_THREAD=100
    RUN_LABEL=1_store

The benchmark sends all requests through the coordinator, which routes
each key to one of the three KV stores with consistent hashing.

Reported metrics: throughput (ops/s), average latency (ms), error rate (%),
plus p50/p95/p99 latency.
"""

import csv
import os
import queue
import sys
import threading
import time

import requests

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
NUM_THREADS = int(os.getenv("NUM_THREADS", "3"))
OPS_PER_THREAD = int(os.getenv("OPS_PER_THREAD", "100"))
NUM_KEYS = NUM_THREADS * OPS_PER_THREAD
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "10"))

if NUM_THREADS < 1 or OPS_PER_THREAD < 1:
    raise SystemExit("NUM_THREADS and OPS_PER_THREAD must both be positive.")

PRINT_INTERVAL = 3
MAX_LOGGED_PROBLEMS = 5
RUN_LABEL = os.getenv("RUN_LABEL", "manual")

CSV_FILE = "benchmark_results.csv"

_local = threading.local()
_log_lock = threading.Lock()
_logged = 0


def log_problem(msg):
    global _logged

    with _log_lock:
        _logged += 1

        if _logged <= MAX_LOGGED_PROBLEMS:
            print(msg)
        elif _logged == MAX_LOGGED_PROBLEMS + 1:
            print("  (Further errors suppressed.)")


def session():
    if not hasattr(_local, "session"):
        _local.session = requests.Session()

    return _local.session


def kv_store_operation(op_type, key, value):
    """Returns 'ok', 'mismatch', or 'error'."""

    try:
        if op_type == "set":
            response = session().post(
                f"{BASE_URL}/{key}",
                json={"value": value},
                timeout=REQUEST_TIMEOUT
            )

            response.raise_for_status()
            return "ok"

        elif op_type == "get":
            response = session().get(
                f"{BASE_URL}/{key}",
                timeout=REQUEST_TIMEOUT
            )

            response.raise_for_status()

            got = response.json().get("value")

            if got == value:
                return "ok"

            log_problem(
                f"Mismatch on get '{key}': "
                f"expected {value!r}, got {got!r}"
            )

            return "mismatch"

        else:
            raise ValueError(f"Invalid operation: {op_type}")

    except Exception as error:
        log_problem(
            f"Error during {op_type} for '{key}': {error}"
        )

        return "error"


class PhaseStats:

    def __init__(self):
        self.lock = threading.Lock()
        # Include every completed request, not only successful requests.
        # Otherwise slow failures disappear from the latency metrics.
        self.latencies = []
        self.successful = 0
        self.mismatch = 0
        self.error = 0


def worker(q, stats, barrier):

    barrier.wait()

    while True:
        try:
            op, key, value = q.get_nowait()
        except queue.Empty:
            return

        start = time.perf_counter()

        status = kv_store_operation(op, key, value)

        latency = time.perf_counter() - start

        with stats.lock:
            stats.latencies.append(latency)

            if status == "ok":
                stats.successful += 1
            elif status == "mismatch":
                stats.mismatch += 1
            else:
                stats.error += 1


def monitor(stats, stop):

    seen = 0
    last = time.perf_counter()

    while not stop.wait(PRINT_INTERVAL):

        with stats.lock:
            window = stats.latencies[seen:]

        now = time.perf_counter()

        if window:
            throughput = len(window) / (now - last)

            avg_latency = (
                1000 * sum(window) / len(window)
            )

            print(
                f"  [last {now - last:.1f}s] "
                f"{throughput:.1f} ops/s, "
                f"avg latency {avg_latency:.2f} ms"
            )

        seen += len(window)
        last = now


def run_phase(op_type):

    q = queue.Queue()

    for i in range(NUM_KEYS):
        q.put((
            op_type,
            f"key_{i}",
            f"value_{i}"
        ))

    stats = PhaseStats()

    barrier = threading.Barrier(NUM_THREADS + 1)
    stop = threading.Event()

    workers = [
        threading.Thread(
            target=worker,
            args=(q, stats, barrier)
        )
        for _ in range(NUM_THREADS)
    ]

    monitor_thread = threading.Thread(
        target=monitor,
        args=(stats, stop),
        daemon=True
    )

    for thread in workers:
        thread.start()

    monitor_thread.start()

    # Start timing before releasing workers so no request can escape
    # the measured interval.
    start = time.perf_counter()
    barrier.wait()

    for thread in workers:
        thread.join()

    elapsed = time.perf_counter() - start

    stop.set()
    monitor_thread.join()

    return stats, elapsed


def percentile(values, percent):

    if not values:
        return float("nan")

    index = int((percent / 100) * (len(values) - 1))

    return values[index] * 1000


def report(name, stats, elapsed):

    latencies = sorted(stats.latencies)

    successful = stats.successful
    completed = len(latencies)

    average = (
        1000 * sum(latencies) / completed
        if completed else float("nan")
    )

    p50 = percentile(latencies, 50)
    p95 = percentile(latencies, 95)
    p99 = percentile(latencies, 99)

    # Throughput counts all completed requests; errors are reported separately.
    throughput = (
        completed / elapsed
        if elapsed > 0 else 0
    )

    # Error rate: share of requests that failed or returned wrong data.
    total = successful + stats.mismatch + stats.error
    error_rate = (
        100 * (stats.mismatch + stats.error) / total
        if total else 0.0
    )

    print(
        f"{name}: "
        f"completed={completed} "
        f"ok={successful} "
        f"mismatch={stats.mismatch} "
        f"error={stats.error} "
        f"error_rate={error_rate:.2f}% "
        f"time={elapsed:.2f}s "
        f"throughput={throughput:.1f} ops/s "
        f"avg={average:.2f} ms "
        f"p50={p50:.2f} ms "
        f"p95={p95:.2f} ms "
        f"p99={p99:.2f} ms"
    )

    return {
        "phase": name,
        "completed": completed,
        "successful": successful,
        "mismatches": stats.mismatch,
        "errors": stats.error,
        "error_rate_pct": error_rate,
        "elapsed_seconds": elapsed,
        "throughput_ops_sec": throughput,
        "avg_latency_ms": average,
        "p50_latency_ms": p50,
        "p95_latency_ms": p95,
        "p99_latency_ms": p99
    }


def save_results(rows):

    file_exists = os.path.exists(CSV_FILE)

    fieldnames = [
        "run_label",
        "threads",
        "operations_per_thread",
        "phase",
        "completed",
        "successful",
        "mismatches",
        "errors",
        "error_rate_pct",
        "elapsed_seconds",
        "throughput_ops_sec",
        "avg_latency_ms",
        "p50_latency_ms",
        "p95_latency_ms",
        "p99_latency_ms"
    ]

    with open(CSV_FILE, "a", newline="") as file:

        writer = csv.DictWriter(
            file,
            fieldnames=fieldnames
        )

        if not file_exists:
            writer.writeheader()

        for row in rows:
            writer.writerow({
                "run_label": RUN_LABEL,
                "threads": NUM_THREADS,
                "operations_per_thread": OPS_PER_THREAD,
                **row
            })

    print(f"\nResults saved to {CSV_FILE}")


if __name__ == "__main__":

    phases = sys.argv[1:] or ["set", "get"]

    if any(phase not in ("set", "get") for phase in phases):
        sys.exit("Usage: python benchmark.py [set] [get]")

    results = []

    print("\nDistributed KV-Store Benchmark")
    print(f"Coordinator: {BASE_URL}")
    print(f"Configuration: {RUN_LABEL}")
    print(f"Threads: {NUM_THREADS}")
    print(f"Operations per thread: {OPS_PER_THREAD}")
    print(f"Total keys: {NUM_KEYS}")

    for phase in phases:

        print(f"\nRunning {phase.upper()} phase...")

        stats, elapsed = run_phase(phase)

        results.append(report(
            phase.upper(),
            stats,
            elapsed
        ))

    print("\nFinal Results")

    total_ok = sum(row["successful"] for row in results)
    total_completed = sum(row["completed"] for row in results)
    total_failed = sum(
        row["errors"] + row["mismatches"] for row in results
    )
    total_time = sum(row["elapsed_seconds"] for row in results)

    for row in results:
        print(
            f"{row['phase']}: "
            f"{row['throughput_ops_sec']:.1f} ops/s, "
            f"avg latency {row['avg_latency_ms']:.2f} ms, "
            f"error rate {row['error_rate_pct']:.2f}%"
        )

    # Overall metrics across all phases (latency weighted by request count).
    overall_throughput = total_completed / total_time if total_time > 0 else 0
    overall_latency = (
        sum(r["avg_latency_ms"] * r["completed"] for r in results) / total_completed
        if total_completed else float("nan")
    )
    overall_error_rate = (
        100 * total_failed / (total_ok + total_failed)
        if (total_ok + total_failed) else 0.0
    )

    print(
        f"\nOVERALL: {total_completed} completed operations "
        f"({total_ok} successful) in {total_time:.2f}s"
    )
    print(f"  Throughput:      {overall_throughput:.1f} ops/s")
    print(f"  Average latency: {overall_latency:.2f} ms")
    print(f"  Error rate:      {overall_error_rate:.2f}%")

    save_results(results)
