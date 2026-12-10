
from flask import Flask, request, jsonify, Response
import requests
from requests.adapters import HTTPAdapter
import logging
import os
import threading
from contextlib import contextmanager
from urllib.parse import quote

from consistent_hash import ConsistentHash

app = Flask(__name__)

# Silence Werkzeug's per-request access log.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

# CLUSTER CONFIGURATION
nodes = [
    node.strip().rstrip("/")
    for node in os.environ.get(
        "KV_NODES",
        "http://kv1:8080,http://kv2:8080,http://kv3:8080"
    ).split(",")
    if node.strip()
]

REPLICAS = 100
TIMEOUT = 5

hash_ring = ConsistentHash(nodes, replicas=REPLICAS)

# Reuse TCP connections to the KV stores: one requests.Session per thread
# (a Session is not safe to share across threads).
_local = threading.local()


def http():
    if not hasattr(_local, "session"):
        session = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=max(3, len(nodes)),
            pool_maxsize=4,
            max_retries=0
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.trust_env = False
        _local.session = session
    return _local.session


# READ-WRITE LOCK
class ReadWriteLock:
    """
    Multiple normal requests can read the hash ring
    simultaneously.

    Membership updates require exclusive access.

    Waiting writers receive priority so that membership
    updates cannot be postponed indefinitely.
    """

    def __init__(self):
        self.condition = threading.Condition()

        self.active_readers = 0
        self.active_writer = False
        self.waiting_writers = 0

    @contextmanager
    def read_lock(self):

        with self.condition:
            while (
                self.active_writer
                or self.waiting_writers > 0
            ):
                self.condition.wait()

            self.active_readers += 1

        try:
            yield

        finally:
            with self.condition:
                self.active_readers -= 1

                if self.active_readers == 0:
                    self.condition.notify_all()

    @contextmanager
    def write_lock(self):

        with self.condition:
            self.waiting_writers += 1

            try:
                while (
                    self.active_writer
                    or self.active_readers > 0
                ):
                    self.condition.wait()

                self.active_writer = True

            finally:
                self.waiting_writers -= 1

        try:
            yield

        finally:
            with self.condition:
                self.active_writer = False
                self.condition.notify_all()


membership_lock = ReadWriteLock()


# MIGRATION HELPERS
def migration_session():
    """A pooled session dedicated to sequential migration requests."""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=max(3, len(nodes)), pool_maxsize=8, max_retries=0)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.trust_env = False
    return session


def node_keys(session, node):
    response = session.get(f"{node}/internal/keys", timeout=TIMEOUT)
    response.raise_for_status()
    keys = response.json().get("keys")
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        raise RuntimeError(f"Invalid key listing from {node}")
    return keys


def get_node_value(session, node, key):
    response = session.get(f"{node}/{quote(key, safe='')}", timeout=TIMEOUT)
    response.raise_for_status()
    body = response.json()
    if "value" not in body:
        raise RuntimeError(f"Invalid GET response for {key} from {node}")
    return body["value"]


def put_node_value(session, node, key, value):
    response = session.put(
        f"{node}/{quote(key, safe='')}", json={"value": value}, timeout=TIMEOUT
    )
    response.raise_for_status()


def delete_node_key(session, node, key):
    response = session.delete(f"{node}/{quote(key, safe='')}", timeout=TIMEOUT)
    if response.status_code not in (200, 404):
        response.raise_for_status()


def migrate_data(old_nodes, new_ring):
    """Move keys using one GET, one PUT, and one DELETE per key as needed."""
    session = migration_session()
    original = {}
    moves = []
    try:
        # Enumerate key names only. Every value is read using an individual GET.
        for old_node in old_nodes:
            for key in node_keys(session, old_node):
                value = get_node_value(session, old_node, key)
                original[(old_node, key)] = value
                new_owner = new_ring.get_node(key)
                if new_owner is None:
                    raise RuntimeError(f"No destination for key {key}")
                if new_owner != old_node:
                    moves.append((old_node, new_owner, key, value))

        # Copy first. Source copies remain available until all destination PUTs work.
        copied = []
        for old_node, new_owner, key, value in moves:
            put_node_value(session, new_owner, key, value)
            copied.append((old_node, new_owner, key, value))

        # Then remove old copies with individual DELETE requests.
        deleted = []
        try:
            for old_node, new_owner, key, value in copied:
                delete_node_key(session, old_node, key)
                deleted.append((old_node, new_owner, key, value))
        except Exception:
            # Restore source copies first, then best-effort remove destination copies.
            for old_node, _new_owner, key, value in deleted:
                put_node_value(session, old_node, key, value)
            for old_node, new_owner, key, _value in copied:
                if old_node != new_owner:
                    try:
                        delete_node_key(session, new_owner, key)
                    except Exception:
                        app.logger.exception("Could not clean up staged key %s on %s", key, new_owner)
            raise

        total_keys = len(original)
        return {
            "total_keys": total_keys,
            "moved_keys": len(moves),
            "retained_keys": total_keys - len(moves)
        }
    finally:
        session.close()


# HEALTH CHECK
@app.route("/", methods=["GET"])
def health_check():

    with membership_lock.read_lock():

        return jsonify({
            "status": "running",
            "number_of_nodes": len(nodes),
            "active_nodes": list(nodes)
        }), 200


# MEMBERSHIP MANAGEMENT
@app.route("/admin/nodes", methods=["POST"])
def update_membership():
    """
    Update active KV stores and migrate existing data.

    Example request:
    {
        "nodes": [
            "http://kv1:8080",
            "http://kv2:8080"
        ]
    }
    """

    global nodes, hash_ring

    if not request.is_json:
        return jsonify({
            "error": "JSON required"
        }), 400

    data = request.get_json(silent=True)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("nodes"), list)
    ):
        return jsonify({
            "error": "Expected a nodes list"
        }), 400

    new_nodes = [
        node.strip().rstrip("/")
        for node in data["nodes"]
        if isinstance(node, str) and node.strip()
    ]

    if len(new_nodes) != len(data["nodes"]):
        return jsonify({
            "error": "Invalid node URL"
        }), 400

    if (
        not new_nodes
        or len(set(new_nodes)) != len(new_nodes)
    ):
        return jsonify({
            "error": "Nodes must be nonempty and unique"
        }), 400

    # Exclusive lock: normal requests wait until migration finishes.
    with membership_lock.write_lock():

        if set(new_nodes) == set(nodes):

            return jsonify({
                "message": "Membership unchanged",
                "active_nodes": list(nodes)
            }), 200

        new_ring = ConsistentHash(
            new_nodes,
            replicas=REPLICAS
        )

        try:

            migration = migrate_data(
                nodes,
                new_ring
            )

        except Exception as error:

            app.logger.exception(
                "Membership migration failed"
            )

            return jsonify({
                "error": "Membership update failed",
                "details": str(error),
                "active_nodes": list(nodes)
            }), 500

        # Activate the new membership only after migration succeeds.
        nodes = new_nodes
        hash_ring = new_ring

        return jsonify({
            "message": "Membership updated successfully",
            "active_nodes": list(nodes),
            "migration": migration
        }), 200


# PHYSICAL CLUSTER STATUS
@app.route("/admin/status", methods=["GET"])
def cluster_status():
    """
    Report actual physical key counts on each active KV store.
    """

    with membership_lock.read_lock():

        results = []

        for node in nodes:

            try:

                response = requests.get(
                    node + "/",
                    timeout=TIMEOUT
                )

                response.raise_for_status()

                health = response.json()

                results.append({
                    "node": node,
                    "status": health.get("status"),
                    "keys": health.get("keys")
                })

            except requests.RequestException:

                results.append({
                    "node": node,
                    "status": "unavailable",
                    "keys": None
                })

        return jsonify({
            "number_of_nodes": len(nodes),
            "stores": results
        }), 200


# NORMAL KV REQUEST ROUTING
@app.route(
    "/<path:key>",
    methods=["GET", "PUT", "DELETE"]
)
def route_request(key):

    # Shared lock: multiple client requests can execute concurrently.
    with membership_lock.read_lock():

        node = hash_ring.get_node(key)

        if node is None:

            return jsonify({
                "error": "No KV stores available"
            }), 503

        encoded_key = quote(key, safe="")

        target_url = f"{node}/{encoded_key}"

        try:

            response = http().request(
                method=request.method,
                url=target_url,
                data=request.get_data(),
                params=request.args,
                headers={
                    "Content-Type": request.content_type
                } if request.content_type else {},
                timeout=TIMEOUT
            )

            return Response(
                response.content,
                status=response.status_code,
                content_type=response.headers.get(
                    "Content-Type",
                    "application/json"
                )
            )

        except requests.RequestException as error:

            app.logger.error(
                "Error contacting %s: %s",
                node,
                error
            )

            return jsonify({
                "error": "KV store unavailable",
                "node": node
            }), 503

if __name__ == "__main__":

    print("Starting KV coordinator...")
    print("Active nodes:", nodes)

    app.run(
        host="0.0.0.0",
        port=8080,
        threaded=True
    )
