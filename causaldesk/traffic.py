"""Record observed response behavior and explain local endpoint capacity usage."""
import json

from . import routing
from .store import encode, integer, keys, one, require, rows, token

NAME = "traffic"
SCHEMA = """
CREATE TABLE IF NOT EXISTS traffic_runs(id TEXT PRIMARY KEY, request TEXT NOT NULL UNIQUE REFERENCES routing_requests(id),
    endpoint TEXT NOT NULL REFERENCES endpoints(id), start INTEGER NOT NULL, stop INTEGER NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS traffic_spans(run TEXT NOT NULL REFERENCES traffic_runs(id), span TEXT NOT NULL,
    parent TEXT, start INTEGER NOT NULL, stop INTEGER NOT NULL, service TEXT NOT NULL,
    PRIMARY KEY(run,span), FOREIGN KEY(run,parent) REFERENCES traffic_spans(run,span));
CREATE TABLE IF NOT EXISTS traffic_reports(id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES traffic_runs(id), contents TEXT NOT NULL);
"""


def record(db, args):
    keys(args, ("run", "request", "start", "stop", "result"))
    identity = token(args["run"])
    request = routing.read_request(db, {"request": args["request"]})
    require(request["endpoint"] is not None, "routing request has no endpoint")
    start, stop = integer(args["start"]), integer(args["stop"],1)
    require(start < stop, "traffic interval must be positive")
    require(not db.execute("SELECT 1 FROM traffic_runs WHERE id=? OR request=?", (identity,args["request"])).fetchone(),
            "traffic already recorded")
    db.execute("INSERT INTO traffic_runs VALUES (?,?,?,?,?,?)", (identity,args["request"],request["endpoint"],
              start,stop,encode(args["result"])))
    return {"run": identity,"request": args["request"],"endpoint": request["endpoint"],"elapsed": stop-start}


def span(db, args):
    keys(args, ("run","span","parent","start","stop","service"))
    identity, name, service = (token(args[k]) for k in ("run","span","service"))
    run = one(db,"SELECT * FROM traffic_runs WHERE id=?",(identity,))
    parent = None if args["parent"] is None else token(args["parent"])
    scope = run if parent is None else one(db,"SELECT * FROM traffic_spans WHERE run=? AND span=?",(identity,parent))
    start, stop = integer(args["start"]), integer(args["stop"],1)
    require(scope["start"] <= start < stop <= scope["stop"], "span outside parent")
    require(not db.execute("SELECT 1 FROM traffic_spans WHERE run=? AND span=?", (identity,name)).fetchone(), "span already recorded")
    db.execute("INSERT INTO traffic_spans VALUES (?,?,?,?,?,?)",(identity,name,parent,start,stop,service))
    return {"run":identity,"span":name,"elapsed":stop-start}


def report(db, args):
    keys(args, ("report","run"))
    identity, run_id = token(args["report"]), token(args["run"])
    require(not db.execute("SELECT 1 FROM traffic_reports WHERE id=?",(identity,)).fetchone(), "report already recorded")
    run = one(db,"SELECT * FROM traffic_runs WHERE id=?",(run_id,))
    spans = rows(db,"SELECT * FROM traffic_spans WHERE run=? ORDER BY start,span", (run_id,))
    result = {"report":identity,"run":run_id,"endpoint":run["endpoint"],"elapsed":run["stop"]-run["start"],
              "spans":spans,"result":json.loads(run["result"])}
    db.execute("INSERT INTO traffic_reports VALUES (?,?,?)",(identity,run_id,encode(result)))
    return result


def read_report(db, args):
    keys(args, ("report",))
    return json.loads(one(db,"SELECT contents FROM traffic_reports WHERE id=?",(token(args["report"]),))["contents"])


def capacity(db, args):
    keys(args, ("endpoint","at"))
    endpoint, at = token(args["endpoint"]), integer(args["at"])
    machine = one(db,"SELECT capacity FROM endpoints WHERE id=?",(endpoint,))
    count = db.execute("SELECT count(*) FROM traffic_runs WHERE endpoint=? AND start<=? AND stop>?",(endpoint,at,at)).fetchone()[0]
    return {"endpoint":endpoint,"at":at,"used":count,"available":max(0,machine["capacity"]-count)}


def inspect(db):
    return {name:rows(db,f"SELECT * FROM {name} ORDER BY {by}") for name,by in (
        ("traffic_runs","id"),("traffic_spans","run,span"),("traffic_reports","id"))}


COMMANDS = {"record":record,"span":span,"report":report,"read-report":read_report,"capacity":capacity}
