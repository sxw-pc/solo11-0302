"""Local runtime checks and advance release calendar for frozen configurations.

Host capacity is charged per resident revision object, never per client.
Two clients co-located on a host share one in-memory object whenever their
snapshots resolve to the same revision identity (``key@rev``): the catalog's
dependency closure decides that identity, so a codec revision common to both
manifests is loaded once. An object whose residency has a gap must be reloaded
after the gap, and every tick of a hot cutover therefore keeps the union of
every object still held by an unswitched client and every object already held
by a switched client. Both endpoints fitting never proves the intermediate
double-residency ticks fit; the visible peak is what must fit.

A signed probe freezes the client generation, residency basis and memory
conclusion captured at its tick. Later registration of another configuration
and a second probe never rewrites the first evidence.
"""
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


def object_identity(key, rev):
    return f"{key}@{rev}"


def resident_objects(manifest):
    """Revision objects a process must keep loaded for this snapshot.

    Memory belongs to the object carrying ``runtime_memory``. Identical
    identities are the shareable codec objects; distinct roots that pull the
    same dependency revision collide on the same loaded object.
    """
    objects = {}
    for key, rev in manifest["versions"].items():
        payload = manifest["revisions"][key]["payload"]
        if isinstance(payload, dict) and "runtime_memory" in payload:
            objects[object_identity(key, rev)] = integer(payload["runtime_memory"], 1)
    return objects


def charge(objects):
    return sum(objects.values())


def load_choice(db, member, target):
    name = target if target is not None else member["live"]
    if not name:
        return None
    manifest = catalog.snapshot(db, name)
    return {"snapshot": name, "checksum": manifest["checksum"], "objects": resident_objects(manifest)}


def make_tick(index, phase, objects, machine):
    memory = charge(objects)
    tick = {"tick": index, "phase": phase, "memory": memory,
            "objects": sorted(objects), "slots_used": None}
    over = memory > machine["memory"]
    return tick, over


def hot_timeline(entries, moving_index, machine):
    """One tick per cutover step; old and new objects co-reside until release."""
    ticks, blocked = [], None
    total = len(moving_index)
    for index in range(total + 1):
        objects = {}
        slots_used = 0
        for entry in entries:
            choice = entry["new"] if entry["moving"] and moving_index[entry["client"]] < index else entry["old"]
            if choice is None:
                continue
            slots_used += 1
            objects.update(choice["objects"])
        tick, over = make_tick(index, "start" if index == 0 else
                               ("complete" if index == total else f"switch-{index}"), objects, machine)
        tick["slots_used"] = slots_used
        if slots_used > machine["slots"]:
            over = True
        ticks.append(tick)
        if blocked is None and over:
            blocked = {"tick": index, "phase": tick["phase"], "memory": limit_excuse(machine, tick)}
    return ticks, blocked


def maintenance_timeline(entries, machine):
    """Downtime path: every old reference is released before any new load."""
    old_objects, new_objects = {}, {}
    for entry in entries:
        if entry["old"] is not None:
            old_objects.update(entry["old"]["objects"])
        if entry["new"] is not None:
            new_objects.update(entry["new"]["objects"])
    plan = [(0, "start", old_objects, sum(1 for e in entries if e["old"] is not None)),
            (1, "drain", {}, 0),
            (2, "load", new_objects, sum(1 for e in entries if e["new"] is not None))]
    ticks, blocked = [], None
    for index, phase, objects, slots_used in plan:
        tick, over = make_tick(index, phase, objects, machine)
        tick["slots_used"] = slots_used
        if slots_used > machine["slots"]:
            over = True
        ticks.append(tick)
        if blocked is None and over:
            blocked = {"tick": index, "phase": phase, "memory": limit_excuse(machine, tick)}
    return ticks, blocked


def limit_excuse(machine, tick):
    if tick["memory"] > machine["memory"]:
        return (f"tick {tick['tick']} ({tick['phase']}) needs {tick['memory']} memory, "
                f"host limit is {machine['memory']}")
    return (f"tick {tick['tick']} ({tick['phase']}) needs {tick['slots_used']} slots, "
            f"host limit is {machine['slots']}")


def evaluate_load(db, host_id, overrides=None, window_id=None):
    overrides = overrides or {}
    machine = one(db, "SELECT * FROM hosts WHERE id=?", (host_id,))
    window_row = None
    if window_id is not None:
        window_row = one(db, "SELECT * FROM windows WHERE id=?", (window_id,))
    entries, active = [], []
    for row in rows(db, "SELECT c.* FROM clients c JOIN host_clients h ON c.id=h.client WHERE h.host=? ORDER BY c.id",
                    (host_id,)):
        target = overrides.get(row["id"], row["live"])
        old_choice = load_choice(db, row, row["live"])
        new_choice = load_choice(db, row, target)
        if new_choice is not None:
            active.append({"client": row["id"], "generation": row["generation"],
                           "snapshot": new_choice["snapshot"], "checksum": new_choice["checksum"],
                           "memory": charge(new_choice["objects"])})
        moving = bool(new_choice is not None and (old_choice is None or
                                                  old_choice["snapshot"] != new_choice["snapshot"]))
        entries.append({"client": row["id"], "generation": row["generation"], "moving": moving,
                        "old": old_choice, "new": new_choice})

    mode = "maintenance" if window_row is not None else "hot"
    if window_row is not None:
        # A stop window may unload first, but only clients inside the window's
        # cohort can be drained; an active client outside it pins old objects,
        # and an attached client absent from the target list keeps its ref.
        for entry in entries:
            member = rollout.client(db, entry["client"])
            require(member["cohort"] == window_row["cohort"],
                    f"client {entry['client']} is outside window cohort {window_row['cohort']}")
        pinned = [entry["client"] for entry in entries
                  if entry["old"] is not None and not entry["moving"]]
        require(not pinned, "maintenance window cannot release live references held by: " + ",".join(pinned))
        ticks, blocked = maintenance_timeline(entries, machine)
    else:
        moving = [entry["client"] for entry in entries if entry["moving"]]
        moving_index = {client: index for index, client in enumerate(moving)}
        ticks, blocked = hot_timeline(entries, moving_index, machine)

    peak = max(ticks, key=lambda tick: tick["memory"])
    result = {"host": host_id, "mode": mode, "clients": active,
              "memory": peak["memory"], "peak_tick": peak["tick"], "timeline": ticks,
              "fits": blocked is None}
    if blocked is not None:
        result["blocked_tick"] = blocked["tick"]
        result["reason"] = blocked["memory"]
    if window_row is not None:
        result["window"] = window_row["id"]
    return result


def probe(db, args):
    keys(args, ("probe", "host", "targets"), optional=("window",))
    identity, host_id = token(args["probe"]), token(args["host"])
    require(isinstance(args["targets"], dict), "expected client target map")
    require(not db.execute("SELECT 1 FROM probes WHERE id=?", (identity,)).fetchone(), "probe already recorded")
    targets = {token(client): token(target) for client, target in args["targets"].items()}
    assigned = {row["client"] for row in rows(db, "SELECT client FROM host_clients WHERE host=?", (host_id,))}
    require(set(targets) <= assigned, "target client is not assigned to host")
    window_id = token(args["window"]) if "window" in args else None
    result = {"probe": identity, **evaluate_load(db, host_id, targets, window_id)}
    # A probe is signed evidence even when the cutover is infeasible: its
    # conclusion names the exact tick that cannot be promised, and the row is
    # immutable once written so later configurations cannot rewrite it.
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
