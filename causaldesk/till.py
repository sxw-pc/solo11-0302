"""Local simulator for custody movements made by a cash drawer."""
import json

from .store import encode, integer, keys, one, require, rows, token

NAME = "till"
SCHEMA = """
CREATE TABLE IF NOT EXISTS till_notes(id TEXT PRIMARY KEY, cents INTEGER NOT NULL, holder TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS till_packets(id TEXT PRIMARY KEY, contents TEXT NOT NULL);
"""
CAPACITY = 2


def load(db, args):
    keys(args, ("serial", "cents", "holder"))
    serial, holder = token(args["serial"]), token(args["holder"])
    cents = integer(args["cents"], 1)
    require(not db.execute("SELECT 1 FROM till_notes WHERE id=?", (serial,)).fetchone(), "note already present")
    held = db.execute("SELECT count(*) FROM till_notes WHERE holder=?", (holder,)).fetchone()[0]
    require(held < CAPACITY, "compartment holds at most two notes")
    db.execute("INSERT INTO till_notes VALUES (?,?,?)", (serial, cents, holder))
    return {"serial": serial, "cents": cents, "holder": holder}


def transfer(db, args):
    keys(args, ("packet", "source", "destination", "serials"))
    packet, source, destination = (token(args[k]) for k in ("packet", "source", "destination"))
    require(source != destination, "packet has same source and destination")
    serials = args["serials"]
    require(isinstance(serials, list) and bool(serials), "expected at least one note")
    serials = sorted(token(serial) for serial in serials)
    require(len(serials) == len(set(serials)), "duplicate note in packet")
    require(not db.execute("SELECT 1 FROM till_packets WHERE id=?", (packet,)).fetchone(), "packet already dispatched")
    notes = []
    for serial in serials:
        note = one(db, "SELECT * FROM till_notes WHERE id=?", (serial,))
        require(note["holder"] == source, "note not held at source")
        notes.append({"serial": serial, "cents": note["cents"]})
    held = db.execute("SELECT count(*) FROM till_notes WHERE holder=?", (destination,)).fetchone()[0]
    require(held + len(serials) <= CAPACITY, "compartment holds at most two notes")
    result = {"packet": packet, "source": source, "destination": destination, "notes": notes,
              "cents": sum(note["cents"] for note in notes)}
    db.executemany("UPDATE till_notes SET holder=? WHERE id=?", [(destination, serial) for serial in serials])
    db.execute("INSERT INTO till_packets VALUES (?,?)", (packet, encode(result)))
    return result


def read(db, args):
    keys(args, ("packet",))
    return json.loads(one(db, "SELECT contents FROM till_packets WHERE id=?", (token(args["packet"]),))["contents"])


def inspect(db):
    return {"notes": rows(db, "SELECT * FROM till_notes ORDER BY id"),
            "packets": [json.loads(row[0]) for row in db.execute("SELECT contents FROM till_packets ORDER BY id")]}


COMMANDS = {"load": load, "transfer": transfer, "read": read}
