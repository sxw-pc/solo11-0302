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


class DeskTest(unittest.TestCase):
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

class ConfigurationTest(DeskTest):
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


class ReadmissionTest(DeskTest):
    def seed_codec_catalog(self):
        for name, rev, requires, features in [
            ("codec", 1, {}, []),
            ("codec", 2, {}, ["codec-v2"]),
            ("pricing", 1, {"codec": [1, 1]}, []),
            ("pricing", 2, {"codec": [2, 2]}, []),
            ("alerts", 1, {"codec": [1, 1]}, []),
        ]:
            self.action("catalog.register", key=name, rev=rev, requires=requires,
                        payload={"schema": f"{name}-{rev}"}, features=features)
        stable = self.action("catalog.seal", name="stable", roots={"pricing": [1, 1]})
        mixed = self.action("catalog.seal", name="mixed",
                            roots={"pricing": [1, 1], "alerts": [1, 1]})
        modern = self.action("catalog.seal", name="modern", roots={"pricing": [2, 2]})
        self.assertEqual(stable["versions"], {"codec": 1, "pricing": 1})
        self.assertEqual(mixed["versions"], {"alerts": 1, "codec": 1, "pricing": 1})
        self.assertEqual(modern["versions"], {"codec": 2, "pricing": 2})
        return stable, mixed

    def admit(self, identity, snapshot, cohort="billing", role="incident_commander",
              principal="incident-desk", now=8, expiry=10, key="codec", rev=1):
        return self.action("catalog.admit", id=identity, key=key, rev=rev, snapshot=snapshot,
                           cohort=cohort, principal=principal, role=role, now=now, expiry=expiry)

    def offer(self, wave, client, now=None):
        args = dict(wave=wave, client=client)
        if now is not None:
            args["now"] = now
        return self.action("rollout.offer", **args)

    def ack(self, wave, client, checksum, now=None):
        args = dict(wave=wave, client=client, checksum=checksum)
        if now is not None:
            args["now"] = now
        return self.action("rollout.ack", **args)

    def command(self, identity, op, **args):
        return self.desk.submit(dict(id=identity, op=op, args=args))

    def reject_contains(self, fragment, op, **args):
        self.step += 1
        result = self.desk.submit(dict(id=f"local-{self.step}", op=op, args=args))
        self.assertEqual(result["status"], "rejected", result)
        self.assertIn(fragment, result["reason"])

    def test_evidence_scoped_readmission_then_expiry_and_replay(self):
        stable, mixed = self.seed_codec_catalog()
        stable_checksum, mixed_checksum = stable["checksum"], mixed["checksum"]
        for client in ("atlas", "boreal"):
            self.action("rollout.enroll", client=client, cohort="billing", features=[], expected_profile=0)
        self.action("rollout.enroll", client="nomad", cohort="support", features=[], expected_profile=0)

        # Keep both sealed summaries: they must never change through retirement or admission.
        self.action("rollout.open", wave="pre-wave", cohort="billing", targets=["stable"], capacity=3)
        old_ticket = self.offer("pre-wave", "atlas")
        self.assertEqual(old_ticket["admission"], None)

        retire = self.action("catalog.retire", key="codec", rev=1)
        self.assertEqual(retire["affected_snapshots"], ["mixed", "stable"])
        catalog_state = self.desk.inspect("catalog")
        self.assertEqual(next(row for row in catalog_state["snapshots"] if row["name"] == "stable")["checksum"],
                         stable_checksum)
        self.assertEqual(next(row for row in catalog_state["snapshots"] if row["name"] == "mixed")["checksum"],
                         mixed_checksum)

        # Without a logical tick, retirement still hard-blocks invoice and confirmation.
        self.reject_contains("retired revision: codec", "rollout.offer", wave="pre-wave", client="boreal")
        self.action("rollout.ack", "retired revision: codec", wave="pre-wave", client="atlas",
                    checksum=stable_checksum)

        # Authority and evidence binding checks before any license exists.
        self.action("catalog.admit", "signer role lacks readmission authority",
                    id="wrong-role", key="codec", rev=1, snapshot="stable", cohort="billing",
                    principal="release-desk", role="release_controller", now=8, expiry=10)
        self.action("catalog.admit", "snapshot does not contain the retired revision",
                    id="wrong-manifest", key="codec", rev=1, snapshot="modern", cohort="billing",
                    principal="incident-desk", role="incident_commander", now=8, expiry=10)
        self.action("catalog.admit", "cohort has no served clients for incident evidence",
                    id="empty-cohort", key="codec", rev=1, snapshot="stable", cohort="ghost",
                    principal="incident-desk", role="incident_commander", now=8, expiry=10)
        self.action("catalog.admit", "incident license requires an expiry tick",
                    id="no-expiry", key="codec", rev=1, snapshot="stable", cohort="billing",
                    principal="incident-desk", role="incident_commander", now=8, expiry=None)

        # Incident review confirms only stable-in-billing at tick 8, expiring at tick 10.
        license_row = self.admit("stable-billing-8", "stable")
        self.assertEqual(license_row["scope"], "incident")
        self.assertEqual(license_row["expiry"], 10)
        self.assertEqual(license_row["checksum"], stable_checksum)
        self.action("catalog.admit", "admission already recorded",
                    id="stable-billing-8", key="codec", rev=1, snapshot="stable", cohort="billing",
                    principal="incident-desk", role="incident_commander", now=8, expiry=10)

        # An expiring license is inert without the submitted logical tick at either decision point.
        self.reject_contains("readmission decision requires a logical tick",
                             "rollout.offer", wave="pre-wave", client="boreal")
        self.action("rollout.ack", "readmission decision requires a logical tick",
                    wave="pre-wave", client="atlas", checksum=stable_checksum)

        # Same retired codec, but the mixed combination has no evidence of its own.
        self.action("rollout.open", wave="mixed-wave", cohort="billing", targets=["mixed"], capacity=2)
        self.reject_contains("retired revision: codec", "rollout.offer", wave="mixed-wave", client="atlas", now=8)

        # A support-cohort wave cannot ride on the billing-scoped license.
        self.action("rollout.open", wave="support-wave", cohort="support", targets=["stable"], capacity=2)
        self.reject_contains("retired revision: codec", "rollout.offer", wave="support-wave", client="nomad", now=8)

        # Billing can re-invoice stable with fresh tickets; the pre-retirement ticket stays dead.
        self.action("rollout.open", wave="re-wave", cohort="billing", targets=["stable"], capacity=3)
        ticket_a = self.offer("re-wave", "atlas", now=8)
        ticket_b = self.offer("re-wave", "boreal", now=9)
        self.assertIsNotNone(ticket_a["admission"])
        self.assertEqual(ticket_a["admission"], ticket_b["admission"])
        # The pre-retirement ticket stays dead even after evidence is on file.
        self.action("rollout.ack", "offer admission fence stale", wave="pre-wave", client="atlas",
                    checksum=stable_checksum, now=8)

        # First client confirms under the still-valid temporary admission at tick 9.
        ack_one = self.ack("re-wave", "atlas", stable_checksum, now=9)
        self.assertEqual(ack_one["generation"], 1)
        ack_receipt = dict(id=f"local-{self.step}", op="rollout.ack",
                           args=dict(wave="re-wave", client="atlas",
                                     checksum=stable_checksum, now=9))

        # At tick 10 the incident license has expired: the second fresh ticket must be refused.
        self.assertEqual(self.command("local-expired", "rollout.ack", wave="re-wave", client="boreal",
                                      checksum=stable_checksum, now=10),
                         dict(status="rejected", reason="readmission evidence expired: codec"))
        # A new invoice at tick 10 is refused under the same expired license.
        self.action("rollout.open", wave="late-wave", cohort="billing", targets=["stable"], capacity=2)
        self.reject_contains("readmission evidence expired: codec", "rollout.offer",
                             wave="late-wave", client="boreal", now=10)

        # Replaying the already-accepted receipt by its original id returns the same generation,
        # even though the license is now expired.
        replay = self.desk.submit(ack_receipt)
        self.assertEqual(replay["status"], "accepted")
        self.assertEqual(replay["result"]["generation"], 1)
        self.assertEqual(self.desk.submit(ack_receipt), replay)

        # Reopen the database: decisions, original summaries and generation all survive.
        self.desk = Desk(self.path, MODULES)
        self.assertEqual(self.active(), {"atlas": "stable", "boreal": None, "nomad": None})
        offers = {row["client"]: row for row in self.desk.inspect("rollout")["offers"]}
        self.assertEqual(offers["atlas"]["status"], "acknowledged")
        self.assertEqual(offers["boreal"]["status"], "offered")
        # The unacknowledged ticket carries the basis it was issued on; expiry is enforced at ack.
        self.assertIsNotNone(offers["boreal"]["admission"])
        self.assertEqual(offers["atlas"]["admission"], offers["boreal"]["admission"])
        summaries = {row["name"]: row["checksum"] for row in self.desk.inspect("catalog")["snapshots"]}
        self.assertEqual(summaries["stable"], stable_checksum)
        self.assertEqual(summaries["mixed"], mixed_checksum)
        self.assertTrue(self.desk.audit()["verified"])

        # Catalog review later approves stable for multi-group permanent reuse.
        permanent = self.action("catalog.admit", id="stable-catalog", key="codec", rev=1,
                                snapshot="stable", cohort="support", principal="catalog-board",
                                role="catalog_reviewer", now=11, expiry=None)
        self.assertIsNone(permanent["expiry"])
        self.assertEqual(permanent["principal"], "catalog-board")
        # Permanent approval needs no clock tick on either decision; the same stable bytes
        # draw a fresh ticket in the other group and confirm at any later logical moment.
        new_ticket = self.offer("support-wave", "nomad")
        self.assertIsNotNone(new_ticket["admission"])
        self.ack("support-wave", "nomad", stable_checksum, now=100)
        self.assertEqual(self.active()["nomad"], "stable")
        # The billing-scoped incident evidence never gained cross-cohort power.
        self.assertEqual(self.desk.inspect("catalog")["admissions"][0]["cohort"], "billing")
        self.assertTrue(self.desk.audit()["verified"])

    def test_readmission_cannot_cover_unproven_revision_or_combination(self):
        self.seed_codec_catalog()
        self.action("rollout.enroll", client="atlas", cohort="billing", features=[], expected_profile=0)
        self.action("rollout.enroll", client="cinder", cohort="ops", features=[], expected_profile=0)
        # The second combination must be sealed while codec is still resolvable; retirement hides revisions.
        self.action("catalog.register", key="logger", rev=1, payload={"schema": "logger-1"},
                    requires={"codec": [1, 1]}, features=[])
        self.action("catalog.seal", name="logged", roots={"logger": [1, 1]})
        self.action("catalog.retire", key="codec", rev=1)
        self.action("catalog.retire", key="logger", rev=1)

        # Evidence only for codec@1 inside the stable combination.
        self.admit("stable-only", "stable")
        self.action("rollout.open", wave="mixed-wave", cohort="billing", targets=["mixed"], capacity=2)
        self.reject_contains("retired revision: codec", "rollout.offer",
                             wave="mixed-wave", client="atlas", now=9)

        # logger@1 earns evidence inside "logged", but the codec@1 in that same manifest has none:
        # the second retired revision cannot ride on the evidence of the first.
        self.action("catalog.admit", id="logger-evidence", key="logger", rev=1, snapshot="logged",
                    cohort="ops", principal="incident-desk", role="incident_commander", now=8, expiry=10)
        self.action("rollout.open", wave="logged-wave", cohort="ops", targets=["logged"], capacity=2)
        self.reject_contains("retired revision: codec", "rollout.offer",
                             wave="logged-wave", client="cinder", now=9)

        # Admission binds to content: a new revision at the same identity cannot reuse the license.
        self.action("catalog.register", key="codec", rev=3, payload={"schema": "codec-3-rebuilt"},
                    requires={}, features=[])
        self.action("catalog.admit", "revision is not retired; no readmission needed",
                    id="fresh-rev", key="codec", rev=3, snapshot="stable", cohort="billing",
                    principal="incident-desk", role="incident_commander", now=9, expiry=10)

        admissions = self.desk.inspect("catalog")["admissions"]
        self.assertEqual({row["id"] for row in admissions}, {"stable-only", "logger-evidence"})
        for row in admissions:
            self.assertEqual(len(row["fingerprint"]), 64)
            self.assertEqual(row["principal"], "incident-desk")
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
