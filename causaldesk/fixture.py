"""Synthetic example of a configuration-driven specimen reading head."""
from . import catalog, rollout
from .store import integer, keys, one, require, rows, token

NAME = "fixture"
SCHEMA = """
CREATE TABLE IF NOT EXISTS specimens(id TEXT PRIMARY KEY, slot INTEGER UNIQUE NOT NULL, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS head_reads(id TEXT PRIMARY KEY,
    client TEXT NOT NULL REFERENCES clients(id), snapshot TEXT NOT NULL REFERENCES snapshots(name),
    address INTEGER NOT NULL, slot INTEGER NOT NULL, specimen TEXT NOT NULL REFERENCES specimens(id), value INTEGER NOT NULL);
"""


def load(db, args):
    keys(args, ("specimen", "slot", "value"))
    specimen, slot, value = token(args["specimen"]), integer(args["slot"]), integer(args["value"])
    require(not db.execute("SELECT 1 FROM specimens WHERE id=? OR slot=?", (specimen, slot)).fetchone(),
            "specimen or slot already loaded")
    db.execute("INSERT INTO specimens VALUES (?,?,?)", (specimen, slot, value))
    return {"specimen": specimen, "slot": slot}


def move(db, args):
    keys(args, ("specimen", "source", "destination"))
    specimen = token(args["specimen"])
    source, destination = integer(args["source"]), integer(args["destination"])
    row = one(db, "SELECT slot FROM specimens WHERE id=?", (specimen,))
    require(row["slot"] == source, "specimen not at expected source")
    require(not db.execute("SELECT 1 FROM specimens WHERE slot=?", (destination,)).fetchone(), "slot occupied")
    db.execute("UPDATE specimens SET slot=? WHERE id=?", (destination, specimen))
    return {"specimen": specimen, "source": source, "destination": destination}


def sample(db, args):
    keys(args, ("read", "client", "address"))
    identity, client = token(args["read"]), token(args["client"])
    address = integer(args["address"])
    current = rollout.client(db, client)
    snap = catalog.snapshot(db, current["live"])
    payload = snap["revisions"].get("head", {}).get("payload")
    keys(payload, ("direction", "origin"))
    direction = payload["direction"]
    require(type(direction) is int and direction in (-1, 1), "invalid head direction")
    slot = integer(integer(payload["origin"]) + direction * address)
    require(not db.execute("SELECT 1 FROM head_reads WHERE id=?", (identity,)).fetchone(), "read already acquired")
    material = one(db, "SELECT * FROM specimens WHERE slot=?", (slot,))
    db.execute("INSERT INTO head_reads VALUES (?,?,?,?,?,?,?)",
               (identity, client, snap["name"], address, slot, material["id"], material["value"]))
    return read(db, {"read": identity})


def read(db, args):
    keys(args, ("read",))
    return dict(one(db, "SELECT * FROM head_reads WHERE id=?", (token(args["read"]),)))


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY id") for table in ("specimens", "head_reads")}


COMMANDS = {"load": load, "move": move, "sample": sample, "read": read}
