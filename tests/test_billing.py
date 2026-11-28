import unittest

import test_configuration as existing


class BillingTest(unittest.TestCase):
    setUp = existing.ConfigurationTest.setUp
    action = existing.ConfigurationTest.action
    through = existing.ConfigurationTest.through

    def test_prices_follow_real_activation_and_old_quote_survives(self):
        self.through("stable-ack-cinder")
        self.action("billing.order", order="customer-copy", client="atlas", lines={"box": 3})
        for rev, price in ((3, 7), (4, 9)):
            target = f"price-{rev}"
            self.action("catalog.register", key="pricing", rev=rev, requires={"codec": [1, 1]},
                        payload={"rates": {"box": price}}, features=[])
            self.action("catalog.seal", name=target, roots={"pricing": [rev, rev]})
            self.action("rollout.open", wave=target, cohort="billing", targets=[target], capacity=1)
            offer = self.action("rollout.offer", wave=target, client="atlas")
            self.action("rollout.ack", wave=target, client="atlas", checksum=offer["checksum"])
            quoted = self.action("billing.quote", quote=target, order="customer-copy")
            self.assertEqual(quoted["payable"], price*3)
            approved = self.action("billing.authorize", authorization=target, quote=target, budget=24)
            self.assertEqual(approved["approved"], rev == 3)
        self.assertEqual(self.action("billing.read", quote="price-3")["payable"], 21)
        self.assertTrue(self.desk.audit()["verified"])
