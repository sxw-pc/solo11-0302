import unittest

import test_configuration as existing


class RuntimeTest(unittest.TestCase):
    setUp = existing.ConfigurationTest.setUp
    action = existing.ConfigurationTest.action
    through = existing.ConfigurationTest.through

    def test_host_probes_keep_live_basis(self):
        self.through("stable-ack-cinder")
        self.action("runtime.host", host="node", slots=2, memory=3)
        self.action("runtime.attach", client="atlas", host="node")
        self.action("runtime.attach", client="boreal", host="node")
        self.action("catalog.register", key="asset", rev=1, requires={"codec": [1, 1]},
                    payload={"runtime_memory": 2}, features=[])
        self.action("catalog.seal", name="asset1", roots={"asset": [1, 1]})
        first = self.action("runtime.probe", probe="one", host="node", targets={"atlas": "asset1"})
        self.assertTrue(first["fits"])
        self.assertEqual(first["memory"], 2)
        second = self.action("runtime.probe", probe="two", host="node",
                             targets={"atlas": "asset1", "boreal": "asset1"})
        self.assertFalse(second["fits"])
        self.assertEqual(second["memory"], 4)
        self.assertEqual(self.action("runtime.read-probe", probe="one"), first)
        self.assertTrue(self.desk.audit()["verified"])

    def test_booked_maintenance_time_and_quota(self):
        self.through("stable-ack-cinder")
        self.action("runtime.window", window="early", cohort="billing", start=1, stop=6, quota=1)
        first = self.action("runtime.book", booking="x", window="early", client="atlas",
                            target="current", start=2, stop=5)
        self.assertEqual(first["stop"], 5)
        self.action("runtime.book", "window quota exhausted", booking="y", window="early", client="boreal",
                    target="current", start=2, stop=5)
        self.action("runtime.window", window="late", cohort="billing", start=6, stop=10, quota=1)
        second = self.action("runtime.book", booking="y", window="late", client="boreal",
                             target="current", start=7, stop=9)
        self.assertEqual(second["start"], 7)
        self.assertTrue(self.desk.audit()["verified"])
