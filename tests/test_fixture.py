import unittest

from causaldesk.cli import MODULES
from causaldesk.store import Desk

import test_configuration as existing


class FixtureTest(unittest.TestCase):
    setUp = existing.ConfigurationTest.setUp
    action = existing.ConfigurationTest.action
    through = existing.ConfigurationTest.through

    def face(self, version, direction, origin):
        if not self.desk.inspect("rollout")["clients"]:
            self.action("rollout.enroll", client="atlas", cohort="billing",
                        features=[], expected_profile=0)
        name = f"head-{version}"
        self.action("catalog.register", key="head", rev=version, requires={},
                    payload={"direction": direction, "origin": origin}, features=[])
        self.action("catalog.seal", name=name, roots={"head": [version, version]})
        self.action("rollout.open", wave=name, cohort="billing", targets=[name], capacity=1)
        offered = self.action("rollout.offer", wave=name, client="atlas")
        self.action("rollout.ack", wave=name, client="atlas", checksum=offered["checksum"])

    def table(self):
        return {row["id"]: row["slot"] for row in self.desk.inspect("fixture")["specimens"]}

    def loaded(self):
        for i, specimen in enumerate("ABC"):
            self.action("fixture.load", specimen=specimen, slot=i, value=i + 10)

    def sheet(self, **targets):
        return self.action("fixture.open_sheet", inspection="night", collection="history",
                           client="atlas", head="head-2", targets=targets or {"A": 0, "B": 1, "C": 2})

    def mandate(self, contract, transitions=(), identity="bench"):
        return self.action("fixture.authorize", mandate=identity, contract=contract,
                           transitions=list(transitions))

    def relocate(self, specimen, source, destination, identity="bench"):
        return self.action("fixture.move", mandate=identity, specimen=specimen,
                           source=source, destination=destination)

    def probe(self):
        """Enroll a second bench on the current live head to observe addresses."""
        clients = self.desk.inspect("rollout")["clients"]
        live = next(row["live"] for row in clients if row["id"] == "atlas")
        self.action("rollout.enroll", client="probe", cohort="billing", features=[], expected_profile=0)
        self.action("rollout.open", wave=f"probe-{live}", cohort="billing", targets=[live], capacity=1)
        offered = self.action("rollout.offer", wave=f"probe-{live}", client="probe")
        self.action("rollout.ack", wave=f"probe-{live}", client="probe", checksum=offered["checksum"])

    def test_same_numeric_address_reads_different_real_specimen_after_flip(self):
        self.through("stable-ack-cinder")
        self.face(1, 1, 0)
        for i, specimen in enumerate("ABC"):
            self.action("fixture.load", specimen=specimen, slot=i, value=i+10)
        before = self.action("fixture.sample", read="before", client="atlas", address=0)
        self.assertEqual((before["slot"], before["specimen"], before["value"]), (0, "A", 10))
        self.face(2, -1, 2)
        after = self.action("fixture.sample", read="after", client="atlas", address=0)
        self.assertEqual((after["slot"], after["specimen"], after["value"]), (2, "C", 12))
        self.mandate("stopped-bench", [{"specimen": "C", "source": 2, "destination": 3},
                                       {"specimen": "A", "source": 0, "destination": 2},
                                       {"specimen": "C", "source": 3, "destination": 0}])
        self.relocate("C", 2, 3)
        self.relocate("A", 0, 2)
        self.relocate("C", 3, 0)
        applied = self.action("fixture.sample", read="applied", client="atlas", address=0)
        self.assertEqual((applied["slot"], applied["specimen"], applied["value"]), (2, "A", 10))
        self.assertEqual(self.action("fixture.read", read="before"), before)
        self.assertTrue(self.desk.audit()["verified"])

    def test_original_a_receipt_survives_and_alias_never_satisfies_pending_c(self):
        self.face(1, 1, 0)
        self.loaded()
        self.action("fixture.sample", read="original-a", client="atlas", address=0)
        self.face(2, -1, 2)
        alias = self.action("fixture.sample", read="alias", client="atlas", address=2)
        self.assertEqual((alias["slot"], alias["specimen"], alias["value"]), (0, "A", 10))
        self.sheet()
        view = self.action("fixture.resume", inspection="night")
        self.assertEqual([target["specimen"] for target in view["completed"]], ["A"])
        self.assertEqual([target["specimen"] for target in view["pending"]], ["B", "C"])
        pending = next(target for target in view["pending"] if target["specimen"] == "C")
        self.assertEqual(pending["literal"], {"address": 2, "slot": 0, "reaches": "A"})
        # The alias read of A on address 2 leaves C outstanding; the sheet still owes C.
        self.mandate("retained-bench")
        signed = self.action("fixture.handover", inspection="night", handover="h1", mandate="bench")
        self.assertEqual([(entry["specimen"], entry["value"]) for entry in signed["entries"]],
                         [("B", 11), ("C", 12)])
        receipts = self.action("fixture.execute", handover="h1", run="acceptance")
        self.assertEqual([(row["specimen"], row["value"]) for row in receipts], [("B", 11), ("C", 12)])

    def test_retained_bench_adapts_whole_sheet_without_moving_table(self):
        self.face(1, 1, 0)
        self.loaded()
        self.action("fixture.sample", read="original-a", client="atlas", address=0)
        self.face(2, -1, 2)
        self.sheet()
        self.mandate("retained-bench")
        before = self.table()
        signed = self.action("fixture.handover", inspection="night", handover="adapted", mandate="bench")
        self.assertEqual(self.table(), before)
        self.assertEqual(signed["form"], "adapted")
        self.assertTrue(signed["adapter_required"])
        self.assertFalse(signed["permits_native_addresses"])
        self.assertEqual(signed["map"]["original_addresses"], [1, 2])
        self.assertEqual(signed["map"]["sheet_addresses"], [1, 0])
        self.assertEqual(signed["map"]["sheet_addresses"],
                         [-1 * (address - 2) for address in signed["map"]["original_addresses"]])
        self.assertEqual([(entry["specimen"], entry["address"], entry["slot"], entry["value"])
                          for entry in signed["entries"]],
                         [("B", 1, 1, 11), ("C", 0, 2, 12)])
        receipt = self.action("fixture.execute", handover="adapted", run="acceptance")
        self.assertEqual([(row["specimen"], row["value"], row["slot"]) for row in receipt],
                         [("B", 11, 1), ("C", 12, 2)])
        # The same adapter sheet stays reusable: the next shift acquires C again with it.
        again = self.action("fixture.execute", handover="adapted", run="next-shift")
        self.assertEqual((again[1]["specimen"], again[1]["value"]), ("C", 12))
        # A controller without the map sending literal address 2 still reaches A, not C.
        unadapted = self.action("fixture.sample", read="unadapted", client="atlas", address=2)
        self.assertEqual((unadapted["slot"], unadapted["specimen"]), (0, "A"))
        stored = self.action("fixture.sheet", handover="adapted")
        self.assertEqual(stored["checksum"], signed["checksum"])
        self.assertFalse(stored["sheet"]["permits_native_addresses"])
        self.action("fixture.handover", "inspection is not pending",
                    inspection="night", handover="second", mandate="bench")
        self.assertTrue(self.desk.audit()["verified"])

    def test_stopped_bench_rearranges_then_ships_verbatim_addresses(self):
        self.face(1, 1, 0)
        self.loaded()
        self.action("fixture.sample", read="original-a", client="atlas", address=0)
        self.face(2, -1, 2)
        self.sheet()
        self.mandate("stopped-bench", [{"specimen": "C", "source": 2, "destination": 3},
                                       {"specimen": "A", "source": 0, "destination": 2},
                                       {"specimen": "C", "source": 3, "destination": 0}])
        self.relocate("C", 2, 3)
        self.relocate("A", 0, 2)
        self.relocate("C", 3, 0)
        self.assertEqual(self.table(), {"A": 2, "B": 1, "C": 0})
        signed = self.action("fixture.handover", inspection="night", handover="native", mandate="bench")
        self.assertEqual(signed["form"], "native")
        self.assertFalse(signed["adapter_required"])
        self.assertTrue(signed["permits_native_addresses"])
        self.assertEqual(signed["map"]["sheet_addresses"], [1, 2])
        self.assertEqual([(entry["original_address"], entry["address"], entry["value"])
                          for entry in signed["entries"]], [(1, 1, 11), (2, 2, 12)])
        receipt = self.action("fixture.execute", handover="native", run="shift")
        self.assertEqual([(row["specimen"], row["value"], row["address"]) for row in receipt],
                         [("B", 11, 1), ("C", 12, 2)])
        # A successor repeating original address 2 on the offline controller reaches real C (slot 0).
        follow = self.action("fixture.sample", read="followup-c", client="atlas", address=2)
        self.assertEqual((follow["slot"], follow["specimen"], follow["value"]), (0, "C", 12))
        self.assertTrue(self.desk.audit()["verified"])

    def test_staging_blocks_every_sheet_until_c_returns_to_sampleable_slot(self):
        self.face(1, 1, 0)
        self.loaded()
        self.action("fixture.sample", read="original-a", client="atlas", address=0)
        self.face(2, -1, 2)
        self.mandate("stopped-bench", [{"specimen": "C", "source": 2, "destination": 3},
                                       {"specimen": "A", "source": 0, "destination": 2},
                                       {"specimen": "C", "source": 3, "destination": 0}])
        self.mandate("retained-bench", identity="retain")
        self.relocate("C", 2, 3)
        self.sheet()
        # Night shift stops and reopens the desk after that move.
        self.desk = Desk(self.path, MODULES)
        view = self.action("fixture.resume", inspection="night")
        self.assertEqual(view["staging"], [{"id": "C", "slot": 3, "value": 12}])
        self.assertEqual([target["specimen"] for target in view["completed"]], ["A"])
        self.action("fixture.handover", "target C is in staging slot 3",
                    inspection="night", handover="early-native", mandate="bench")
        self.action("fixture.handover", "target C is in staging slot 3",
                    inspection="night", handover="early-adapted", mandate="retain")
        # Continuation keeps the A receipt and the move that already took place.
        self.assertEqual(self.action("fixture.read", read="original-a")["value"], 10)
        self.assertEqual(self.table()["C"], 3)
        self.relocate("A", 0, 2)
        self.relocate("C", 3, 0)
        native = self.action("fixture.handover", inspection="night", handover="resumed", mandate="bench")
        self.assertEqual([(entry["specimen"], entry["address"]) for entry in native["entries"]],
                         [("B", 1), ("C", 2)])
        self.assertEqual(self.action("fixture.read", read="original-a")["value"], 10)
        self.assertTrue(self.desk.audit()["verified"])

    def test_moves_need_authority_and_only_land_on_empty_slots(self):
        self.face(1, 1, 0)
        self.loaded()
        self.face(2, -1, 2)
        self.mandate("retained-bench", identity="retain")
        self.action("fixture.move", "retained bench does not authorize moves",
                    mandate="retain", specimen="A", source=0, destination=2)
        self.mandate("stopped-bench", [{"specimen": "C", "source": 2, "destination": 3},
                                       {"specimen": "A", "source": 0, "destination": 2}])
        self.action("fixture.move", "directed transition not authorized",
                    mandate="bench", specimen="B", source=1, destination=3)
        self.action("fixture.move", "slot occupied",
                    mandate="bench", specimen="A", source=0, destination=2)
        # A now legitimately sits in slot 2; C cannot claim the source that its move names.
        self.mandate("stopped-bench", [{"specimen": "C", "source": 1, "destination": 3}], identity="late")
        self.action("fixture.move", "specimen not at expected source",
                    mandate="late", specimen="C", source=1, destination=3)

    def test_b_only_or_c_only_is_not_enough_to_sign_whole_sheet(self):
        self.face(1, 1, 0)
        self.loaded()
        self.action("fixture.sample", read="original-a", client="atlas", address=0)
        self.face(2, -1, 2)
        # A to staging, B to slot 0, C untouched in slot 2; neither B nor C read yet.
        self.mandate("stopped-bench", [{"specimen": "A", "source": 0, "destination": 3},
                                       {"specimen": "B", "source": 1, "destination": 0}],
                     identity="pad")
        self.mandate("retained-bench", identity="retain")
        self.relocate("A", 0, 3, identity="pad")
        self.relocate("B", 1, 0, identity="pad")
        self.assertEqual(self.table(), {"A": 3, "B": 0, "C": 2})
        self.sheet()
        view = self.action("fixture.resume", inspection="night")
        self.assertEqual([target["specimen"] for target in view["pending"]], ["B", "C"])
        self.assertEqual({target["specimen"]: target["literal"]["reaches"] for target in view["pending"]},
                         {"B": None, "C": "B"})
        # Each form needs a specimen under an occupied/wrong slot: both are refused.
        self.action("fixture.handover", "read sheet not executable: B is not at slot 1",
                    inspection="night", handover="partial", mandate="retain")
        self.action("fixture.handover", "read sheet not executable: B is not at slot 1",
                    inspection="night", handover="partial", mandate="pad")
        self.assertFalse(self.desk.inspect("fixture")["handovers"])
        # A further shift licence moves C next to B.  Individually both are now readable
        # (B through address 2, C through address 1), but no single distance-preserving
        # map covers both at once, so the sheet stays pending instead of being signed.
        self.mandate("stopped-bench", [{"specimen": "C", "source": 2, "destination": 1}], identity="later")
        self.relocate("C", 2, 1, identity="later")
        self.assertEqual(self.table(), {"A": 3, "B": 0, "C": 1})
        self.probe()
        self.assertEqual(self.action("fixture.sample", read="b-only", client="probe", address=2)["specimen"], "B")
        self.assertEqual(self.action("fixture.sample", read="c-only", client="probe", address=1)["specimen"], "C")
        self.action("fixture.handover", "read sheet not executable: B is not at slot 1",
                    inspection="night", handover="half-adapted", mandate="retain")
        self.action("fixture.handover", "read sheet not executable: B is not at slot 1",
                    inspection="night", handover="half-native", mandate="pad")
        self.assertFalse(self.desk.inspect("fixture")["handovers"])
        view = self.action("fixture.resume", inspection="night")
        self.assertEqual([target["specimen"] for target in view["pending"]], ["B", "C"])
        self.assertTrue(self.desk.audit()["verified"])

    def test_sheet_requires_the_designated_targets_and_reversed_head(self):
        self.face(1, 1, 0)
        self.loaded()
        self.action("fixture.sample", read="original-a", client="atlas", address=0)
        self.face(2, -1, 2)
        self.action("fixture.open_sheet", "addresses must be exactly 0, 1 and 2", inspection="night",
                    collection="history", client="atlas", head="head-2",
                    targets={"A": 0, "B": 1, "C": 1})
        self.action("fixture.open_sheet", "expected three designated specimens", inspection="night",
                    collection="history", client="atlas", head="head-2", targets={"A": 0, "B": 1})
        self.action("fixture.open_sheet", "new head is not inverted", inspection="night",
                    collection="history", client="atlas", head="head-1",
                    targets={"A": 0, "B": 1, "C": 2})
        self.sheet()
        self.action("fixture.handover", "unknown or unavailable record",
                    inspection="night", handover="guess", mandate="manager-override")


if __name__ == "__main__":
    unittest.main()
