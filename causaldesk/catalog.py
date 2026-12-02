"""Immutable revisions and dependency-consistent composition."""
from .store import digest, encode, integer, keys, one, require, rows, token
import json

NAME = "catalog"
SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions(
    key TEXT NOT NULL, rev INTEGER NOT NULL, payload TEXT NOT NULL, features TEXT NOT NULL,
    retired INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(key, rev));
CREATE TABLE IF NOT EXISTS edges(
    owner TEXT NOT NULL, rev INTEGER NOT NULL, needed TEXT NOT NULL,
    low INTEGER NOT NULL, high INTEGER NOT NULL, PRIMARY KEY(owner,rev,needed),
    FOREIGN KEY(owner,rev) REFERENCES revisions(key,rev));
CREATE TABLE IF NOT EXISTS snapshots(
    name TEXT PRIMARY KEY, intent TEXT NOT NULL, manifest TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS admissions(
    id TEXT PRIMARY KEY, key TEXT NOT NULL, rev INTEGER NOT NULL, snapshot TEXT NOT NULL,
    checksum TEXT NOT NULL, fingerprint TEXT NOT NULL, cohort TEXT NOT NULL, scope TEXT NOT NULL,
    principal TEXT NOT NULL, issued_at INTEGER NOT NULL, expiry INTEGER,
    FOREIGN KEY(key,rev) REFERENCES revisions(key,rev),
    FOREIGN KEY(snapshot) REFERENCES snapshots(name));
"""

# Incident commanders may only sign short-term licenses scoped to a served cohort.
# Catalog review is permanent approval and is the only path to cross-cohort reuse.
ADMISSION_ROLES = {"incident_commander": "incident", "catalog_reviewer": "catalog"}


def feature_set(value):
    require(isinstance(value, list), "features must be an array")
    features = sorted(token(item) for item in value)
    require(len(set(features)) == len(features), "duplicate feature")
    return features


def bounds(pair):
    require(isinstance(pair, list) and len(pair) == 2, "expected [min,max]")
    low, high = (integer(rev, 1) for rev in pair)
    require(low <= high, "empty revision range")
    return low, high


def ranges(raw):
    require(isinstance(raw, dict), "expected revision range map")
    return {token(key): bounds(pair) for key, pair in raw.items()}


def register(db, args):
    keys(args, ("key", "rev", "payload", "requires", "features"))
    key, rev = token(args["key"]), integer(args["rev"], 1)
    features = feature_set(args["features"])
    requires = ranges(args["requires"])
    require(key not in requires, "self dependency")
    require(not db.execute("SELECT 1 FROM revisions WHERE key=? AND rev=?", (key, rev)).fetchone(),
            "revision identity already sealed")
    db.execute("INSERT INTO revisions(key,rev,payload,features) VALUES (?,?,?,?)",
               (key, rev, encode(args["payload"]), encode(features)))
    db.executemany("INSERT INTO edges VALUES (?,?,?,?,?)",
                   ((key, rev, needed, *pair) for needed, pair in requires.items()))
    return {"key": key, "rev": rev, "dependencies": sorted(requires)}


def retire(db, args):
    keys(args, ("key", "rev"))
    ref = token(args["key"]), integer(args["rev"], 1)
    changed = db.execute("UPDATE revisions SET retired=1 WHERE key=? AND rev=? AND retired=0", ref)
    require(changed.rowcount == 1, "revision unavailable for retirement")
    affected = [row["name"] for row in db.execute("SELECT * FROM snapshots ORDER BY name")
                if json.loads(row["manifest"])["versions"].get(ref[0]) == ref[1]]
    return {"retired": list(ref), "affected_snapshots": affected}


def has_cycle(graph):
    # A completed directed cycle has no causal publication order.
    def visit(key, visiting, done):
        if key in visiting:
            return True
        if key in done:
            return False
        visiting.add(key)
        if any(visit(dep, visiting, done) for dep in graph.get(key, ())):
            return True
        visiting.remove(key)
        done.add(key)
        return False

    done = set()
    return any(visit(key, set(), done) for key in graph)


def resolve(db, roots):
    inventory = {}
    dependencies = {}
    for row in db.execute("SELECT * FROM revisions WHERE retired=0 ORDER BY key,rev DESC"):
        inventory.setdefault(row["key"], []).append(row["rev"])
    for row in db.execute("SELECT * FROM edges ORDER BY needed"):
        dependencies.setdefault((row["owner"], row["rev"]), {})[row["needed"]] = row["low"], row["high"]

    def candidates(key, interval):
        low, high = interval
        return [rev for rev in inventory.get(key, ()) if low <= rev <= high]

    def solve(required, chosen):
        pending = {key: candidates(key, value) for key, value in required.items() if key not in chosen}
        if not pending:
            graph = {key: dependencies.get((key, rev), {}) for key, rev in chosen.items()}
            return None if has_cycle(graph) else chosen
        key = min(pending, key=lambda item: (len(pending[item]), item))
        for rev in pending[key]:
            merged = required.copy()
            for dep, (low, high) in dependencies.get((key, rev), {}).items():
                old_low, old_high = merged.get(dep, (low, high))
                interval = max(low, old_low), min(high, old_high)
                if interval[0] > interval[1] or (dep in chosen and not interval[0] <= chosen[dep] <= interval[1]):
                    break
                merged[dep] = interval
            else:
                solved = solve(merged, {**chosen, key: rev})
                if solved is not None:
                    return solved
        return None

    solved = solve(roots, {})
    require(solved is not None, "no acyclic dependency-consistent snapshot")
    return solved


def seal(db, args):
    keys(args, ("name", "roots"))
    name, roots = token(args["name"]), ranges(args["roots"])
    require(0 < len(roots) <= 75, "expected one to 75 roots")
    require(not db.execute("SELECT 1 FROM snapshots WHERE name=?", (name,)).fetchone(), "snapshot already sealed")
    versions = resolve(db, roots)
    features, revisions = set(), {}
    for key, rev in sorted(versions.items()):
        row = one(db, "SELECT * FROM revisions WHERE key=? AND rev=?", (key, rev))
        scoped = json.loads(row["features"])
        features.update(scoped)
        revisions[key] = {"payload": json.loads(row["payload"]), "features": scoped,
                          "requires": rows(db, "SELECT needed,low,high FROM edges WHERE owner=? AND rev=? ORDER BY needed",
                                           (key, rev))}
    manifest = {"versions": versions, "features": sorted(features), "revisions": revisions}
    checksum = digest(manifest)
    db.execute("INSERT INTO snapshots VALUES (?,?,?,?)", (name, encode(args["roots"]), encode(manifest), checksum))
    return {"snapshot": name, "versions": versions, "checksum": checksum, "features": sorted(features)}


def snapshot(db, name):
    row = one(db, "SELECT * FROM snapshots WHERE name=?", (name,))
    return {"name": name, "checksum": row["checksum"], **json.loads(row["manifest"])}


def invalid_revisions(db, manifest):
    return sorted(key for key, rev in manifest["versions"].items()
                  if one(db, "SELECT retired FROM revisions WHERE key=? AND rev=?", (key, rev))["retired"])


def revision_fingerprint(db, key, rev):
    # Bind evidence to the exact revision bytes embedded in a sealed manifest, rather than the
    # (key, rev) name alone: a claim about one safe combination cannot extend to different content.
    row = one(db, "SELECT payload, features FROM revisions WHERE key=? AND rev=?", (key, rev))
    requires = rows(db, "SELECT needed,low,high FROM edges WHERE owner=? AND rev=? ORDER BY needed", (key, rev))
    return digest({"payload": json.loads(row["payload"]), "features": json.loads(row["features"]),
                   "requires": requires})


def admit(db, args):
    keys(args, ("id", "key", "rev", "snapshot", "cohort", "principal", "role", "now", "expiry"))
    identity, key = token(args["id"]), token(args["key"])
    target, cohort, who, role = (token(args[field]) for field in ("snapshot", "cohort", "principal", "role"))
    rev, now = integer(args["rev"], 1), integer(args["now"])
    require(not db.execute("SELECT 1 FROM admissions WHERE id=?", (identity,)).fetchone(), "admission already recorded")
    scope = ADMISSION_ROLES.get(role)
    require(scope is not None, "signer role lacks readmission authority")
    revision = one(db, "SELECT * FROM revisions WHERE key=? AND rev=?", (key, rev))
    require(revision["retired"], "revision is not retired; no readmission needed")
    sealed = snapshot(db, target)
    require(sealed["versions"].get(key) == rev, "snapshot does not contain the retired revision")
    fingerprint = revision_fingerprint(db, key, rev)
    # The manifest embeds the exact revision content the evidence was reviewed against.
    require(digest(sealed["revisions"][key]) == fingerprint,
            "manifest revision content does not match sealed bytes")
    expiry = args["expiry"]
    if scope == "incident":
        require(expiry is not None, "incident license requires an expiry tick")
        expiry = integer(expiry, 1)
        require(now < expiry, "incident license must outlive its issuance tick")
        # The shared-scope license only covers a cohort that actually has a client in service.
        served = db.execute("SELECT 1 FROM clients WHERE cohort=? LIMIT 1", (cohort,)).fetchone()
        require(served is not None, "cohort has no served clients for incident evidence")
    else:
        require(expiry is None, "catalog approval is permanent; omit expiry")
    db.execute("INSERT INTO admissions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (identity, key, rev, target, sealed["checksum"], fingerprint, cohort, scope,
                who, now, expiry))
    return {"admission": identity, "key": key, "rev": rev, "snapshot": target, "checksum": sealed["checksum"],
            "fingerprint": fingerprint, "cohort": cohort, "scope": scope, "principal": who,
            "issued_at": now, "expiry": expiry}


def admission_decision(db, manifest, cohort, now):
    """Return (basis, reason). basis is None when a retired revision lacks live evidence.

    Each retired revision must be covered by its own evidence row naming this snapshot,
    this cohort and revision content still matching the sealed bytes. A second retired
    revision in the same combination cannot ride on evidence for the first.
    """
    retired = invalid_revisions(db, manifest)
    if not retired:
        return None, None
    if now is not None:
        integer(now)
    basis, expired, missing, needs_tick = [], [], [], False
    for key in retired:
        rev = manifest["versions"][key]
        candidates = rows(db, """SELECT * FROM admissions WHERE key=? AND rev=? AND snapshot=? AND cohort=?
                                  ORDER BY id""", (key, rev, manifest["name"], cohort))
        matching = [row for row in candidates
                    if row["checksum"] == manifest["checksum"]
                    and row["fingerprint"] == revision_fingerprint(db, key, rev)]
        valid = [row for row in matching
                 if row["expiry"] is None or (now is not None and now < row["expiry"])]
        if not valid:
            if now is not None and any(row["expiry"] is not None and now >= row["expiry"] for row in matching):
                expired.append(key)
            elif now is None and matching and all(row["expiry"] is not None for row in matching):
                # Expiring evidence can only be evaluated against the submitted logical tick.
                needs_tick = True
                missing.append(key)
            else:
                missing.append(key)
        else:
            basis.append({"key": key, "rev": rev,
                          "admissions": sorted(row["id"] for row in valid)})
    if missing:
        if needs_tick and not expired:
            return None, "readmission decision requires a logical tick"
        return None, "retired revision: " + ",".join(missing)
    if expired:
        return None, "readmission evidence expired: " + ",".join(expired)
    return digest({"snapshot": manifest["name"], "checksum": manifest["checksum"],
                   "cohort": cohort, "coverage": basis}), None


def inspect(db):
    return {"revisions": rows(db, "SELECT * FROM revisions ORDER BY key,rev"),
            "edges": rows(db, "SELECT * FROM edges ORDER BY owner,rev,needed"),
            "snapshots": [snapshot(db, row[0]) for row in db.execute("SELECT name FROM snapshots ORDER BY name")],
            "admissions": rows(db, "SELECT * FROM admissions ORDER BY id")}


COMMANDS = {"register": register, "retire": retire, "seal": seal, "admit": admit}
