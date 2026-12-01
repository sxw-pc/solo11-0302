"""Synthetic example of a configuration-driven specimen reading head.

The table has three sampleable slots (0..2) and one staging slot (3).  A
historical inspection sheet assigns original addresses 0, 1 and 2 to three
specimens; some addresses may already have real receipts when the reading head
is reversed.  ``resume`` reports the continuation strictly from the real table
and never discards receipts or moves, and ``handover`` signs exactly one
executable read sheet for every outstanding address.

Two bench authorities exist and the signer may pick either for the same
outstanding sheet.  They are not interchangeable:

``retained-bench`` -> ``adapted`` read sheet
    The table is left untouched.  One distance-preserving map (the reflection
    ``address -> origin - address`` of the reversed head) covers every
    outstanding original address.  The receiving bench installs that map and
    reuses the same head snapshot.  A controller that does *not* install the map
    and sends a literal original address reaches whatever specimen is physically
    there; that observation is not a native-address permission.

``stopped-bench`` -> ``native`` read sheet
    The specimens are rearranged first, only along the site-authorized directed
    transitions of the mandate and only onto empty slots, so the reversed head
    lands the literal original addresses on their own specimens.  The sheet
    repeats those addresses unchanged and needs no downloadable adapter, so the
    offline controller can execute it directly.
"""
import json
from . import catalog, rollout
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "fixture"
SCHEMA = """
CREATE TABLE IF NOT EXISTS specimens(id TEXT PRIMARY KEY, slot INTEGER UNIQUE NOT NULL, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS head_reads(id TEXT PRIMARY KEY,
    client TEXT NOT NULL REFERENCES clients(id), snapshot TEXT NOT NULL REFERENCES snapshots(name),
    address INTEGER NOT NULL, slot INTEGER NOT NULL, specimen TEXT NOT NULL REFERENCES specimens(id), value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS inspections(
    id TEXT PRIMARY KEY, collection TEXT NOT NULL, client TEXT NOT NULL REFERENCES clients(id),
    head TEXT NOT NULL REFERENCES snapshots(name), status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS inspection_targets(
    inspection TEXT NOT NULL REFERENCES inspections(id), specimen TEXT NOT NULL REFERENCES specimens(id),
    address INTEGER NOT NULL, PRIMARY KEY(inspection,specimen));
CREATE TABLE IF NOT EXISTS bench_mandates(
    id TEXT PRIMARY KEY, contract TEXT NOT NULL, transitions TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS handovers(
    id TEXT PRIMARY KEY, inspection TEXT NOT NULL REFERENCES inspections(id), form TEXT NOT NULL,
    mandate TEXT NOT NULL REFERENCES bench_mandates(id), client TEXT NOT NULL REFERENCES clients(id),
    head TEXT NOT NULL REFERENCES snapshots(name), checksum TEXT NOT NULL, sheet TEXT NOT NULL);
"""
SAMPLEABLE = range(0, 3)
STAGING = 3
CONTRACTS = {"retained-bench": "adapted", "stopped-bench": "native"}
CONTROLLERS = {"adapted": "adapter-installed", "native": "offline-direct"}


def head_of(db, name):
    """Resolve a snapshot's head payload into (snapshot, direction, origin)."""
    snap = catalog.snapshot(db, name)
    payload = snap["revisions"].get("head", {}).get("payload")
    keys(payload, ("direction", "origin"))
    direction = payload["direction"]
    require(type(direction) is int and direction in (-1, 1), "invalid head direction")
    return snap, direction, integer(payload["origin"])


def occupant(db, slot):
    return db.execute("SELECT * FROM specimens WHERE slot=?", (slot,)).fetchone()


def load(db, args):
    keys(args, ("specimen", "slot", "value"))
    specimen, slot, value = token(args["specimen"]), integer(args["slot"]), integer(args["value"])
    require(slot in SAMPLEABLE or slot == STAGING, "slot is outside the table")
    require(not db.execute("SELECT 1 FROM specimens WHERE id=? OR slot=?", (specimen, slot)).fetchone(),
            "specimen or slot already loaded")
    db.execute("INSERT INTO specimens VALUES (?,?,?)", (specimen, slot, value))
    return {"specimen": specimen, "slot": slot}


def authorize(db, args):
    """Record a bench authority and the site-authorized directed transitions."""
    keys(args, ("mandate", "contract", "transitions"))
    identity, contract = token(args["mandate"]), token(args["contract"])
    require(contract in CONTRACTS, "unknown bench authority contract")
    raw = args["transitions"]
    require(isinstance(raw, list), "transitions must be an array")
    seen, transitions = set(), []
    for item in raw:
        keys(item, ("specimen", "source", "destination"))
        specimen = token(item["specimen"])
        source, destination = integer(item["source"]), integer(item["destination"])
        require(source in SAMPLEABLE or source == STAGING, "source is outside the table")
        require(destination in SAMPLEABLE or destination == STAGING, "destination is outside the table")
        require(source != destination, "source and destination coincide")
        one(db, "SELECT slot FROM specimens WHERE id=?", (specimen,))
        reference = (specimen, source, destination)
        require(reference not in seen, "duplicate directed transition")
        seen.add(reference)
        transitions.append({"specimen": specimen, "source": source, "destination": destination})
    require(contract == "stopped-bench" or not transitions, "retained bench does not authorize moves")
    require(not db.execute("SELECT 1 FROM bench_mandates WHERE id=?", (identity,)).fetchone(),
            "bench authority already issued")
    db.execute("INSERT INTO bench_mandates VALUES (?,?,?)", (identity, contract, encode(transitions)))
    return {"mandate": identity, "contract": contract, "transitions": transitions}


def move(db, args):
    """Reposition along an authorized directed transition, onto an empty slot."""
    keys(args, ("mandate", "specimen", "source", "destination"))
    mandate = one(db, "SELECT * FROM bench_mandates WHERE id=?", (token(args["mandate"]),))
    require(mandate["contract"] == "stopped-bench", "retained bench does not authorize moves")
    specimen = token(args["specimen"])
    source, destination = integer(args["source"]), integer(args["destination"])
    require(source in SAMPLEABLE or source == STAGING, "source is outside the table")
    require(destination in SAMPLEABLE or destination == STAGING, "destination is outside the table")
    require({"specimen": specimen, "source": source, "destination": destination}
            in json.loads(mandate["transitions"]), "directed transition not authorized")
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
    require(current["live"] is not None, "client has no live head")
    snap, direction, origin = head_of(db, current["live"])
    slot = integer(origin + direction * address)
    require(slot in SAMPLEABLE, "slot is not sampleable")
    require(not db.execute("SELECT 1 FROM head_reads WHERE id=?", (identity,)).fetchone(), "read already acquired")
    material = one(db, "SELECT * FROM specimens WHERE slot=?", (slot,))
    db.execute("INSERT INTO head_reads VALUES (?,?,?,?,?,?,?)",
               (identity, client, snap["name"], address, slot, material["id"], material["value"]))
    return read(db, {"read": identity})


def read(db, args):
    keys(args, ("read",))
    return dict(one(db, "SELECT * FROM head_reads WHERE id=?", (token(args["read"]),)))


def open_sheet(db, args):
    """Record the historical inspection sheet and the head that will resume it."""
    keys(args, ("inspection", "collection", "client", "head", "targets"))
    identity, collection = token(args["inspection"]), token(args["collection"])
    client = token(args["client"])
    targets = args["targets"]
    require(isinstance(targets, dict) and len(targets) == 3, "expected three designated specimens")
    require(sorted(targets.values()) == [0, 1, 2], "addresses must be exactly 0, 1 and 2")
    member = rollout.client(db, client)
    snap, direction, origin = head_of(db, token(args["head"]))
    require(direction == -1, "new head is not inverted")
    require(member["live"] == snap["name"], "client is not on the sheet head")
    for specimen in targets:
        one(db, "SELECT slot FROM specimens WHERE id=?", (token(specimen),))
    require(not db.execute("SELECT 1 FROM inspections WHERE id=?", (identity,)).fetchone(),
            "inspection already recorded")
    db.execute("INSERT INTO inspections VALUES (?,?,?,?,'pending')", (identity, collection, client, snap["name"]))
    db.executemany("INSERT INTO inspection_targets VALUES (?,?,?)",
                   ((identity, specimen, address) for specimen, address in
                    sorted(targets.items(), key=lambda item: item[1])))
    return {"inspection": identity, "collection": collection, "client": client, "head": snap["name"],
            "status": "pending", "targets": dict(targets)}


def outstanding(db, identity):
    """Split the sheet by real specimen receipt; an address alias never counts.

    Receipts are matched by specimen identity, so a read of A through original
    address 2 can never satisfy the pending C entry of the same sheet.
    """
    sheet = one(db, "SELECT * FROM inspections WHERE id=?", (identity,))
    targets = rows(db, """SELECT t.specimen,t.address,s.slot,s.value FROM inspection_targets t
                          JOIN specimens s ON s.id=t.specimen WHERE t.inspection=? ORDER BY t.address""", (identity,))
    receipts = {row["specimen"] for row in
                db.execute("SELECT specimen FROM head_reads WHERE client=?", (sheet["client"],))}
    for target in targets:
        target["reads"] = rows(db, "SELECT * FROM head_reads WHERE specimen=? AND client=? ORDER BY id",
                               (target["specimen"], sheet["client"]))
        target["done"] = target["specimen"] in receipts
    return targets


def resume(db, args):
    """Report the continuation from the real table; receipts and moves stay put."""
    keys(args, ("inspection",))
    identity = token(args["inspection"])
    sheet = one(db, "SELECT * FROM inspections WHERE id=?", (identity,))
    snap, direction, origin = head_of(db, sheet["head"])
    completed, pending = [], []
    for target in outstanding(db, identity):
        literal_slot = origin + direction * target["address"]
        reflected = direction * (target["address"] - origin)
        target["literal"] = {
            "address": target["address"], "slot": literal_slot,
            "reaches": (lambda row: None if row is None else row["id"])(occupant(db, literal_slot))}
        target["reflected"] = {
            "address": reflected, "slot": target["address"],
            "reaches": (lambda row: None if row is None else row["id"])(occupant(db, target["address"]))}
        (completed if target["done"] else pending).append(target)
    staging = rows(db, "SELECT * FROM specimens WHERE slot=? ORDER BY id", (STAGING,))
    return {"inspection": identity, "collection": sheet["collection"], "status": sheet["status"],
            "client": sheet["client"], "head": snap["name"], "direction": direction, "origin": origin,
            "completed": completed, "pending": pending, "staging": staging}


def distances(values):
    return sorted(abs(values[i] - values[j]) for i in range(len(values)) for j in range(i + 1, len(values)))


def handover(db, args):
    """Sign one executable read sheet for all outstanding targets, or reject."""
    keys(args, ("inspection", "handover", "mandate"))
    identity, ticket = token(args["inspection"]), token(args["handover"])
    mandate = one(db, "SELECT * FROM bench_mandates WHERE id=?", (token(args["mandate"]),))
    form = CONTRACTS[mandate["contract"]]
    sheet = one(db, "SELECT * FROM inspections WHERE id=?", (identity,))
    require(sheet["status"] == "pending", "inspection is not pending")
    require(not db.execute("SELECT 1 FROM handovers WHERE id=?", (ticket,)).fetchone(), "handover already issued")
    require(rollout.client(db, sheet["client"])["live"] == sheet["head"], "client is not on the sheet head")
    snap, direction, origin = head_of(db, sheet["head"])
    pending = [target for target in outstanding(db, identity) if not target["done"]]
    require(bool(pending), "inspection has no outstanding targets")
    for target in pending:
        require(target["slot"] in SAMPLEABLE,
                f"target {target['specimen']} is in staging slot {target['slot']}")

    entries = []
    for target in pending:
        designated = target["address"]
        if form == "adapted":
            # Keep the table; the reflected address must reach the designated slot.
            address, slot = direction * (designated - origin), designated
        else:
            # Keep the address; the specimen must have been moved under it.
            address, slot = designated, origin + direction * designated
        require(address >= 0, f"read sheet not executable: {target['specimen']} maps outside the head")
        require(slot in SAMPLEABLE, f"read sheet not executable: {target['specimen']} needs slot {slot}")
        material = occupant(db, slot)
        require(material is not None and material["id"] == target["specimen"],
                f"read sheet not executable: {target['specimen']} is not at slot {slot}")
        entries.append({"read": f"{ticket}/{target['specimen']}", "specimen": target["specimen"],
                        "original_address": designated, "address": address, "slot": slot,
                        "value": material["value"]})
    require(len({entry["address"] for entry in entries}) == len(entries), "read sheet reuses an address")
    require(distances([entry["address"] for entry in entries]) ==
            distances([entry["original_address"] for entry in entries]),
            "adaptation is not distance preserving")

    literal = []
    for target in pending:
        reached = origin + direction * target["address"]
        material = occupant(db, reached)
        literal.append({"specimen": target["specimen"], "original_address": target["address"],
                        "slot": reached, "reaches": None if material is None else material["id"]})
    core = {"inspection": identity, "collection": sheet["collection"], "client": sheet["client"],
            "head": snap["name"], "head_checksum": snap["checksum"], "form": form,
            "mandate": mandate["id"], "contract": mandate["contract"],
            "controller": CONTROLLERS[form], "adapter_required": form == "adapted",
            "permits_native_addresses": form == "native",
            "map": {"kind": "reflection" if form == "adapted" else "identity",
                    "direction": direction, "origin": origin,
                    "equation": "sheet_address = direction * (original_address - origin)"
                    if form == "adapted" else "sheet_address = original_address",
                    "original_addresses": [entry["original_address"] for entry in entries],
                    "sheet_addresses": [entry["address"] for entry in entries]},
            "entries": entries, "literal": literal}
    checksum = digest(core)
    payload = {**core, "checksum": checksum}
    db.execute("INSERT INTO handovers VALUES (?,?,?,?,?,?,?,?)",
               (ticket, identity, form, mandate["id"], sheet["client"], snap["name"], checksum, encode(payload)))
    db.execute("UPDATE inspections SET status='handed_over' WHERE id=?", (identity,))
    return payload


def sheet(db, args):
    keys(args, ("handover",))
    record = one(db, "SELECT * FROM handovers WHERE id=?", (token(args["handover"]),))
    return {"id": record["id"], "inspection": record["inspection"], "form": record["form"],
            "mandate": record["mandate"], "client": record["client"], "head": record["head"],
            "checksum": record["checksum"], "sheet": json.loads(record["sheet"])}


def execute(db, args):
    """Run a signed read sheet as delivered; every entry becomes a real receipt."""
    keys(args, ("handover", "run"))
    ticket, run = token(args["handover"]), token(args["run"])
    record = one(db, "SELECT * FROM handovers WHERE id=?", (ticket,))
    payload = json.loads(record["sheet"])
    member = rollout.client(db, record["client"])
    require(member["live"] == record["head"], "client is not on the sheet head")
    snap, direction, origin = head_of(db, record["head"])
    results = []
    for entry in payload["entries"]:
        identity = f"{ticket}/{run}/{entry['specimen']}"
        prior = db.execute("SELECT * FROM head_reads WHERE id=?", (identity,)).fetchone()
        if prior is not None:
            results.append(dict(prior))
            continue
        require(origin + direction * entry["address"] == entry["slot"],
                "read sheet no longer matches the head geometry")
        material = occupant(db, entry["slot"])
        require(material is not None and material["id"] == entry["specimen"],
                "read sheet is no longer executable on this table")
        db.execute("INSERT INTO head_reads VALUES (?,?,?,?,?,?,?)",
                   (identity, record["client"], snap["name"], entry["address"], entry["slot"],
                    entry["specimen"], material["value"]))
        results.append(dict(one(db, "SELECT * FROM head_reads WHERE id=?", (identity,))))
    if not any(not target["done"] for target in outstanding(db, record["inspection"])):
        db.execute("UPDATE inspections SET status='complete' WHERE id=?", (record["inspection"],))
    return results


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("specimens", "id"), ("head_reads", "id"), ("inspections", "id"),
                                 ("inspection_targets", "inspection,address"),
                                 ("bench_mandates", "id"), ("handovers", "id"))}


COMMANDS = {"load": load, "move": move, "authorize": authorize, "sample": sample, "read": read,
            "open_sheet": open_sheet, "resume": resume, "handover": handover, "sheet": sheet,
            "execute": execute}
