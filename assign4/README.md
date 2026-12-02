# Assignment 4: Distributed Key-Value Store Leaderboard

This assignment runs the distributed key-value store from Assignment 3 as a
3-node cluster and benchmarks it for the class leaderboard.

## Architecture

```text
                  Benchmark (benchmark.py)
                           |
                           v
                  Coordinator :8080
          (reverse proxy + consistent hashing)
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

## Changes from Assignment 3

| File | Change | Why |
|------|--------|-----|
| `docker-compose.yml` | `KV_NODES` now defaults to all three stores (was `kv1` only) | Cluster runs as 3 nodes without a manual `/admin/nodes` call |
| `benchmark.py` | Reports **error rate** per phase and an **overall** summary (throughput, average latency, error rate); adds `error_rate_pct` to the CSV | Required metrics for this assignment |
| `coordinator.py` | Reuses one `requests.Session` per thread when forwarding | Avoids a new TCP connection on every forwarded request |
| `coordinator.py`, `server.py` | Werkzeug per-request access log turned off; app log level set to `WARNING` | Removes two synchronous log writes per request |
| `server.py` | Data file written as compact JSON (no `indent=4`) | Smaller file, faster write on every `SET` |

Behaviour is unchanged: the same API, the same consistent hashing, data still
persisted to disk on every write, and membership changes still migrate keys.

## Manifest

```text
assign4/
├── README.md             # This file
├── Dockerfile            # Shared image for the coordinator and the KV stores
├── .dockerignore
├── requirements.txt      # Flask, requests
├── docker-compose.yml    # Coordinator + 3 KV stores + 3 data volumes
├── server.py             # KV store (GET/PUT/POST/DELETE, persistence, migration endpoints)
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
cd assign4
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
| `BASE_URL` | `http://127.0.0.1:8080` | Coordinator address |
| `NUM_THREADS` | `3` | Concurrent client threads |
| `OPS_PER_THREAD` | `100` | Operations per thread per phase |
| `RUN_LABEL` | `manual` | Label written to the CSV |

Example:

```bash
NUM_THREADS=20 OPS_PER_THREAD=100 RUN_LABEL=3_stores_20t python3 benchmark.py
```

Each run appends one row per phase to `benchmark_results.csv`.

### Metrics

| Metric | Definition |
|--------|------------|
| Throughput | Successful requests / elapsed seconds (ops/s) |
| Average latency | Mean time of a successful request (ms); p50, p95, p99 also reported |
| Error rate | (failed requests + wrong values returned) / all requests × 100 % |

The `OVERALL` block at the end of each run combines both phases; average
latency there is weighted by the number of requests in each phase.

## Run the tests

From `assign4/` with the cluster running:

```bash
python3 tests/hash_distribution.py
python3 tests/end_to_end_test.py
python3 tests/persistence_test.py
```

## Stop the cluster

```bash
docker compose down        # keeps data volumes
docker compose down -v     # also deletes stored data
```
