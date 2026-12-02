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
        # Two clients on the same sealed snapshot resolve to one asset@1
        # object: shared identity is charged once, not summed per client.
        second = self.action("runtime.probe", probe="two", host="node",
                             targets={"atlas": "asset1", "boreal": "asset1"})
        self.assertTrue(second["fits"])
        self.assertEqual(second["memory"], 2)
        self.assertEqual(second["timeline"][-1]["objects"], ["asset@1"])
        self.assertEqual(self.action("runtime.read-probe", probe="one"), first)
        self.assertTrue(self.desk.audit()["verified"])

    def test_shared_codec_cutover_peak_and_maintenance_window(self):
        # Host limit ten. Two clients start on a shared size-four codec and
        # upgrade to a shared size-six codec; the upgraded atlas manifest also
        # carries a size-one adapter that boreal never shares.
        self.action("rollout.enroll", client="atlas", cohort="billing", features=[], expected_profile=0)
        self.action("rollout.enroll", client="boreal", cohort="billing", features=[], expected_profile=0)
        self.action("catalog.register", key="codec", rev=1, requires={},
                    payload={"runtime_memory": 4}, features=[])
        legacy = self.action("catalog.seal", name="legacy", roots={"codec": [1, 1]})
        self.action("runtime.host", host="node", slots=2, memory=10)
        self.action("runtime.attach", client="atlas", host="node")
        self.action("runtime.attach", client="boreal", host="node")
        self.action("rollout.open", wave="legacy-wave", cohort="billing", targets=["legacy"], capacity=2)
        for client in ("atlas", "boreal"):
            ticket = self.action("rollout.offer", wave="legacy-wave", client=client)
            self.action("rollout.ack", wave="legacy-wave", client=client, checksum=ticket["checksum"])

        # First signed probe: old configuration, shared residency of four.
        first = self.action("runtime.probe", probe="first", host="node",
                            targets={"atlas": "legacy", "boreal": "legacy"})
        self.assertTrue(first["fits"])
        self.assertEqual(first["mode"], "hot")
        self.assertEqual(first["memory"], 4)
        self.assertEqual(first["peak_tick"], 0)
        self.assertEqual(first["timeline"], [{"tick": 0, "phase": "start", "memory": 4,
                                              "objects": ["codec@1"], "slots_used": 2}])
        basis = {entry["client"]: entry for entry in first["clients"]}
        self.assertEqual(basis["atlas"]["generation"], 1)
        self.assertEqual(basis["atlas"]["snapshot"], "legacy")
        self.assertEqual(basis["atlas"]["checksum"], legacy["checksum"])

        # A second, separately sealed configuration and generation.
        self.action("catalog.register", key="codec", rev=2, requires={},
                    payload={"runtime_memory": 6}, features=[])
        self.action("catalog.register", key="adapter", rev=1, requires={"codec": [2, 2]},
                    payload={"runtime_memory": 1}, features=[])
        upgrade_a = self.action("catalog.seal", name="upgrade-a", roots={"adapter": [1, 1]})
        upgrade_b = self.action("catalog.seal", name="upgrade-b", roots={"codec": [2, 2]})
        self.assertEqual(upgrade_a["versions"], {"adapter": 1, "codec": 2})
        self.assertEqual(upgrade_b["versions"], {"codec": 2})

        # Hot double residency must be checked at every visible tick. Both
        # endpoints fit (four and seven), but the switch tick holds codec@1,
        # codec@2 and the exclusive adapter at once: a peak of eleven.
        hot = self.action("runtime.probe", probe="hot", host="node",
                          targets={"atlas": "upgrade-a", "boreal": "upgrade-b"})
        self.assertFalse(hot["fits"])
        self.assertEqual([tick["memory"] for tick in hot["timeline"]], [4, 11, 7])
        self.assertEqual(hot["timeline"][0]["objects"], ["codec@1"])
        self.assertEqual(hot["timeline"][1]["objects"], ["adapter@1", "codec@1", "codec@2"])
        self.assertEqual(hot["timeline"][2]["objects"], ["adapter@1", "codec@2"])
        self.assertEqual(hot["peak_tick"], 1)
        self.assertEqual(hot["blocked_tick"], 1)
        self.assertIn("tick 1", hot["reason"])
        self.assertIn("11", hot["reason"])
        # Infeasibility is signed evidence naming the exact failing tick.
        self.assertEqual(self.action("runtime.read-probe", probe="hot")["blocked_tick"], 1)

        # The first probe is immutable history: the new generation cannot
        # rewrite its client generation, residency basis or conclusion.
        self.assertEqual(self.action("runtime.read-probe", probe="first"), first)

        # A business-approved stop window may drain every old reference before
        # any new object is loaded, and that path fits the same host.
        self.action("runtime.window", window="stop", cohort="billing", start=10, stop=20, quota=2)
        self.action("runtime.book", booking="atlas-stop", window="stop", client="atlas",
                    target="upgrade-a", start=11, stop=13)
        self.action("runtime.book", booking="boreal-stop", window="stop", client="boreal",
                    target="upgrade-b", start=11, stop=13)
        windowed = self.action("runtime.probe", probe="windowed", host="node",
                               targets={"atlas": "upgrade-a", "boreal": "upgrade-b"}, window="stop")
        self.assertTrue(windowed["fits"])
        self.assertEqual(windowed["mode"], "maintenance")
        self.assertEqual(windowed["window"], "stop")
        self.assertEqual([(tick["phase"], tick["memory"], tick["objects"]) for tick in windowed["timeline"]],
                         [("start", 4, ["codec@1"]),
                          ("drain", 0, []),
                          ("load", 7, ["adapter@1", "codec@2"])])

        # Outside the window the drain promise is unavailable: a client whose
        # old reference cannot be released blocks the maintenance plan, and no
        # probe evidence is written for the rejected application.
        self.action("runtime.probe",
                    "maintenance window cannot release live references held by: boreal",
                    probe="partial", host="node", targets={"atlas": "upgrade-a"}, window="stop")
        self.action("runtime.read-probe", "unknown or unavailable record", probe="partial")
        # The hot application without the window still names the infeasible
        # tick rather than promising the cutover.
        self.assertFalse(self.action("runtime.probe", probe="hot-retry", host="node",
                                     targets={"atlas": "upgrade-a"})["fits"])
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
