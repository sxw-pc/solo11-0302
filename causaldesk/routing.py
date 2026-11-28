"""Route synthetic billing requests through a client's live configuration."""
import json

from . import catalog, rollout
from .store import encode, integer, keys, one, require, rows, token

NAME = "routing"
SCHEMA = """
CREATE TABLE IF NOT EXISTS endpoints(
    id TEXT PRIMARY KEY, capacity INTEGER NOT NULL, region TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS routing_requests(
    id TEXT PRIMARY KEY, client TEXT NOT NULL REFERENCES clients(id),
    snapshot TEXT NOT NULL REFERENCES snapshots(name), result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS endpoint_samples(
    endpoint TEXT NOT NULL REFERENCES endpoints(id), tick INTEGER NOT NULL,
    ready INTEGER NOT NULL, PRIMARY KEY(endpoint,tick));
"""


def endpoint(db, args):
    keys(args, ("endpoint", "capacity", "region"))
    identity, region = token(args["endpoint"]), token(args["region"])
    capacity = integer(args["capacity"], 1)
    require(not db.execute("SELECT 1 FROM endpoints WHERE id=?", (identity,)).fetchone(), "endpoint exists")
    db.execute("INSERT INTO endpoints VALUES (?,?,?)", (identity, capacity, region))
    return {"endpoint": identity, "capacity": capacity, "region": region}


def status(db, args):
    keys(args, ("endpoint", "tick", "ready"))
    identity, tick = token(args["endpoint"]), integer(args["tick"])
    one(db, "SELECT id FROM endpoints WHERE id=?", (identity,))
    require(type(args["ready"]) is bool, "ready must be boolean")
    require(not db.execute("SELECT 1 FROM endpoint_samples WHERE endpoint=? AND tick=?", (identity,tick)).fetchone(),
            "endpoint sample exists")
    db.execute("INSERT INTO endpoint_samples VALUES (?,?,?)", (identity,tick,args["ready"]))
    return {"endpoint": identity, "tick": tick, "ready": args["ready"]}


def route_options(db, client_id, route_class, at):
    client = rollout.client(db, client_id)
    require(client["live"] is not None, "client has no live snapshot")
    manifest = catalog.snapshot(db, client["live"])
    require(not catalog.invalid_revisions(db, manifest), "live configuration cannot route retired revisions")
    rule = manifest["revisions"].get("routes", {}).get("payload")
    require(isinstance(rule, dict) and isinstance(rule.get(route_class), list), "route class not configured")
    options = []
    for raw in rule[route_class]:
        endpoint_id = token(raw)
        machine = one(db, "SELECT * FROM endpoints WHERE id=?", (endpoint_id,))
        latest = db.execute("SELECT ready FROM endpoint_samples WHERE endpoint=? AND tick<=? ORDER BY tick DESC LIMIT 1",
                            (endpoint_id,at)).fetchone()
        if latest and latest["ready"]:
            options.append(dict(machine))
    return client, manifest, options


def send(db, args):
    keys(args, ("request", "client", "class", "at"))
    identity, client_id, route_class = (token(args[k]) for k in ("request", "client", "class"))
    at = integer(args["at"])
    require(not db.execute("SELECT 1 FROM routing_requests WHERE id=?", (identity,)).fetchone(), "request already routed")
    client, manifest, options = route_options(db, client_id, route_class, at)
    result = {"request": identity, "client": client_id, "generation": client["generation"],
              "snapshot": manifest["name"], "checksum": manifest["checksum"],
              "endpoint": options[0]["id"] if options else None}
    db.execute("INSERT INTO routing_requests VALUES (?,?,?,?)", (identity, client_id, manifest["name"], encode(result)))
    return result


def read_request(db, args):
    keys(args, ("request",))
    stored = one(db, "SELECT result FROM routing_requests WHERE id=?", (token(args["request"]),))
    return json.loads(stored["result"])


def inspect(db):
    return {name: rows(db, f"SELECT * FROM {name} ORDER BY {ordering}") for name, ordering in (
        ("endpoints", "id"), ("routing_requests", "id"), ("endpoint_samples", "endpoint,tick"))}


COMMANDS = {"endpoint": endpoint, "status": status, "send": send, "read": read_request}
