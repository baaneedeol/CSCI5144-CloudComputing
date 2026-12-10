# Assignment 4: Distributed Key-Value Store Leaderboard

This assignment runs the distributed key-value store from Assignment 3 as a
3-node cluster and benchmarks it for the class leaderboard.

## Architecture

```text
                  Benchmark (benchmark.py)
                           |
                           v
                  Coordinator :8080
          (single-key reverse proxy + consistent hashing)
                           |
              +------------+------------+
              |            |            |
              v            v            v
           KV Store 1   KV Store 2   KV Store 3
           kv1:8080     kv2:8080     kv3:8080
         (host 8081)  (host 8082)  (host 8083)
```

- The **coordinator** receives every client request, hashes the key on a
  consistent-hash ring (100 virtual nodes per store, SHA-256), and forwards the
  request to the store that owns the key.
- Each **KV store** holds only its share of the keys and persists them to its
  own Docker volume.
- All three stores are active by default (`KV_NODES` in `docker-compose.yml`).
- By default the **benchmark bypasses the coordinator** (`ROUTING=direct`): it
  hashes each key on the same ring (same node names, 100 virtual nodes) and
  sends the request straight to the owning store on host ports 8081–8083.
  Because the ring is identical, a key lands on the same store whichever path
  is used. `ROUTING=coordinator` sends every request through the coordinator
  instead. The coordinator is still used for membership changes, migration,
  `/admin/status`, and the tests.

## Changes from Assignment 3

| File | Change | Why |
|------|--------|-----|
| `docker-compose.yml` | `KV_NODES` defaults to all three stores; KV health checks gate coordinator startup | Cluster starts with three ready nodes |
| `benchmark.py` | Client-side consistent hashing: each request goes directly to the KV store that owns the key (`ROUTING=direct`, default); `ROUTING=coordinator` keeps the proxy path | Removes the coordinator hop, which limited throughput; about 1.8× throughput and roughly half the latency in our tests |
| `benchmark.py` | Starts timing before releasing workers; includes failed requests in latency/throughput; reports error rate per phase and overall | Prevents timing races and misleadingly low latency |
| `tests/end_to_end_test.py` | Normalizes the cluster to KV1 before testing scale-up | Works with the default three-node deployment |
| `tests/persistence_test.py` | Runs Docker Compose from the project root | Fixes container restart test execution |
| `coordinator.py` | Reuses per-thread HTTP sessions and connection pools | Avoids repeated TCP connection setup |
| `coordinator.py`, `server.py` | Werkzeug per-request access log turned off; app log level set to `WARNING` | Removes two synchronous log writes per request |
| `server.py` | Append-only unbuffered WAL, background snapshots, 256 striped per-key locks, and no bulk data endpoints | Allows unrelated keys to proceed concurrently, reduces Python buffering/flush overhead, and avoids rewriting the full database on every mutation |

The client data API remains strictly one key per request: each PUT writes one key and each GET reads one key. There are no multi-PUT or multi-GET endpoints. During membership changes, the coordinator obtains key names from a key-listing endpoint, then transfers every value with an individual GET from its old owner and an individual PUT to its new owner; old copies are removed with individual DELETE requests. The consistent-hashing algorithm and 100 virtual nodes per store are unchanged. Each SET and DELETE is appended to that store's `data.wal` file before being acknowledged. A 256-stripe lock table serializes concurrent operations only when they target the same key (or collide on a stripe); the WAL itself remains serialized to preserve record integrity. WAL records are JSON-encoded before acquiring the key/WAL locks and written through an unbuffered append handle. A background compactor periodically writes an atomic `data.json` snapshot and truncates the WAL. On startup, the store loads the snapshot and replays the WAL. By default, `FSYNC_WRITES=0` flushes writes to the operating-system page cache without forcing a physical disk flush; set `FSYNC_WRITES=1` for stronger crash durability at a throughput cost. `SNAPSHOT_EVERY` controls the WAL record threshold (default 10000).

## Manifest

```text
assign4-optimized/
├── README.md             # Setup, architecture, benchmark instructions, and metrics
├── MANIFEST.txt          # Explicit submission file manifest
├── Dockerfile            # Shared image for the coordinator and the KV stores
├── .dockerignore
├── requirements.txt      # Flask, requests
├── docker-compose.yml    # Coordinator + 3 KV stores + 3 data volumes
├── server.py             # KV store (single-key GET/PUT/DELETE, persistence, migration endpoints)
├── coordinator.py        # Reverse proxy: consistent-hash routing, membership, migration
├── consistent_hash.py    # Consistent-hash ring
├── benchmark.py          # Modified benchmark (SET + GET, throughput / latency / error rate)
└── tests/
    ├── hash_distribution.py   # Key distribution across 1/2/3 nodes
    ├── end_to_end_test.py     # Data stays accessible when nodes are added
    └── persistence_test.py    # Data survives container restarts
```

## Prerequisites

- Docker Desktop (running) with Docker Compose v2
- Python 3 and pip

```bash
pip3 install -r requirements.txt
```

## Run the cluster

```bash
cd assign4-optimized
docker compose up -d --build
docker compose ps          # kv-coordinator, kv-store-1, kv-store-2, kv-store-3
curl http://localhost:8080/admin/status
```

`/admin/status` should list three stores. If you ran Assignment 3 before and the
coordinator still shows one node, set the membership explicitly:

```bash
curl -X POST http://localhost:8080/admin/nodes \
  -H "Content-Type: application/json" \
  -d '{"nodes":["http://kv1:8080","http://kv2:8080","http://kv3:8080"]}'
```

## Run the benchmark

```bash
python3 benchmark.py            # SET phase, then GET phase (verifies every value)
python3 benchmark.py set        # SET only
python3 benchmark.py get        # GET only
```

Settings are environment variables:

| Variable | Default | Meaning |
|----------|---------|---------|
| `ROUTING` | `direct` | `direct`: send each request to the KV store that owns the key; `coordinator`: send every request through the coordinator |
| `KV1_URL` / `KV2_URL` / `KV3_URL` | `http://127.0.0.1:8081` / `8082` / `8083` | KV store addresses used when `ROUTING=direct` |
| `BASE_URL` | `http://127.0.0.1:8080` | Coordinator address, used when `ROUTING=coordinator` |
| `NUM_THREADS` | `16` | Concurrent client threads |
| `OPS_PER_THREAD` | `500` | Operations per thread per phase |
| `RUN_LABEL` | `manual` | Label written to the CSV |
| `REQUEST_TIMEOUT` | `10` | Per-request timeout in seconds |
| `FSYNC_WRITES` | `0` | Set to `1` to fsync WAL writes; `0` favors benchmark throughput |
| `SNAPSHOT_EVERY` | `10000` | WAL records between background snapshots |

Example:

```bash
NUM_THREADS=8 OPS_PER_THREAD=500 RUN_LABEL=optimized-8t python3 benchmark.py
ROUTING=coordinator NUM_THREADS=8 OPS_PER_THREAD=500 RUN_LABEL=proxy-8t python3 benchmark.py
```

Direct mode assumes the cluster has exactly the three stores kv1–kv3 (the
default). Check with `curl http://localhost:8080/admin/status` before running.

For tuning, compare 8, 16, 32, and 48 threads with the same operation count. Use the highest-throughput configuration that maintains a 0% error rate; avoid comparing runs while another benchmark or test is running.

Each run appends one row per phase to `benchmark_results.csv`.

### Metrics

| Metric | Definition |
|--------|------------|
| Throughput | All completed requests / elapsed seconds (ops/s) |
| Average latency | Mean latency across all completed requests (ms); p50, p95, p99 also reported |
| Error rate | (failed requests + wrong values returned) / all requests × 100 % |

The `OVERALL` block at the end of each run combines both phases; average latency there is weighted by the number of completed requests in each phase.
Failed requests are included in latency and throughput and are separately counted in the error rate. The store appends each single-key mutation to `data.wal`; periodic atomic snapshots are written to `data.json`. `FSYNC_WRITES=1` additionally requests a synchronous disk flush for stronger crash durability. The default `0` setting avoids that expensive flush during leaderboard runs.

## Run the tests

From `assign4-optimized/` with the cluster running. `PYTHONPATH=.` lets the
tests import `consistent_hash.py` from this folder:

```bash
PYTHONPATH=. python3 tests/hash_distribution.py
PYTHONPATH=. python3 tests/end_to_end_test.py
PYTHONPATH=. python3 tests/persistence_test.py
```

## Stop the cluster

```bash
docker compose down        # keeps data volumes
docker compose down -v     # also deletes stored data
``` 