import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import enforce_egress as node

e = node.egress


class EnforcementTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", OPENCLAW_TENANT_SUBNET_POOL="172.20.0.0/16",
                         OPENCLAW_EGRESS_REQUIRED_CIDRS="192.168.1.1")
        env.start()
        self.addCleanup(env.stop)
        self.data = copy.deepcopy(e.EMPTY)
        e.update(self.data, "import", dict(csv="name,level,kind,value\na,P0,cidr,10.0.0.0/24\na,P0,cidr,10.1.0.1"))
        self.policy = e.snapshot(self.data)
        self.network = dict(Name="tenant", Labels={"com.openclaw.tenant-network": "tenant"},
                            Driver="bridge", EnableIPv6=False, IPAM={"Config": [{"Subnet": "172.20.1.0/28"}]})

    def test_grouped_edit_and_validation(self):
        with self.assertRaises(ValueError):
            e.update(self.data, "remove_zone", dict(old="a"))
        e.update(self.data, "remove_zone", dict(old="a", old_value="10.1.0.1/32"))
        self.assertEqual(e.snapshot(self.data)["deny"], ["10.0.0.0/24"])
        with self.assertRaises(ValueError):
            e.update(self.data, "zone", dict(name="a", level="P1", kind="cidr", value="10.2.0.1"))

    def test_publication_limits(self):
        for value in ("172.20.0.1/32", "192.168.0.0/16", "0.0.0.0/0", "::/0", "bad"):
            with self.assertRaises(ValueError):
                e.validate_policy(dict(self.policy, deny=[value]))
        e.update(self.data, "zone", dict(name="b", level="P0", kind="domain", value="example.org"))
        with self.assertRaises(ValueError):
            e.snapshot(self.data)

    def test_scope_guard(self):
        for change in (dict(Labels={}), dict(EnableIPv6=True), dict(Driver="host")):
            with patch.object(node, "run", side_effect=["id", json.dumps([dict(self.network, **change)])]):
                with self.assertRaises(ValueError):
                    node.reconcile(self.policy, True)

    def test_reconcile_and_readback(self):
        expected = node.rules(self.policy)
        self.assertEqual(expected.count("ip saddr 172.20.0.0/16 ip daddr 10.1.0.1 ct direction original drop"), 2)
        drift = expected.replace("10.1.0.1", "10.1.0.2")
        start = ["id", json.dumps([self.network]), "table ip ocm_egress_p0"]
        with patch.object(node, "run", side_effect=start + ["foreign table"]):
            with self.assertRaises(ValueError):
                node.reconcile(self.policy, True)
        with patch.object(node, "run", side_effect=start + [expected]) as run:
            self.assertTrue(node.reconcile(self.policy, True))
            self.assertEqual(run.call_count, 4)
        with patch.object(node, "run", side_effect=start + [drift, ""]) as run:
            self.assertFalse(node.reconcile(self.policy, False))
            self.assertIn("-c", run.call_args.args)
        with patch.object(node, "run", side_effect=start + [drift, "", "", drift]) as run:
            self.assertFalse(node.reconcile(self.policy, True))
            batch = run.call_args_list[-2].kwargs["source"]
            self.assertEqual(batch, "delete table ip ocm_egress_p0\n" + expected)

    def test_report_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(node.store, "DB_BACKEND", "sqlite"), patch.object(
                node.store, "DB_FILE", Path(tmp) / "db"):
            with node.store.connect() as conn:
                conn.execute("CREATE TABLE auth_settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT)")
                node.store.set_setting(e.PUBLISHED, json.dumps(self.policy), conn=conn)
            with patch.object(node, "reconcile", side_effect=[True, False]):
                self.assertEqual(node.main(True), 0)
                report = json.loads(node.store.get_setting(e.REPORT))
                self.assertIn("已核验", e.status(self.policy, report))
                self.assertIn("待节点", e.status(dict(self.policy, revision=2), report))
                self.assertIn("过期", e.status(self.policy, dict(report, checked=1)))
                self.assertEqual(node.main(True), 1)
                self.assertIn("失败", e.status(self.policy, json.loads(node.store.get_setting(e.REPORT))))
