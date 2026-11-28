"""Quote synthetic billing orders under the client's live immutable price rules."""
import json

from . import catalog, rollout
from .store import encode, integer, keys, one, require, rows, token

NAME = "billing"
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, client TEXT NOT NULL REFERENCES clients(id), lines TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quotes(id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
    snapshot TEXT NOT NULL REFERENCES snapshots(name), calculation TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS authorizations(id TEXT PRIMARY KEY, quote TEXT NOT NULL REFERENCES quotes(id),
    budget INTEGER NOT NULL, result TEXT NOT NULL);
"""


def order(db, args):
    keys(args, ("order", "client", "lines"))
    identity, client = (token(args[k]) for k in ("order", "client"))
    rollout.client(db, client)
    require(isinstance(args["lines"], dict) and bool(args["lines"]), "order needs a nonempty line map")
    lines = {token(k): integer(v, 1) for k, v in args["lines"].items()}
    require(not db.execute("SELECT 1 FROM orders WHERE id=?", (identity,)).fetchone(), "order already registered")
    db.execute("INSERT INTO orders VALUES (?,?,?)", (identity, client, encode(lines)))
    return {"order": identity, "client": client, "lines": lines}


def calculation(db, order_row):
    member = rollout.client(db, order_row["client"])
    require(member["live"] is not None, "no live price configuration")
    snapshot = catalog.snapshot(db, member["live"])
    require(not catalog.invalid_revisions(db, snapshot), "live price includes a retired revision")
    payload = snapshot["revisions"].get("pricing", {}).get("payload")
    require(isinstance(payload, dict) and isinstance(payload.get("rates"), dict), "no billing rates in live configuration")
    totals = {}
    for sku, quantity in json.loads(order_row["lines"]).items():
        require(sku in payload["rates"], "price unavailable")
        totals[sku] = quantity * integer(payload["rates"][sku])
    return {"order": order_row["id"], "client": member["id"], "generation": member["generation"],
            "snapshot": snapshot["name"], "checksum": snapshot["checksum"], "totals": totals, "payable": sum(totals.values())}


def quote(db, args):
    keys(args, ("quote", "order"))
    identity, order_id = (token(args[k]) for k in ("quote", "order"))
    require(not db.execute("SELECT 1 FROM quotes WHERE id=?", (identity,)).fetchone(), "quote exists")
    answer = {"quote": identity, **calculation(db, one(db, "SELECT * FROM orders WHERE id=?", (order_id,)))}
    db.execute("INSERT INTO quotes VALUES (?,?,?,?)", (identity, order_id, answer["snapshot"], encode(answer)))
    return answer


def read_quote(db, args):
    keys(args, ("quote",))
    result = one(db, "SELECT calculation FROM quotes WHERE id=?", (token(args["quote"]),))
    return json.loads(result["calculation"])


def authorize(db, args):
    keys(args, ("authorization", "quote", "budget"))
    identity = token(args["authorization"])
    quote_id, budget = token(args["quote"]), integer(args["budget"])
    require(not db.execute("SELECT 1 FROM authorizations WHERE id=?", (identity,)).fetchone(), "authorization exists")
    quoted = read_quote(db, {"quote": quote_id})
    answer = {"authorization": identity, "quote": quote_id, "budget": budget, "payable": quoted["payable"],
              "approved": quoted["payable"] <= budget}
    db.execute("INSERT INTO authorizations VALUES (?,?,?,?)", (identity, quote_id, budget, encode(answer)))
    return answer


def inspect(db):
    return {name: rows(db, f"SELECT * FROM {name} ORDER BY id") for name in ("orders", "quotes", "authorizations")}


COMMANDS = {"order": order, "quote": quote, "read": read_quote, "authorize": authorize}
