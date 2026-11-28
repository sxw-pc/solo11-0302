import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from causaldesk.cli import MODULES
from causaldesk.store import Desk


class TillTest(unittest.TestCase):
    def test_independent_drawer_commits_and_reads_physical_note_packet(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "drawer.sqlite"
            drawer = Desk(path, MODULES)
            sale = Desk(Path(folder) / "sales.sqlite", MODULES)
            for serial, value in (("x", 7), ("y", 5)):
                drawer.submit({"id": f"load-{serial}", "op": "till.load",
                               "args": {"serial": serial, "cents": value, "holder": "customer"}})
            transfer = {"id": "draw-1", "op": "till.transfer", "args": {
                "packet": "packet-1", "source": "customer", "destination": "till", "serials": ["y", "x"]}}
            original = drawer.submit(transfer)
            self.assertEqual(original["result"]["cents"], 12)
            restarted = Desk(path, MODULES)
            self.assertEqual(restarted.submit(transfer), original)
            repeat = {**transfer, "id": "repeat", "args": {**transfer["args"], "packet": "packet-2"}}
            self.assertEqual(restarted.submit(repeat)["status"], "rejected")
            self.assertEqual([r["holder"] for r in restarted.inspect("till")["notes"]], ["till", "till"])
            self.assertFalse(sale.inspect("till")["packets"])
            self.assertTrue(restarted.audit()["verified"])
