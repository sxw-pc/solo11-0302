"""Capability cohort publication, generation fences and scoped client pins."""
import json
from . import catalog
from .store import encode, integer, keys, one, require, rows, token

NAME = "rollout"
SCHEMA = """
CREATE TABLE IF NOT EXISTS clients(
    id TEXT PRIMARY KEY, cohort TEXT NOT NULL, features TEXT NOT NULL,
    profile INTEGER NOT NULL, generation INTEGER NOT NULL, live TEXT REFERENCES snapshots(name));
CREATE TABLE IF NOT EXISTS pins(
    client TEXT NOT NULL REFERENCES clients(id), key TEXT NOT NULL, rev INTEGER NOT NULL,
    PRIMARY KEY(client,key), FOREIGN KEY(key,rev) REFERENCES revisions(key,rev));
CREATE TABLE IF NOT EXISTS waves(
    name TEXT PRIMARY KEY, cohort TEXT NOT NULL, fallbacks TEXT NOT NULL, cap INTEGER NOT NULL,
    status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS offers(
    wave TEXT NOT NULL REFERENCES waves(name), client TEXT NOT NULL REFERENCES clients(id),
    target TEXT NOT NULL REFERENCES snapshots(name), profile INTEGER NOT NULL, generation INTEGER NOT NULL,
    status TEXT NOT NULL, admission TEXT, PRIMARY KEY(wave,client));
"""


def clock(args, required):
    # The logical clock is optional for ordinary waves; a retired target forces callers to supply it.
    require(isinstance(args, dict) and set(args) in (set(required), set(required) | {"now"}),
            "unexpected object fields")
    return integer(args["now"]) if "now" in args else None


def client(db, identity):
    return one(db, "SELECT * FROM clients WHERE id=?", (identity,))


def conflict(db, member, manifest):
    # Retired-revision eligibility is decided separately through scoped readmission evidence,
    # so both invoice and confirmation evaluate the same expiring license basis.
    missing = sorted(set(manifest["features"]) - set(json.loads(member["features"])))
    if missing:
        return "missing capabilities: " + ",".join(missing)
    for pin in db.execute("SELECT key,rev FROM pins WHERE client=? ORDER BY key", (member["id"],)):
        if manifest["versions"].get(pin["key"]) != pin["rev"]:
            return f"pinned {pin['key']}@{pin['rev']}"
    return None


def enroll(db, args):
    keys(args, ("client", "cohort", "features", "expected_profile"))
    identity, cohort = token(args["client"]), token(args["cohort"])
    new = encode(catalog.feature_set(args["features"]))
    expected = integer(args["expected_profile"])
    current = db.execute("SELECT * FROM clients WHERE id=?", (identity,)).fetchone()
    if current is None:
        require(expected == 0, "new client profile must start at zero")
        db.execute("INSERT INTO clients VALUES (?,?,?,1,0,NULL)", (identity, cohort, new))
    else:
        require(expected == current["profile"], "stale client profile")
        require(current["cohort"] == cohort, "client cohort is immutable")
        if current["live"]:
            required = catalog.snapshot(db, current["live"])["features"]
            require(set(required) <= set(json.loads(new)), "cannot remove live snapshot capability")
        db.execute("UPDATE clients SET features=?,profile=profile+1 WHERE id=?", (new, identity))
    return {"client": identity, "profile": expected + 1}


def pin(db, args):
    keys(args, ("client", "key", "rev", "expected_profile"))
    identity, key = token(args["client"]), token(args["key"])
    member = client(db, identity)
    require(member["profile"] == integer(args["expected_profile"]), "stale client profile")
    if args["rev"] is None:
        deleted = db.execute("DELETE FROM pins WHERE client=? AND key=?", (identity, key))
        require(deleted.rowcount == 1, "pin is absent")
    else:
        rev = integer(args["rev"], 1)
        require(member["live"] is not None and catalog.snapshot(db, member["live"])["versions"].get(key) == rev,
                "pin must name a revision already live at the client")
        db.execute("INSERT INTO pins VALUES (?,?,?) ON CONFLICT(client,key) DO UPDATE SET rev=excluded.rev",
                   (identity, key, rev))
    db.execute("UPDATE clients SET profile=profile+1 WHERE id=?", (identity,))
    return {"client": identity, "key": key, "rev": args["rev"], "profile": member["profile"] + 1}


def open_wave(db, args):
    keys(args, ("wave", "cohort", "targets", "capacity"))
    name, cohort = token(args["wave"]), token(args["cohort"])
    targets = args["targets"]
    require(isinstance(targets, list) and bool(targets), "empty rollout targets")
    targets = [catalog.snapshot(db, token(target))["name"] for target in targets]
    require(len(set(targets)) == len(targets), "duplicate rollout target")
    require(not db.execute("SELECT 1 FROM waves WHERE name=?", (name,)).fetchone(), "wave already exists")
    cap = integer(args["capacity"], 1)
    db.execute("INSERT INTO waves VALUES (?,?,?,?,'open')", (name, cohort, encode(targets), cap))
    return {"wave": name, "targets": targets, "capacity": cap}


def offer(db, args):
    name, identity = token(args["wave"]), token(args["client"])
    now = clock(args, ("wave", "client"))
    wave = one(db, "SELECT * FROM waves WHERE name=?", (name,))
    member = client(db, identity)
    require(wave["status"] == "open" and wave["cohort"] == member["cohort"], "wave unavailable for cohort")
    require(not db.execute("SELECT 1 FROM offers WHERE wave=? AND client=?", (name, identity)).fetchone(),
            "client already offered in this wave")
    used = db.execute("SELECT count(*) FROM offers WHERE wave=? AND status IN ('offered','acknowledged')", (name,)).fetchone()[0]
    require(used < wave["cap"], "wave capacity exhausted")
    problems = []
    for target in json.loads(wave["fallbacks"]):
        manifest = catalog.snapshot(db, target)
        if member["live"] == target:
            problems.append("already live: " + target)
            continue
        if reason := conflict(db, member, manifest):
            problems.append(reason)
            continue
        basis, reason = catalog.admission_decision(db, manifest, member["cohort"], now)
        if reason:
            problems.append(reason)
            continue
        db.execute("""INSERT INTO offers(wave,client,target,profile,generation,status,admission)
                      VALUES (?,?,?,?,?, 'offered', ?)""",
                   (name, identity, target, member["profile"], member["generation"], basis))
        return {"wave": name, "client": identity, "target": target, "checksum": manifest["checksum"],
                "generation": member["generation"], "profile": member["profile"], "admission": basis}
    require(False, "no compatible target; " + "; ".join(problems))


def move(db, member, target):
    db.execute("UPDATE clients SET live=?,generation=generation+1 WHERE id=?", (target, member["id"]))
    db.execute("UPDATE offers SET status='invalidated' WHERE client=? AND status='offered'", (member["id"],))
    return member["generation"] + 1


def acknowledge(db, args):
    name, identity = token(args["wave"]), token(args["client"])
    now = clock(args, ("wave", "client", "checksum"))
    member = client(db, identity)
    ticket = one(db, "SELECT * FROM offers WHERE wave=? AND client=?", (name, identity))
    require(ticket["status"] == "offered", "offer is not outstanding")
    require(ticket["generation"] == member["generation"] and ticket["profile"] == member["profile"], "offer fence stale")
    manifest = catalog.snapshot(db, ticket["target"])
    require(args["checksum"] == manifest["checksum"], "snapshot receipt checksum mismatch")
    reason = conflict(db, member, manifest)
    require(reason is None, reason)
    basis, reason = catalog.admission_decision(db, manifest, member["cohort"], now)
    require(reason is None, reason)
    # A ticket issued before readmission (or under different evidence) cannot be confirmed
    # on the strength of a newer license: activation needs a fresh ticket on the live basis.
    require(ticket["admission"] == basis, "offer admission fence stale")
    generation = move(db, member, ticket["target"])
    db.execute("UPDATE offers SET status='acknowledged' WHERE wave=? AND client=?", (name, identity))
    return {"activated": ticket["target"], "client": identity, "generation": generation}


def cancel(db, args):
    keys(args, ("wave", "client"))
    name, identity = token(args["wave"]), token(args["client"])
    cursor = db.execute("UPDATE offers SET status='cancelled' WHERE wave=? AND client=? AND status='offered'", (name, identity))
    require(cursor.rowcount == 1, "offer is not outstanding")
    return {"cancelled": identity, "wave": name}


def close(db, args):
    keys(args, ("wave",))
    name = token(args["wave"])
    cursor = db.execute("UPDATE waves SET status='closed' WHERE name=? AND status='open'", (name,))
    require(cursor.rowcount == 1, "wave is not open")
    cursor = db.execute("UPDATE offers SET status='cancelled' WHERE wave=? AND status='offered'", (name,))
    return {"closed": name, "released": cursor.rowcount}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("clients", "id"), ("pins", "client,key"), ("waves", "name"), ("offers", "wave,client"))}


COMMANDS = {"enroll": enroll, "pin": pin, "open": open_wave, "offer": offer,
            "ack": acknowledge, "cancel": cancel, "close": close}
