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

    def test_response_receipt_has_its_original_endpoint_and_spans(self):
        self.test_live_route_follows_health_and_preserves_original()
        self.action("traffic.record", run="run1", request="one", start=1, stop=10, result={"ok": True})
        self.action("traffic.span", run="run1", span="price", parent=None, start=2, stop=8, service="pricing")
        first = self.action("traffic.report", report="report1", run="run1")
        self.assertEqual(first["endpoint"], "east")
        self.assertEqual(self.action("traffic.capacity", endpoint="east", at=2)["available"], 2)
        self.action("traffic.span", run="run1", span="audit", parent=None, start=6, stop=9, service="audit")
        second = self.action("traffic.report", report="report2", run="run1")
        self.assertEqual(len(second["spans"]), 2)
        self.assertEqual(self.action("traffic.read-report", report="report1"), first)
        self.assertTrue(self.desk.audit()["verified"])
