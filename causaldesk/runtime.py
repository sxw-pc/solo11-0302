"""Local runtime checks and advance release calendar for frozen configurations."""
import json

from . import catalog, rollout
from .store import encode, integer, keys, one, require, rows, token

NAME = "runtime"
SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts(
    id TEXT PRIMARY KEY, slots INTEGER NOT NULL, memory INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS host_clients(
    client TEXT PRIMARY KEY REFERENCES clients(id), host TEXT NOT NULL REFERENCES hosts(id));
CREATE TABLE IF NOT EXISTS probes(
    id TEXT PRIMARY KEY, host TEXT NOT NULL REFERENCES hosts(id), evidence TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS windows(
    id TEXT PRIMARY KEY, cohort TEXT NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL, quota INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS window_bookings(
    id TEXT PRIMARY KEY, window TEXT NOT NULL REFERENCES windows(id),
    client TEXT NOT NULL REFERENCES clients(id), target TEXT NOT NULL REFERENCES snapshots(name),
    start INTEGER NOT NULL, stop INTEGER NOT NULL);
"""


def host(db, args):
    keys(args, ("host", "slots", "memory"))
    identity, slots, memory = token(args["host"]), integer(args["slots"], 1), integer(args["memory"], 1)
    require(not db.execute("SELECT 1 FROM hosts WHERE id=?", (identity,)).fetchone(), "host already registered")
    db.execute("INSERT INTO hosts VALUES (?,?,?)", (identity, slots, memory))
    return {"host": identity, "slots": slots, "memory": memory}


def attach(db, args):
    keys(args, ("client", "host"))
    client = rollout.client(db, token(args["client"]))["id"]
    host_id = one(db, "SELECT id FROM hosts WHERE id=?", (token(args["host"]),))["id"]
    db.execute("INSERT INTO host_clients VALUES (?,?) ON CONFLICT(client) DO UPDATE SET host=excluded.host",
               (client, host_id))
    return {"client": client, "host": host_id}


def workload(manifest):
    total = 0
    for revision in manifest["revisions"].values():
        payload = revision["payload"]
        if isinstance(payload, dict) and "runtime_memory" in payload:
            total += integer(payload["runtime_memory"], 1)
    return total


def evaluate_load(db, host_id, overrides=None):
    overrides = overrides or {}
    machine = one(db, "SELECT * FROM hosts WHERE id=?", (host_id,))
    active = []
    for row in rows(db, "SELECT c.* FROM clients c JOIN host_clients h ON c.id=h.client WHERE h.host=? ORDER BY c.id",
                    (host_id,)):
        target = overrides.get(row["id"], row["live"])
        if target:
            manifest = catalog.snapshot(db, target)
            active.append({"client": row["id"], "generation": row["generation"], "snapshot": target,
                           "checksum": manifest["checksum"], "memory": workload(manifest)})
    memory = sum(item["memory"] for item in active)
    return {"host": host_id, "clients": active, "memory": memory,
            "fits": len(active) <= machine["slots"] and memory <= machine["memory"]}


def probe(db, args):
    keys(args, ("probe", "host", "targets"))
    identity, host_id = token(args["probe"]), token(args["host"])
    require(isinstance(args["targets"], dict), "expected client target map")
    require(not db.execute("SELECT 1 FROM probes WHERE id=?", (identity,)).fetchone(), "probe already recorded")
    targets = {token(client): token(target) for client, target in args["targets"].items()}
    assigned = {row["client"] for row in rows(db, "SELECT client FROM host_clients WHERE host=?", (host_id,))}
    require(set(targets) <= assigned, "target client is not assigned to host")
    result = {"probe": identity, **evaluate_load(db, host_id, targets)}
    db.execute("INSERT INTO probes VALUES (?,?,?)", (identity, host_id, encode(result)))
    return result


def read_probe(db, args):
    keys(args, ("probe",))
    row = one(db, "SELECT evidence FROM probes WHERE id=?", (token(args["probe"]),))
    return json.loads(row["evidence"])


def window(db, args):
    keys(args, ("window", "cohort", "start", "stop", "quota"))
    identity, cohort = token(args["window"]), token(args["cohort"])
    start, stop, quota = integer(args["start"]), integer(args["stop"], 1), integer(args["quota"], 1)
    require(start < stop, "empty window")
    require(not db.execute("SELECT 1 FROM windows WHERE id=?", (identity,)).fetchone(), "window already registered")
    db.execute("INSERT INTO windows VALUES (?,?,?,?,?)", (identity, cohort, start, stop, quota))
    return {"window": identity, "start": start, "stop": stop, "quota": quota}


def book(db, args):
    keys(args, ("booking", "window", "client", "target", "start", "stop"))
    identity, window_id = token(args["booking"]), token(args["window"])
    chosen = one(db, "SELECT * FROM windows WHERE id=?", (window_id,))
    client = rollout.client(db, token(args["client"]))
    target = catalog.snapshot(db, token(args["target"]))
    start, stop = integer(args["start"]), integer(args["stop"], 1)
    require(chosen["start"] <= start < stop <= chosen["stop"], "booking not contained in window")
    require(client["cohort"] == chosen["cohort"], "wrong client cohort")
    issue = rollout.conflict(db, client, target)
    require(issue is None, issue)
    require(not db.execute("SELECT 1 FROM window_bookings WHERE id=?", (identity,)).fetchone(),
            "booking already registered")
    used = db.execute("SELECT count(*) FROM window_bookings WHERE window=?", (window_id,)).fetchone()[0]
    require(used < chosen["quota"], "window quota exhausted")
    db.execute("INSERT INTO window_bookings VALUES (?,?,?,?,?,?)",
               (identity, window_id, client["id"], target["name"], start, stop))
    return {"booking": identity, "window": window_id, "client": client["id"], "checksum": target["checksum"],
            "start": start, "stop": stop}


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY {sort}")
            for table, sort in (("hosts", "id"), ("host_clients", "client"), ("probes", "id"),
                                ("windows", "id"), ("window_bookings", "id"))}


COMMANDS = {"host": host, "attach": attach, "probe": probe, "read-probe": read_probe,
            "window": window, "book": book}
