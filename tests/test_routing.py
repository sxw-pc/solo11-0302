import unittest

import test_configuration as existing


class RoutingTest(unittest.TestCase):
    setUp = existing.ConfigurationTest.setUp
    action = existing.ConfigurationTest.action
    through = existing.ConfigurationTest.through

    def test_live_route_follows_health_and_preserves_original(self):
        self.through("stable-ack-cinder")
        for endpoint in ("east", "west"):
            self.action("routing.endpoint", endpoint=endpoint, capacity=3, region=endpoint)
            self.action("routing.status", endpoint=endpoint, tick=1, ready=True)
        self.action("catalog.register", key="routes", rev=1, payload={"checkout": ["east", "west"]},
                    requires={"codec": [1, 1]}, features=[])
        self.action("catalog.seal", name="first-routing", roots={"routes": [1, 1]})
        self.action("rollout.open", wave="routeswave", cohort="billing", targets=["first-routing"], capacity=1)
        ticket = self.action("rollout.offer", wave="routeswave", client="atlas")
        self.action("rollout.ack", wave="routeswave", client="atlas", checksum=ticket["checksum"])
        self.assertEqual(ticket["generation"], 1)
        first = self.action("routing.send", **{"request":"one", "client":"atlas", "class":"checkout", "at":1})
        self.assertEqual(first["endpoint"], "east")
        self.action("routing.status", endpoint="east", tick=2, ready=False)
        second = self.action("routing.send", **{"request":"two", "client":"atlas", "class":"checkout", "at":2})
        self.assertEqual(second["endpoint"], "west")
        self.assertEqual(self.action("routing.read", request="one"), first)
        self.assertTrue(self.desk.audit()["verified"])
