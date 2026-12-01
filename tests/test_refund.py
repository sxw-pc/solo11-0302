import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from causaldesk import refund
from causaldesk.cli import MODULES
from causaldesk.store import Desk, Rejected


class RefundTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cashier = Desk(Path(folder.name) / "cashier.sqlite", MODULES)
        self.drawer = Desk(Path(folder.name) / "drawer.sqlite", MODULES)
        self.seq = 0

    def submit(self, desk, op, failure=None, **args):
        self.seq += 1
        result = desk.submit({"id": f"{op}#{self.seq}", "op": op, "args": args})
        if failure is None:
            self.assertEqual(result["status"], "accepted", result)
            return result["result"]
        self.assertEqual(result, {"status": "rejected", "reason": failure})

    def prepare_sale(self):
        # Cashier: the original order is quoted at 12 cents under the live price.
        self.submit(self.cashier, "catalog.register", key="codec", rev=1, requires={}, features=[],
                    payload={"schema": "codec-1"})
        self.submit(self.cashier, "catalog.register", key="pricing", rev=1, requires={"codec": [1, 1]},
                    features=[], payload={"rates": {"box": 12}})
        self.submit(self.cashier, "catalog.seal", name="priced-12", roots={"pricing": [1, 1]})
        self.submit(self.cashier, "rollout.enroll", client="atlas", cohort="billing", features=[], expected_profile=0)
        self.submit(self.cashier, "rollout.open", wave="wave-12", cohort="billing", targets=["priced-12"], capacity=1)
        offer = self.submit(self.cashier, "rollout.offer", wave="wave-12", client="atlas")
        self.submit(self.cashier, "rollout.ack", wave="wave-12", client="atlas", checksum=offer["checksum"])
        self.submit(self.cashier, "billing.order", order="sale-1", client="atlas", lines={"box": 1})
        quoted = self.submit(self.cashier, "billing.quote", quote="quote-1", order="sale-1")
        self.assertEqual(quoted["payable"], 12)
        # Drawer: the customer pays N7 and N5; the counting post splits N5 into the right cell.
        self.submit(self.drawer, "till.load", serial="N7", cents=7, holder="customer")
        self.submit(self.drawer, "till.load", serial="N5", cents=5, holder="customer")
        self.submit(self.drawer, "till.load", serial="N8", cents=8, holder="reserve")
        self.submit(self.drawer, "till.load", serial="N4", cents=4, holder="reserve")
        self.submit(self.drawer, "till.transfer", packet="collect-1", source="customer",
                    destination="left", serials=["N7", "N5"])
        self.submit(self.drawer, "till.transfer", packet="collect-2", source="left",
                    destination="right", serials=["N5"])
        # Cashier: a new price is activated and a new order is quoted at 14 cents.
        self.submit(self.cashier, "catalog.register", key="pricing", rev=2, requires={"codec": [1, 1]},
                    features=[], payload={"rates": {"box": 14}})
        self.submit(self.cashier, "catalog.seal", name="priced-14", roots={"pricing": [2, 2]})
        self.submit(self.cashier, "rollout.open", wave="wave-14", cohort="billing", targets=["priced-14"], capacity=1)
        offer = self.submit(self.cashier, "rollout.offer", wave="wave-14", client="atlas")
        self.submit(self.cashier, "rollout.ack", wave="wave-14", client="atlas", checksum=offer["checksum"])
        self.submit(self.cashier, "billing.order", order="sale-2", client="atlas", lines={"box": 1})
        quoted = self.submit(self.cashier, "billing.quote", quote="quote-2", order="sale-2")
        self.assertEqual(quoted["payable"], 14)

    def open_refund(self):
        refund.begin(self.cashier, self.drawer, "refund-1", "sale-1", "quote-1", "collect-1")
        refund.grant(self.cashier, "refund-1", "original", "customer-signoff")
        refund.grant(self.cashier, "refund-1", "equivalent", "finance-desk")

    def holders(self):
        return {row["id"]: row["holder"] for row in self.drawer.inspect("till")["notes"]}

    def packets(self):
        return {row["packet"]: row for row in self.drawer.inspect("till")["packets"]}

    def test_original_route_returns_collected_notes_from_their_current_cells(self):
        self.prepare_sale()
        # Quoting the same order again under the new price would give a different refund basis.
        repriced = self.submit(self.cashier, "billing.quote", quote="quote-1-repriced", order="sale-1")
        self.assertEqual(repriced["payable"], 14)
        self.assertEqual(self.submit(self.cashier, "billing.read", quote="quote-1")["payable"], 12)
        # The refund is pinned to the original quote and the real collection packet.
        self.submit(self.cashier, "refund.open", "collection does not match the quoted payment",
                    refund="bad-sum", order="sale-1", quote="quote-1", collection="collect-1",
                    notes=[{"serial": "N7", "cents": 7}])
        self.submit(self.cashier, "refund.open", "quote does not belong to order",
                    refund="bad-quote", order="sale-1", quote="quote-2", collection="collect-1",
                    notes=[{"serial": "N7", "cents": 7}, {"serial": "N5", "cents": 5}])
        self.open_refund()
        state = refund.view(self.cashier, "refund-1")
        self.assertEqual(state["due"], 12)
        self.assertIsNone(state["route"])
        self.assertEqual(set(state["grants"]), {"original", "equivalent"})
        # Executability follows the last real delivery, not the originally recorded cell.
        self.submit(self.drawer, "till.transfer", "note not held at source",
                    packet="stale", source="left", destination="customer", serials=["N5"])
        refund.settle(self.cashier, self.drawer, "refund-1", "original")
        state = refund.view(self.cashier, "refund-1")
        self.assertEqual(state["status"], "closed")
        self.assertEqual(state["delivered"], 12)
        self.assertEqual(state["outstanding"], [])
        self.assertEqual([packet["packet"] for packet in state["deliveries"]], ["refund-1:1", "refund-1:2"])
        returned = sorted(note["serial"] for packet in state["deliveries"] for note in packet["notes"])
        self.assertEqual(returned, ["N5", "N7"])
        # The notes really moved out of the two cells into the customer's hands.
        packets = self.packets()
        self.assertEqual(packets["refund-1:1"]["source"], "right")
        self.assertEqual(packets["refund-1:2"]["source"], "left")
        self.assertEqual(self.holders(), {"N7": "customer", "N5": "customer",
                                          "N8": "reserve", "N4": "reserve"})
        self.assertTrue(self.cashier.audit()["verified"])
        self.assertTrue(self.drawer.audit()["verified"])

    def test_equivalent_route_pays_from_reserve_and_recovers_originals(self):
        self.prepare_sale()
        self.open_refund()
        refund.settle(self.cashier, self.drawer, "refund-1", "equivalent", serials=["N8", "N4"])
        state = refund.view(self.cashier, "refund-1")
        self.assertEqual(state["status"], "closed")
        self.assertEqual(state["delivered"], 12)
        self.assertEqual(state["outstanding"], [])
        # What the customer actually received is queryable on the cashier side.
        received = sorted(note["serial"] for packet in state["deliveries"] for note in packet["notes"])
        self.assertEqual(received, ["N4", "N8"])
        self.assertEqual([packet["packet"] for packet in state["recoveries"]], ["refund-1:2", "refund-1:3"])
        # The final note ownership of the drawer is queryable on the drawer side.
        packets = self.packets()
        self.assertEqual(packets["refund-1:1"]["source"], "reserve")
        self.assertEqual(packets["refund-1:2"]["source"], "right")
        self.assertEqual(packets["refund-1:2"]["destination"], "reserve")
        self.assertEqual(packets["refund-1:3"]["source"], "left")
        self.assertEqual(self.holders(), {"N8": "customer", "N4": "customer",
                                          "N7": "reserve", "N5": "reserve"})
        self.assertTrue(self.cashier.audit()["verified"])
        self.assertTrue(self.drawer.audit()["verified"])

    def test_interrupted_handover_resumes_and_original_note_is_collected_again(self):
        self.prepare_sale()
        self.open_refund()
        # N7 really reaches the customer, then the link breaks before the cashier posting.
        self.submit(self.drawer, "till.transfer", packet="refund-1:1", source="left",
                    destination="customer", serials=["N7"])
        # The customer legitimately pays the 14-cent second order with N7 and another note.
        self.submit(self.drawer, "till.load", serial="M7", cents=7, holder="customer")
        self.submit(self.drawer, "till.transfer", packet="pay-2", source="customer",
                    destination="left", serials=["N7", "M7"])
        # Resuming recognizes the first 7-cent handover and returns only the remaining N5.
        refund.settle(self.cashier, self.drawer, "refund-1", "original")
        state = refund.view(self.cashier, "refund-1")
        self.assertEqual(state["status"], "closed")
        self.assertEqual([(packet["packet"], packet["cents"]) for packet in state["deliveries"]],
                         [("refund-1:1", 7), ("refund-1:2", 5)])
        self.assertNotIn("pay-2", {packet["packet"] for packet in state["deliveries"]})
        packets = self.packets()
        self.assertEqual(packets["refund-1:1"]["notes"], [{"serial": "N7", "cents": 7}])
        self.assertEqual(packets["refund-1:2"]["source"], "right")
        self.assertEqual(packets["pay-2"]["destination"], "left")
        # The second order's own refund does not count the first refund's return packet.
        refund.begin(self.cashier, self.drawer, "refund-2", "sale-2", "quote-2", "pay-2")
        refund.grant(self.cashier, "refund-2", "original", "customer-signoff")
        other = refund.view(self.cashier, "refund-2")
        self.assertEqual((other["due"], other["delivered"], other["deliveries"]), (14, 0, []))
        self.submit(self.cashier, "refund.post", "packet not issued by this refund",
                    refund="refund-2", packet="refund-1:1", route="original", destination="customer",
                    notes=[{"serial": "N7", "cents": 7}])
        # The original note's entitlement follows its real whereabouts: N7 sits in the left cell again.
        self.assertEqual(self.holders()["N7"], "left")
        moved = refund.step(self.cashier, self.drawer, "refund-2", "original")
        self.assertEqual(moved["packet"], "refund-2:1")
        self.assertEqual(self.packets()["refund-2:1"]["source"], "left")
        other = refund.view(self.cashier, "refund-2")
        self.assertEqual((other["delivered"], other["remaining"]), (7, 7))
        self.assertEqual([packet["packet"] for packet in refund.view(self.cashier, "refund-1")["deliveries"]],
                         ["refund-1:1", "refund-1:2"])
        self.assertEqual(self.holders(), {"N7": "left", "M7": "customer", "N5": "customer",
                                          "N8": "reserve", "N4": "reserve"})
        self.assertTrue(self.cashier.audit()["verified"])
        self.assertTrue(self.drawer.audit()["verified"])

    def test_switching_route_after_a_physical_handover_stays_bound_to_the_first_delivery(self):
        self.prepare_sale()
        self.open_refund()
        # N7 is handed over for real, then the link breaks before the cashier posting.
        self.submit(self.drawer, "till.transfer", packet="refund-1:1", source="left",
                    destination="customer", serials=["N7"])
        # Switching to the finance-approved equivalent route must not hand over the 12-cent reserve packet.
        with self.assertRaisesRegex(Rejected, "refund bound to original route with 5 cents outstanding"):
            refund.settle(self.cashier, self.drawer, "refund-1", "equivalent", serials=["N8", "N4"])
        self.assertEqual(sorted(self.packets()), ["collect-1", "collect-2", "refund-1:1"])
        self.assertEqual(self.holders(), {"N7": "customer", "N5": "right",
                                          "N8": "reserve", "N4": "reserve"})
        # The cashier tells when this debt can be closed.
        state = refund.view(self.cashier, "refund-1")
        self.assertEqual((state["route"], state["remaining"], state["status"]), ("original", 5, "open"))
        self.submit(self.cashier, "refund.post", "refund bound to original route with 5 cents outstanding",
                    refund="refund-1", packet="refund-1:9", route="equivalent", destination="customer",
                    notes=[{"serial": "N8", "cents": 8}, {"serial": "N4", "cents": 4}])
        # It is still a single refund for the settled payment, not two.
        self.submit(self.cashier, "refund.open", "order already has a refund",
                    refund="refund-again", order="sale-1", quote="quote-1", collection="collect-1",
                    notes=[{"serial": "N7", "cents": 7}, {"serial": "N5", "cents": 5}])
        # The original-note procedure continues from the first delivery that already happened.
        refund.settle(self.cashier, self.drawer, "refund-1", "original")
        state = refund.view(self.cashier, "refund-1")
        self.assertEqual((state["status"], state["delivered"]), ("closed", 12))
        self.assertEqual([packet["packet"] for packet in state["deliveries"]], ["refund-1:1", "refund-1:2"])
        self.assertEqual(self.holders(), {"N7": "customer", "N5": "customer",
                                          "N8": "reserve", "N4": "reserve"})
        self.assertTrue(self.cashier.audit()["verified"])
        self.assertTrue(self.drawer.audit()["verified"])

    def test_compartment_holds_at_most_two_notes_with_unique_serials(self):
        self.submit(self.drawer, "till.load", serial="a1", cents=1, holder="left")
        self.submit(self.drawer, "till.load", serial="a2", cents=1, holder="left")
        self.submit(self.drawer, "till.load", "compartment holds at most two notes",
                    serial="a3", cents=1, holder="left")
        self.submit(self.drawer, "till.load", serial="b1", cents=1, holder="right")
        self.submit(self.drawer, "till.transfer", "compartment holds at most two notes",
                    packet="overflow", source="right", destination="left", serials=["b1"])
        self.submit(self.drawer, "till.load", "note already present", serial="a1", cents=1, holder="right")
        self.assertEqual(self.holders(), {"a1": "left", "a2": "left", "b1": "right"})
        self.assertTrue(self.drawer.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
