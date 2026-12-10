"""Threaded persistent KV store: striped per-key locks plus an append-only WAL."""
from flask import Flask, request, jsonify
import json
import logging
import os
import threading
import time
from contextlib import contextmanager

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
SNAPSHOT_FILE = os.path.join(DATA_DIR, "data.json")
WAL_FILE = os.path.join(DATA_DIR, "data.wal")
SNAPSHOT_EVERY = max(100, int(os.environ.get("SNAPSHOT_EVERY", "10000")))
FSYNC_WRITES = os.environ.get("FSYNC_WRITES", "0").lower() in ("1", "true", "yes", "on")

os.makedirs(DATA_DIR, exist_ok=True)
logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("kvstore")
logging.getLogger("werkzeug").setLevel(logging.ERROR)


class StripedKeyLocks:
    """Serialize operations on the same key without blocking unrelated keys."""
    def __init__(self, stripes=256):
        # A power-of-two count makes selecting a stripe inexpensive.
        count = 1
        while count < stripes:
            count <<= 1
        self.locks = [threading.RLock() for _ in range(count)]
        self.mask = count - 1

    def _lock_for(self, key):
        return self.locks[hash(key) & self.mask]

    @contextmanager
    def key(self, key):
        lock = self._lock_for(key)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    @contextmanager
    def all(self):
        # Global operations (snapshot and key enumeration) acquire stripes in
        # one stable order, preventing lock-order inversions.
        for lock in self.locks:
            lock.acquire()
        try:
            yield
        finally:
            for lock in reversed(self.locks):
                lock.release()


store = {}
key_locks = StripedKeyLocks()
wal_lock = threading.Lock()
wal_file = None
wal_records = 0
snapshot_requested = threading.Event()
_MISSING = object()


def load_data():
    global store, wal_file, wal_records
    if os.path.exists(SNAPSHOT_FILE):
        with open(SNAPSHOT_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise RuntimeError("Snapshot must contain a JSON object")
        store = loaded

    if os.path.exists(WAL_FILE):
        valid_end = 0
        with open(WAL_FILE, "rb") as f:
            lines = f.readlines()
        for i, raw in enumerate(lines):
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                if i == len(lines) - 1:
                    logger.warning("Discarding incomplete final WAL record")
                    with open(WAL_FILE, "r+b") as repair:
                        repair.truncate(valid_end)
                    break
                raise RuntimeError(f"Corrupt WAL record at line {i + 1}")
            op = rec.get("op")
            if op == "set":
                store[rec["key"]] = rec["value"]
            elif op == "delete":
                store.pop(rec["key"], None)
            else:
                raise RuntimeError(f"Unknown WAL operation at line {i + 1}")
            valid_end += len(raw)
            wal_records += 1
    wal_file = open(WAL_FILE, "ab", buffering=0)
    logger.warning("Loaded %d keys (%d WAL records)", len(store), wal_records)


def encode_record(record):
    """Serialize outside key/WAL critical sections to shorten lock hold time."""
    return (json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def append_record(encoded_record):
    global wal_records
    with wal_lock:
        # Unbuffered append avoids a separate Python-buffer flush per request.
        # Handle short writes explicitly; O_APPEND keeps each write at EOF.
        remaining = memoryview(encoded_record)
        while remaining:
            written = wal_file.write(remaining)
            if written is None or written <= 0:
                raise OSError("WAL append made no progress")
            remaining = remaining[written:]
        if FSYNC_WRITES:
            os.fsync(wal_file.fileno())
        wal_records += 1
        if wal_records >= SNAPSHOT_EVERY:
            snapshot_requested.set()


def compact_snapshot():
    global wal_records
    with key_locks.all():
        temp = SNAPSHOT_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(store, f, separators=(",", ":"), allow_nan=False)
            f.flush()
            if FSYNC_WRITES:
                os.fsync(f.fileno())
        os.replace(temp, SNAPSHOT_FILE)
        with wal_lock:
            wal_file.seek(0)
            wal_file.truncate()
            wal_file.flush()
            if FSYNC_WRITES:
                os.fsync(wal_file.fileno())
            wal_records = 0


def compactor():
    while True:
        snapshot_requested.wait()
        snapshot_requested.clear()
        try:
            compact_snapshot()
        except Exception:
            logger.exception("Background snapshot failed")
            time.sleep(1)
            snapshot_requested.set()


@app.get("/")
def health():
    count = len(store)
    return jsonify(status="running", keys=count)


@app.get("/internal/keys")
def list_keys_for_migration():
    """Return key names only; values are always transferred with individual GETs."""
    with key_locks.all():
        keys = list(store.keys())
    return jsonify(keys=keys), 200


@app.get("/<path:key>")
def get_value(key):
    with key_locks.key(key):
        value = store.get(key, _MISSING)
    if value is _MISSING:
        return jsonify(error="Key not found", key=key), 404
    return jsonify(value=value)


@app.put("/<path:key>")
def put_value(key):
    if not request.is_json:
        return jsonify(error="Request must contain JSON data"), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "value" not in data:
        return jsonify(error="Request must contain a 'value' field"), 400
    value = data["value"]
    try:
        encoded_record = encode_record({"op": "set", "key": key, "value": value})
    except (TypeError, ValueError):
        return jsonify(error="Value must be valid JSON"), 400

    with key_locks.key(key):
        try:
            append_record(encoded_record)
        except OSError:
            logger.exception("WAL append failed for key=%s", key)
            return jsonify(error="Could not persist value"), 500
        store[key] = value
    return jsonify(message="Key stored successfully", key=key, value=value), 200


@app.delete("/<path:key>")
def delete_value(key):
    with key_locks.key(key):
        if key not in store:
            return jsonify(error="Key not found", key=key), 404
        try:
            encoded_record = encode_record({"op": "delete", "key": key})
            append_record(encoded_record)
        except (OSError, TypeError, ValueError):
            logger.exception("WAL delete failed for key=%s", key)
            return jsonify(error="Could not persist deletion"), 500
        value = store.pop(key)
    return jsonify(message="Key deleted successfully", key=key, value=value), 200


# Gunicorn imports this module, so initialize state at import time.
load_data()
threading.Thread(target=compactor, daemon=True, name="snapshot-compactor").start()

if __name__ == "__main__":
    app.run(host=HOST, port=PORT, threaded=True)
