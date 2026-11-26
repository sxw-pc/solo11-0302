import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from causaldesk.cli import MODULES
from causaldesk.store import Desk, Rejected

DEMO = json.loads((Path(__file__).parents[1] / "causaldesk" / "demo.json").read_text(encoding="utf-8"))


class ConfigurationTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "isolated.sqlite"
        self.assertFalse(self.path.exists())
        self.desk = Desk(self.path, MODULES)
        self.step = 0

    def action(self, op, failure=None, **args):
        self.step += 1
        result = self.desk.submit(dict(id=f"local-{self.step}", op=op, args=args))
        if failure is None:
            self.assertEqual(result["status"], "accepted", result)
            return result["result"]
        self.assertEqual(result, dict(status="rejected", reason=failure))

    def through(self, identity):
        outputs = {}
        for order in DEMO:
            outputs[order["id"]] = self.desk.submit(order)
            if order["id"] == identity:
                return outputs
        self.fail(identity)

    def active(self):
        return {row["id"]: row["live"] for row in self.desk.inspect("rollout")["clients"]}

    def test_dependency_intersection_backtracks(self):
        output = self.through("impossible")
        self.assertEqual(output["mixed"]["result"]["versions"], {"alerts": 1, "pricing": 1, "codec": 1})
        self.assertEqual(output["current"]["result"]["features"], ["codec-v2"])
        self.assertEqual(output["impossible"]["status"], "rejected")
        self.assertEqual(len(self.desk.inspect("catalog")["snapshots"]), 3)

    def test_cycle_and_missing_dependency_recover_with_alternative(self):
        for name, rev, deps in [("a", 1, {}), ("a", 2, {"b": [1, 1]}), ("b", 1, {"a": [2, 2]})]:
            self.action("catalog.register", key=name, rev=rev, requires=deps, payload={}, features=[])
        roots = {"a": [2, 2]}
        self.action("catalog.seal", "no acyclic dependency-consistent snapshot", name="cycle", roots=roots)
        self.action("catalog.seal", "no acyclic dependency-consistent snapshot", name="absent", roots={"a": [3, 3]})
        choice = self.action("catalog.seal", name="old", roots={"a": [1, 2]})
        self.assertEqual(choice["versions"], {"a": 1})
        self.action("catalog.register", "revision identity already sealed", key="a", rev=1, requires={}, payload=2, features=[])

    def test_wave_capacity_and_cancel_reuse(self):
        self.through("cinder")
        self.action("rollout.open", wave="one", cohort="billing", targets=["current", "stable"], capacity=1)
        self.assertEqual(self.action("rollout.offer", wave="one", client="atlas")["target"], "current")
        self.action("rollout.offer", "wave capacity exhausted", wave="one", client="cinder")
        self.action("rollout.cancel", wave="one", client="atlas")
        result = self.action("rollout.offer", wave="one", client="cinder")
        self.assertEqual(result["target"], "stable")
        self.action("rollout.close", wave="one")
        self.action("rollout.ack", "offer is not outstanding", wave="one", client="cinder", checksum=result["checksum"])

    def test_profile_and_checksum_fence(self):
        self.through("stable-offer-atlas")
        ticket = self.desk.inspect("rollout")["offers"][0]
        snapshot = next(row for row in self.desk.inspect("catalog")["snapshots"] if row["name"] == "stable")
        self.action("rollout.ack", "snapshot receipt checksum mismatch", wave="stable", client="atlas", checksum="wrong")
        self.action("rollout.enroll", client="atlas", cohort="billing", features=["codec-v2", "accent"], expected_profile=1)
        self.action("rollout.ack", "offer fence stale", wave="stable", client="atlas", checksum=snapshot["checksum"])
        self.assertEqual(ticket["generation"], 0)
        self.assertIsNone(self.active()["atlas"])
        self.action("rollout.open", wave="live", cohort="billing", targets=["current"], capacity=1)
        offered = self.action("rollout.offer", wave="live", client="atlas")
        self.action("rollout.ack", wave="live", client="atlas", checksum=offered["checksum"])
        self.action("rollout.enroll", "cannot remove live snapshot capability", client="atlas", cohort="billing",
                    features=[], expected_profile=2)

    def test_two_authorities_change_pinned_cohort_result(self):
        outputs = self.through("strict-apply")
        self.assertEqual(outputs["strict-apply"]["reason"], "rollback_blocked")
        self.assertEqual(self.active(), {"atlas": "current", "boreal": "current", "cinder": "stable"})
        self.action("rollback.mandate", "signer role lacks this rollback authority", id="unauthorized", cohort="billing",
                    contract="incident-containment", principal="release-desk", role="release_controller", deadline=15)
        split = self.action("rollback.plan", plan="other", mandate="contain", target="stable", now=3)
        self.assertEqual(split["hold"]["boreal"]["reason"], "pinned codec@2")
        result = self.action("rollback.apply", plan="other", fence=split["fence"], now=4)
        self.assertEqual(result["action"], "rollback_split")
        self.assertEqual(self.active(), {"atlas": "stable", "boreal": "current", "cinder": "stable"})

    def test_retired_dependency_blocks_offer_and_rollback(self):
        self.through("contain")
        old = self.action("rollback.plan", plan="before-retire", mandate="contain", target="stable", now=1)
        stable = next(row for row in self.desk.inspect("catalog")["snapshots"] if row["name"] == "stable")
        affected = self.action("catalog.retire", key="codec", rev=1)
        self.assertEqual(affected["affected_snapshots"], ["mixed", "stable"])
        self.action("rollout.ack", "retired revision: codec", wave="inflight", client="atlas", checksum=stable["checksum"])
        self.action("rollback.apply", "rollback target contains retired revisions", plan="before-retire", fence=old["fence"], now=2)
        self.assertEqual(self.active()["atlas"], "current")
        self.action("catalog.register", key="codec", rev=3, payload={}, requires={}, features=["codec-v2"])
        self.action("catalog.register", key="pricing", rev=3, payload={}, requires={"codec": [3, 3]}, features=[])
        self.action("catalog.seal", name="repair", roots={"pricing": [3, 3]})
        repair = self.action("rollback.plan", plan="repair", mandate="contain", target="repair", now=3)
        self.assertEqual(repair["action"], "rollback_blocked")
        self.assertFalse(repair["hold"]["cinder"]["safe"])

    def test_unpin_and_reopen_repair_only_with_new_plan(self):
        outputs = self.through("old-plan-retry")
        self.assertEqual(outputs["inflight-old-ack"]["reason"], "offer is not outstanding")
        self.assertEqual(outputs["old-plan-retry"]["reason"], "rollback basis changed")
        self.desk = Desk(self.path, MODULES)
        fix = self.action("rollback.plan", plan="fix", mandate="coherence", target="stable", now=5)
        self.action("rollback.apply", "mandate expired", plan="fix", fence=fix["fence"], now=20)
        self.action("rollback.apply", plan="fix", fence=fix["fence"], now=6)
        self.assertEqual(set(self.active().values()), {"stable"})
        self.assertTrue(self.desk.audit()["verified"])

    def test_concurrent_activation_and_conflicting_receipt(self):
        outputs = self.through("stable-offer-atlas")
        checksum = outputs["stable-offer-atlas"]["result"]["checksum"]
        command = dict(id="racing", op="rollout.ack", args=dict(wave="stable", client="atlas", checksum=checksum))
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(self.desk.submit, [command, command])
        self.assertEqual(first, second)
        self.assertEqual(first["result"]["generation"], 1)
        with self.assertRaisesRegex(Rejected, "already bound"):
            self.desk.submit({**command, "args": {**command["args"], "checksum": "changed"}})
        self.assertEqual(self.desk.audit()["decisions"], len(outputs) + 1)

    def test_failed_second_reversal_leaves_no_partial_activation(self):
        self.through("contain")
        self.action("rollout.pin", client="boreal", key="codec", rev=None, expected_profile=2)
        prepared = self.action("rollback.plan", plan="repair", mandate="coherence", target="stable", now=5)
        command = dict(id="recoverable", op="rollback.apply", args=dict(plan="repair", fence=prepared["fence"], now=6))
        before = self.desk.snapshot()
        with closing(self.desk.connect()) as db:
            db.execute("""CREATE TRIGGER test_write_failure BEFORE INSERT ON reversals
                       WHEN NEW.client='boreal' BEGIN SELECT RAISE(ABORT,'forced write failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced write failure"):
            self.desk.submit(command)
        self.assertEqual(self.desk.snapshot(), before)
        with closing(self.desk.connect()) as db:
            db.execute("DROP TRIGGER test_write_failure")
        self.desk = Desk(self.path, MODULES)
        self.assertEqual(self.desk.submit(command)["result"]["action"], "rollback_complete")
        self.assertEqual(set(self.active().values()), {"stable"})
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
