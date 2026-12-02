"""Incident rollback cohorts, independently authorized contracts and atomic apply."""
import json
from . import catalog, rollout
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "rollback"
SCHEMA = """
CREATE TABLE IF NOT EXISTS mandates(
    id TEXT PRIMARY KEY, cohort TEXT NOT NULL, contract TEXT NOT NULL,
    principal TEXT NOT NULL, role TEXT NOT NULL, deadline INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS plans(
    id TEXT PRIMARY KEY, mandate TEXT NOT NULL REFERENCES mandates(id),
    target TEXT NOT NULL REFERENCES snapshots(name), fence TEXT NOT NULL, evaluation TEXT NOT NULL,
    status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reversals(
    plan TEXT NOT NULL REFERENCES plans(id), client TEXT NOT NULL REFERENCES clients(id),
    source TEXT, target TEXT NOT NULL REFERENCES snapshots(name), generation INTEGER NOT NULL,
    PRIMARY KEY(plan,client));
"""
ROLES = {"cohort-coherence": "release_controller", "incident-containment": "incident_commander"}


def mandate(db, args):
    keys(args, ("id", "cohort", "contract", "principal", "role", "deadline"))
    identity, cohort, contract = (token(args[key]) for key in ("id", "cohort", "contract"))
    who, role, deadline = token(args["principal"]), token(args["role"]), integer(args["deadline"], 1)
    require(ROLES.get(contract) == role, "signer role lacks this rollback authority")
    require(not db.execute("SELECT 1 FROM mandates WHERE id=?", (identity,)).fetchone(), "mandate already issued")
    db.execute("INSERT INTO mandates VALUES (?,?,?,?,?,?)", (identity, cohort, contract, who, role, deadline))
    return {"mandate": identity, "contract": contract, "cohort": cohort}


def evaluate(db, authorization, target):
    target_snapshot = catalog.snapshot(db, target)
    require(not catalog.invalid_revisions(db, target_snapshot), "rollback target contains retired revisions")
    members = rows(db, "SELECT * FROM clients WHERE cohort=? AND live IS NOT NULL ORDER BY id", (authorization["cohort"],))
    require(bool(members), "cohort has no active clients")
    move, hold = {}, {}
    for member in members:
        if member["live"] == target:
            continue
        if reason := rollout.conflict(db, member, target_snapshot):
            current = catalog.snapshot(db, member["live"])
            # Rollback stays strict: a live snapshot carrying a retired revision is not a safe hold.
            unsafe = bool(catalog.invalid_revisions(db, current)) or bool(
                rollout.conflict(db, member, current))
            hold[member["id"]] = {"reason": reason, "current": member["live"], "safe": not unsafe}
        else:
            move[member["id"]] = member["live"]
    if not move and not hold:
        action = "already_converged"
    elif hold and (authorization["contract"] == "cohort-coherence" or any(not entry["safe"] for entry in hold.values())):
        action = "rollback_blocked"
    elif move:
        action = "rollback_split" if hold else "rollback_complete"
    else:
        action = "rollback_blocked"
    fence = digest([target_snapshot["checksum"], members, move, hold])
    return fence, {"action": action, "move": move, "hold": hold}


def intent(db, args):
    keys(args, ("plan", "mandate", "target", "now"))
    identity, mandate_id, target = (token(args[field]) for field in ("plan", "mandate", "target"))
    require(not db.execute("SELECT 1 FROM plans WHERE id=?", (identity,)).fetchone(), "rollback plan already recorded")
    authorization = one(db, "SELECT * FROM mandates WHERE id=?", (mandate_id,))
    require(integer(args["now"]) < authorization["deadline"], "mandate expired")
    fence, evaluation = evaluate(db, authorization, target)
    db.execute("INSERT INTO plans VALUES (?,?,?,?,?,'prepared')", (identity, mandate_id, target, fence, encode(evaluation)))
    return {"plan": identity, "fence": fence, **evaluation}


def apply(db, args):
    keys(args, ("plan", "fence", "now"))
    identity = token(args["plan"])
    plan = one(db, "SELECT * FROM plans WHERE id=?", (identity,))
    require(plan["status"] == "prepared" and args["fence"] == plan["fence"], "rollback plan fence mismatch")
    authorization = one(db, "SELECT * FROM mandates WHERE id=?", (plan["mandate"],))
    require(integer(args["now"]) < authorization["deadline"], "mandate expired")
    fence, evaluation = evaluate(db, authorization, plan["target"])
    require(fence == plan["fence"], "rollback basis changed")
    require(evaluation["action"] in {"rollback_complete", "rollback_split"}, evaluation["action"])
    for client_id, source in evaluation["move"].items():
        member = rollout.client(db, client_id)
        generation = rollout.move(db, member, plan["target"])
        db.execute("INSERT INTO reversals VALUES (?,?,?,?,?)", (identity, client_id, source, plan["target"], generation))
    db.execute("UPDATE plans SET status='applied' WHERE id=?", (identity,))
    return {"plan": identity, "target": plan["target"], **evaluation}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("mandates", "id"), ("plans", "id"), ("reversals", "plan,client"))}


COMMANDS = {"mandate": mandate, "plan": intent, "apply": apply}
