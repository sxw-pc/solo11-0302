import unittest

import test_configuration as existing


class FixtureTest(unittest.TestCase):
    setUp = existing.ConfigurationTest.setUp
    action = existing.ConfigurationTest.action
    through = existing.ConfigurationTest.through

    def face(self, version, direction, origin):
        name = f"head-{version}"
        self.action("catalog.register", key="head", rev=version, requires={},
                    payload={"direction": direction, "origin": origin}, features=[])
        self.action("catalog.seal", name=name, roots={"head": [version, version]})
        self.action("rollout.open", wave=name, cohort="billing", targets=[name], capacity=1)
        offered = self.action("rollout.offer", wave=name, client="atlas")
        self.action("rollout.ack", wave=name, client="atlas", checksum=offered["checksum"])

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
        self.action("fixture.move", "slot occupied", specimen="A", source=0, destination=2)
        self.action("fixture.move", specimen="C", source=2, destination=3)
        self.action("fixture.move", specimen="A", source=0, destination=2)
        self.action("fixture.move", specimen="C", source=3, destination=0)
        applied = self.action("fixture.sample", read="applied", client="atlas", address=0)
        self.assertEqual((applied["slot"], applied["specimen"], applied["value"]), (2, "A", 10))
        self.assertEqual(self.action("fixture.read", read="before"), before)
        self.assertTrue(self.desk.audit()["verified"])
