import copy
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("egress", ROOT / "services/manager-control/egress_preview.py")
e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e)


class EgressTests(unittest.TestCase):
    def setUp(self):
        self.d = copy.deepcopy(e.EMPTY)
        e.update(self.d, "import", {"csv": "name,level,kind,value\n数据中心,P1,cidr,10.0.0.0/8\n"
                 "校内,P2,suffix,Example.EDU.\n管理,P0,cidr,10.1.1.5\n核心,P0,domain,admin.example.edu"})
        e.update(self.d, "resource", dict(name="文库", host="LIB.example.edu", port="443", cidr="10.1.1.0/24"))
        self.bind("standard", ["文库"])

    def bind(self, mode, grants):
        e.update(self.d, "bind", dict(instance="a", mode=mode, grants=grants))

    def decide(self, ips, host="lib.example.edu", port="443", instance="a"):
        return e.preview(self.d, dict(instance=instance, port=port, host=host, addresses=ips))["allowed"]

    def test_exact_grants_and_hard_denies(self):
        self.assertTrue(self.decide("10.1.1.4,::ffff:10.1.1.3"))
        for value in ("10.1.1.5", "::ffff:10.1.1.5", "10.1.1.4,10.1.1.5", "8.8.8.8", "10.1.2.4"):
            self.assertFalse(self.decide(value))
        self.assertFalse(self.decide("10.1.1.4", port="80"))
        self.assertFalse(self.decide("10.1.1.4", instance="b"))
        self.bind("strict", ["文库"])
        self.assertTrue(self.decide("10.1.1.4"))
        self.bind("standard", [])
        self.assertFalse(self.decide("10.1.1.4"))

    def test_scope_and_modes(self):
        for value in ("127.0.0.1", "169.254.169.254", "::1", "fe80::1", "fc00::1", "224.0.0.1",
                      "8.8.8.8,10.1.1.4", "100.64.0.1", "192.168.0.2"):
            self.assertFalse(self.decide(value, "example.org"))
        self.assertFalse(self.decide("8.8.8.8", "a.example.edu."))
        self.assertTrue(self.decide("8.8.8.8", "notexample.edu"))
        self.assertTrue(self.decide("2606:4700:4700::1111", "example.org"))
        self.bind("strict", [])
        self.assertFalse(self.decide("8.8.8.8", "example.org"))

    def test_validation_and_edit(self):
        for v in ("10.0.0.3/24", "fe80::1%eth0", "bad"):
            with self.assertRaises(ValueError):
                e.network(v)
        for v in ("*.example.org", "https://example.org", "127.0.0.1", "0x7f.0x1", "foo..org"):
            with self.assertRaises(ValueError):
                e.domain(v)
        self.assertEqual(e.domain("例子.中国"), "xn--fsqu00a.xn--fiqs8s")
        with self.assertRaises(ValueError):
            e.update(self.d, "remove_resource", {"old": "文库"})
        self.bind("strict", [])
        e.update(self.d, "remove_resource", {"old": "文库"})
        self.assertFalse(self.d["resources"])
        e.update(self.d, "zone", dict(old="校内", name="校区", level="P2", kind="cidr", value="8.8.8.0/24"))
        self.bind("standard", [])
        self.assertFalse(self.decide("8.8.8.8", "example.org"))
        e.update(self.d, "remove_zone", {"old": "校区"})
        self.assertTrue(self.decide("8.8.8.8", "example.org"))
        with self.assertRaises(ValueError):
            self.bind("strict", ["未登记"])

    def test_remove_stale_binding_and_catalog_fallback(self):
        e.update(self.d, "resource", dict(name="公网资源", host="data.example.org", port="443", cidr="8.8.8.8"))
        self.assertFalse(self.decide("8.8.8.8", "data.example.org"))
        self.bind("standard", ["公网资源"])
        self.assertTrue(self.decide("8.8.8.8", "data.example.org"))
        self.assertFalse(self.decide("8.8.4.4", "data.example.org"))
        e.update(self.d, "unbind", {"instance": "a"})
        self.assertFalse(self.decide("8.8.8.8", "example.org"))

    def test_csv_rejects_invalid_batches(self):
        for text in ("wrong", "name,level,kind,value\n", "name,level,kind,value\na,P0,cidr,10.0.0.1\nb,P4,cidr,10.0.0.2"):
            with self.assertRaises(ValueError):
                e.import_zones(text)
        with self.assertRaises(ValueError):
            e.update(self.d, "zone", dict(name="重复", level="P1", kind="suffix", value="example.edu"))


if __name__ == "__main__":
    unittest.main()
