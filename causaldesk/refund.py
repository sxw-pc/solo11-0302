"""Resumable full refunds coordinated across the cashier desk and the cash drawer.

The cashier database records the refund bookkeeping: one settled payment (an
order and its original quote) maps to at most one full refund, and the amount
owed is pinned to the stored quote, never to a fresh calculation. The drawer
database holds the physical truth: which compartment each note is in and which
packets really moved. The two SQLite files never share a transaction, so the
clerk finishes a physical delivery on the drawer first and then notifies the
cashier. If the link breaks in between, the coordinator recognizes the packets
the drawer already committed (they are namespaced per refund) and continues
from the first real delivery instead of starting over.
"""
import json
import re
from contextlib import closing

from .store import encode, integer, keys, one, require, rows, token

NAME = "refund"
SCHEMA = """
CREATE TABLE IF NOT EXISTS refunds(
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE REFERENCES orders(id),
    quote TEXT NOT NULL REFERENCES quotes(id), collection TEXT NOT NULL,
    originals TEXT NOT NULL, due INTEGER NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refund_grants(
    refund TEXT NOT NULL REFERENCES refunds(id), route TEXT NOT NULL,
    approver TEXT NOT NULL, PRIMARY KEY(refund, route));
CREATE TABLE IF NOT EXISTS refund_packets(
    packet TEXT PRIMARY KEY, refund TEXT NOT NULL REFERENCES refunds(id),
    route TEXT NOT NULL, destination TEXT NOT NULL, notes TEXT NOT NULL, cents INTEGER NOT NULL);
"""
ROUTES = ("original", "equivalent")
DESTINATIONS = ("customer", "reserve")


def note_list(value):
    require(isinstance(value, list) and bool(value), "expected at least one note")
    notes = []
    for item in value:
        require(isinstance(item, dict) and set(item) == {"serial", "cents"}, "unexpected note fields")
        notes.append({"serial": token(item["serial"]), "cents": integer(item["cents"], 1)})
    serials = [note["serial"] for note in notes]
    require(len(serials) == len(set(serials)), "duplicate note in packet")
    return notes


def locked_route(db, refund):
    row = db.execute("SELECT route FROM refund_packets WHERE refund=? ORDER BY packet LIMIT 1", (refund,)).fetchone()
    return row["route"] if row else None


def delivered_cents(db, refund):
    row = db.execute("SELECT COALESCE(SUM(cents),0) FROM refund_packets WHERE refund=? AND destination='customer'",
                     (refund,)).fetchone()
    return row[0]


def disposed_serials(db, refund):
    disposed = set()
    for packet in rows(db, "SELECT route, destination, notes FROM refund_packets WHERE refund=?", (refund,)):
        if packet["route"] == "original" or packet["destination"] == "reserve":
            disposed.update(note["serial"] for note in json.loads(packet["notes"]))
    return disposed


def require_route(db, refund, route):
    locked = locked_route(db, refund["id"])
    if locked is not None and locked != route:
        remaining = refund["due"] - delivered_cents(db, refund["id"])
        require(False, f"refund bound to {locked} route with {remaining} cents outstanding")


def open_refund(db, args):
    keys(args, ("refund", "order", "quote", "collection", "notes"))
    identity, order_id, quote_id, collection = (token(args[k]) for k in ("refund", "order", "quote", "collection"))
    require(":" not in identity, "refund id must not contain ':'")
    notes = note_list(args["notes"])
    require(not db.execute("SELECT 1 FROM refunds WHERE id=?", (identity,)).fetchone(), "refund already registered")
    one(db, "SELECT * FROM orders WHERE id=?", (order_id,))
    quoted = one(db, "SELECT * FROM quotes WHERE id=?", (quote_id,))
    require(quoted["order_id"] == order_id, "quote does not belong to order")
    due = json.loads(quoted["calculation"])["payable"]
    require(sum(note["cents"] for note in notes) == due, "collection does not match the quoted payment")
    require(not db.execute("SELECT 1 FROM refunds WHERE order_id=?", (order_id,)).fetchone(),
            "order already has a refund")
    db.execute("INSERT INTO refunds VALUES (?,?,?,?,?,?,?)",
               (identity, order_id, quote_id, collection, encode(notes), due, "open"))
    return {"refund": identity, "order": order_id, "quote": quote_id, "collection": collection,
            "due": due, "originals": notes}


def authorize(db, args):
    keys(args, ("refund", "route", "approver"))
    identity, route, approver = (token(args[k]) for k in ("refund", "route", "approver"))
    refund = one(db, "SELECT * FROM refunds WHERE id=?", (identity,))
    require(refund["status"] == "open", "refund already closed")
    require(route in ROUTES, "unknown refund route")
    require_route(db, refund, route)
    require(not db.execute("SELECT 1 FROM refund_grants WHERE refund=? AND route=?", (identity, route)).fetchone(),
            "route already authorized")
    db.execute("INSERT INTO refund_grants VALUES (?,?,?)", (identity, route, approver))
    return {"refund": identity, "route": route, "approver": approver}


def post(db, args):
    keys(args, ("refund", "packet", "route", "destination", "notes"))
    identity, packet, route, destination = (token(args[k]) for k in ("refund", "packet", "route", "destination"))
    refund = one(db, "SELECT * FROM refunds WHERE id=?", (identity,))
    require(refund["status"] == "open", "refund already closed")
    require(packet.startswith(identity + ":"), "packet not issued by this refund")
    require(route in ROUTES, "unknown refund route")
    require(destination in DESTINATIONS, "unknown delivery destination")
    notes = note_list(args["notes"])
    cents = sum(note["cents"] for note in notes)
    require(not db.execute("SELECT 1 FROM refund_packets WHERE packet=?", (packet,)).fetchone(), "packet already posted")
    require(db.execute("SELECT 1 FROM refund_grants WHERE refund=? AND route=?", (identity, route)).fetchone(),
            "route not authorized")
    require_route(db, refund, route)
    originals = json.loads(refund["originals"])
    disposed = disposed_serials(db, identity)
    outstanding = [note for note in originals if note["serial"] not in disposed]
    if destination == "reserve":
        require(route == "equivalent", "recovery requires the equivalent route")
        require(all(any(candidate == note for candidate in outstanding) for note in notes),
                "recovery is not an outstanding original note")
    elif route == "original":
        require(all(any(candidate == note for candidate in outstanding) for note in notes),
                "delivery is not an outstanding original note")
    else:
        known = {note["serial"] for note in originals}
        require(all(note["serial"] not in known for note in notes),
                "equivalent delivery must exclude original notes")
    if destination == "customer":
        require(delivered_cents(db, identity) + cents <= refund["due"], "delivery exceeds refund due")
    db.execute("INSERT INTO refund_packets VALUES (?,?,?,?,?,?)",
               (packet, identity, route, destination, encode(notes), cents))
    current = state(db, identity)
    if current["remaining"] == 0 and not current["outstanding"]:
        db.execute("UPDATE refunds SET status='closed' WHERE id=?", (identity,))
        current["status"] = "closed"
    return {"refund": identity, "packet": packet, "route": route, "destination": destination,
            "cents": cents, "delivered": current["delivered"], "remaining": current["remaining"],
            "status": current["status"]}


def state(db, identity):
    refund = one(db, "SELECT * FROM refunds WHERE id=?", (identity,))
    grants = {row["route"]: row["approver"] for row in
              db.execute("SELECT route, approver FROM refund_grants WHERE refund=? ORDER BY route", (identity,))}
    packets = rows(db, "SELECT * FROM refund_packets WHERE refund=? ORDER BY packet", (identity,))
    originals = json.loads(refund["originals"])
    disposed = set()
    for packet in packets:
        if packet["route"] == "original" or packet["destination"] == "reserve":
            disposed.update(note["serial"] for note in json.loads(packet["notes"]))
    deliveries = [packet for packet in packets if packet["destination"] == "customer"]
    recoveries = [packet for packet in packets if packet["destination"] == "reserve"]
    delivered = sum(packet["cents"] for packet in deliveries)
    return {
        "refund": identity,
        "order": refund["order_id"],
        "quote": refund["quote"],
        "collection": refund["collection"],
        "due": refund["due"],
        "delivered": delivered,
        "remaining": refund["due"] - delivered,
        "route": packets[0]["route"] if packets else None,
        "status": refund["status"],
        "grants": grants,
        "originals": originals,
        "outstanding": [note for note in originals if note["serial"] not in disposed],
        "deliveries": [{"packet": packet["packet"], "route": packet["route"],
                        "notes": json.loads(packet["notes"]), "cents": packet["cents"]}
                       for packet in deliveries],
        "recoveries": [{"packet": packet["packet"], "notes": json.loads(packet["notes"]), "cents": packet["cents"]}
                       for packet in recoveries],
    }


def lookup(db, args):
    require(isinstance(args, dict) and len(args) == 1, "expected exactly one lookup key")
    if "refund" in args:
        identity = token(args["refund"])
    elif "order" in args:
        identity = one(db, "SELECT id FROM refunds WHERE order_id=?", (token(args["order"]),))["id"]
    else:
        require(False, "unexpected object fields")
    return state(db, identity)


def inspect(db):
    return {"refunds": rows(db, "SELECT * FROM refunds ORDER BY id"),
            "grants": rows(db, "SELECT * FROM refund_grants ORDER BY refund,route"),
            "packets": rows(db, "SELECT * FROM refund_packets ORDER BY packet")}


COMMANDS = {"open": open_refund, "authorize": authorize, "post": post, "lookup": lookup}


# --- Coordinator: drives the two independent databases without a shared transaction.


def packet_history(drawer, refund):
    """Drawer packets issued for a refund, ordered by their sequence number."""
    pattern = re.compile(re.escape(refund) + r":(\d+)")
    found = []
    for packet in drawer.inspect("till")["packets"]:
        match = pattern.fullmatch(packet["packet"])
        if match:
            found.append((int(match.group(1)), packet))
    return [packet for _, packet in sorted(found)]


def view(cashier, refund):
    """Current cashier-side state of a refund (查单)."""
    with closing(cashier.connect()) as db:
        return state(db, refund)


def adopt(cashier, drawer, refund):
    """Post drawer packets the cashier has not recorded yet (crash recovery)."""
    current = view(cashier, refund)
    posted = {packet["packet"] for packet in current["deliveries"] + current["recoveries"]}
    originals = {note["serial"] for note in current["originals"]}
    adopted = []
    for packet in packet_history(drawer, refund):
        if packet["packet"] in posted:
            continue
        serials = {note["serial"] for note in packet["notes"]}
        if packet["destination"] == "reserve":
            route = "equivalent"
        else:
            route = "original" if serials <= originals else "equivalent"
        outcome = cashier.submit({"id": packet["packet"] + ":post", "op": "refund.post", "args": {
            "refund": refund, "packet": packet["packet"], "route": route,
            "destination": packet["destination"], "notes": packet["notes"]}})
        require(outcome["status"] == "accepted", outcome.get("reason", "cashier posting failed"))
        adopted.append(outcome["result"])
    return adopted


def step(cashier, drawer, refund, route, serials=None):
    """Sync with the drawer, then perform at most one physical delivery for the refund."""
    adopted = adopt(cashier, drawer, refund)
    current = view(cashier, refund)
    if current["status"] == "closed":
        return {"adopted": adopted, "packet": None, "state": current}
    locked = current["route"]
    require(locked is None or locked == route,
            f"refund bound to {locked} route with {current['remaining']} cents outstanding")
    require(route in current["grants"], "route not authorized")
    packet = f"{refund}:{len(packet_history(drawer, refund)) + 1}"
    notes = {row["id"]: row for row in drawer.inspect("till")["notes"]}
    if route == "original":
        require(current["outstanding"], "no outstanding original notes")
        serial = current["outstanding"][0]["serial"]
        require(serial in notes, "original note missing from drawer")
        source, destination, chosen = notes[serial]["holder"], "customer", [serial]
    elif current["delivered"] < current["due"]:
        require(isinstance(serials, list) and bool(serials), "equivalent delivery needs reserve serials")
        chosen = [token(serial) for serial in serials]
        require(len(set(chosen)) == len(chosen), "duplicate note in packet")
        require(all(serial in notes for serial in chosen), "reserve note missing from drawer")
        holders = {notes[serial]["holder"] for serial in chosen}
        require(len(holders) == 1, "equivalent notes must share a compartment")
        total = sum(notes[serial]["cents"] for serial in chosen)
        require(total == current["remaining"], "equivalent delivery must cover the remaining due")
        known = {note["serial"] for note in current["originals"]}
        require(not (set(chosen) & known), "equivalent delivery must exclude original notes")
        source, destination = next(iter(holders)), "customer"
    else:
        require(current["outstanding"], "no outstanding original notes")
        serial = current["outstanding"][0]["serial"]
        require(serial in notes, "original note missing from drawer")
        source, destination, chosen = notes[serial]["holder"], "reserve", [serial]
    moved = drawer.submit({"id": packet + ":transfer", "op": "till.transfer", "args": {
        "packet": packet, "source": source, "destination": destination, "serials": chosen}})
    require(moved["status"] == "accepted", moved.get("reason", "drawer transfer failed"))
    posted = cashier.submit({"id": packet + ":post", "op": "refund.post", "args": {
        "refund": refund, "packet": packet, "route": route,
        "destination": destination, "notes": moved["result"]["notes"]}})
    require(posted["status"] == "accepted", posted.get("reason", "cashier posting failed"))
    return {"adopted": adopted, "packet": packet, "moved": moved["result"], "posted": posted["result"]}


def settle(cashier, drawer, refund, route, serials=None):
    """Drive a refund until it closes, recognizing whatever the drawer already committed."""
    rounds = []
    for _ in range(100):
        result = step(cashier, drawer, refund, route, serials)
        rounds.append(result)
        if result["packet"] is None:
            return rounds
    require(False, "refund did not settle")


def begin(cashier, drawer, refund, order, quote, collection):
    """Open a refund against the original quote and its real collection packet."""
    with closing(drawer.connect()) as db:
        contents = json.loads(one(db, "SELECT contents FROM till_packets WHERE id=?", (collection,))["contents"])
    outcome = cashier.submit({"id": f"{refund}:open", "op": "refund.open", "args": {
        "refund": refund, "order": order, "quote": quote,
        "collection": collection, "notes": contents["notes"]}})
    require(outcome["status"] == "accepted", outcome.get("reason", "refund open failed"))
    return outcome["result"]


def grant(cashier, refund, route, approver):
    """Record one of the two route authorizations on the cashier side."""
    outcome = cashier.submit({"id": f"{refund}:grant:{route}", "op": "refund.authorize",
                              "args": {"refund": refund, "route": route, "approver": approver}})
    require(outcome["status"] == "accepted", outcome.get("reason", "grant failed"))
    return outcome["result"]
