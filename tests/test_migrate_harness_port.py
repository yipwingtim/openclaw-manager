import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import migrate_harness_port as migration


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((migration.REPO / "db/schema.sql").read_text())
        self.adapter = migration.get_adapter("deepseek-harness")
        self.adapter.public_dir = self.base
        self.adapter.nginx_users_conf_dir = self.base / "nginx"
        env = patch.dict("os.environ", {"PUBLIC_HOST": "manager.test"})
        env.start()
        self.addCleanup(env.stop)
        owner = migration.store.create_user("test", conn=self.db)
        for name in ("alice", "jwen"):
            row = migration.store.create_instance(owner_public_id=owner["public_id"], product="deepseek-harness",
                instance_name=name, runtime_identifier="deepseek-harness_" + name, legacy_user_id=name,
                access_url="/" + name + "/", conn=self.db)
            if name == "alice":
                self.uid = row["public_id"]
        self.root = self.base / "instances/deepseek-harness" / self.uid
        self.db.execute("UPDATE instances SET data_path=? WHERE public_id=?", (str(self.root), self.uid))
        self.row = migration.store.get_instance_by_public_id(self.uid, conn=self.db)
        self.conf = self.adapter.ingress_conf(self.row)
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text("location ^~ /alice/ { }")
        for name in ("state", "workspace", "gateway-auth"):
            (self.root / name).mkdir(parents=True)
        (self.root / ".managed-defaults").write_bytes(self.adapter.PROFILE_REVISION)
        self.db.commit()
        self.containers = {}
        self.app = self.row["runtime_identifier"]
        self.gateway = self.app + "-ingress"
        for name in (self.app, self.gateway):
            mounts = {"/run/harness-auth": "gateway-auth"}
            if name == self.app:
                mounts.update({"/state": "state", "/workspace": "workspace"})
            self.containers[name] = dict(Id=name + "-id", Name="/" + name, State={"Running": True},
                Mounts=[dict(Type="bind", Destination=k, Source=str(self.root / v)) for k,v in mounts.items()])
        self.adapter.run_command = Mock(side_effect=self.command)
        self.adapter._allocate_port = Mock(return_value=41234)
        self.adapter.reload_nginx = Mock(return_value=(0, ""))
        self.adapter.configure_ingress = Mock(return_value=(0, ""))
        self.adapter._launch_containers = Mock(return_value=(0, ""))

    def command(self, args, **kwargs):
        op = args[1]
        key = args[-1] if op == "container" else args[2]
        item = next((i for i in self.containers.values() if key in (i["Name"][1:], i["Id"])), None)
        if op == "container":
            return (0, json.dumps([item])) if item else (1, "No such container")
        if op == "rename":
            item["Name"] = "/" + args[3]
        if op in ("stop", "start"):
            item["State"]["Running"] = op == "start"
        if op == "cp":
            Path(args[-1]).mkdir()
        return 0, ""

    def test_preflight_apply_recover(self):
        call = lambda row, apply, recover: migration.migrate(self.adapter, self.db, row, apply, recover)
        self.assertIn("ready", call(self.row, False, False))
        self.adapter._allocate_port.assert_not_called()
        self.assertIn("41234", call(self.row, True, False))
        self.db.commit()
        row = migration.store.get_instance_by_public_id(self.uid, conn=self.db)
        self.assertEqual(row["access_url"], "https://manager.test:41234/")
        self.assertEqual(self.db.execute("SELECT external_port FROM instance_endpoints").fetchone()[0], 41234)
        self.assertEqual(self.db.execute("SELECT access_url FROM instances WHERE legacy_user_id='jwen'").fetchone()[0], "/jwen/")
        self.assertFalse(self.conf.exists())
        self.assertIn("recovered", call(row, False, True))
        self.assertTrue(self.conf.exists())
        self.assertEqual(self.db.execute("SELECT status FROM ports").fetchone()[0], "released")
        self.assertEqual(self.db.execute("SELECT count(*) FROM instance_endpoints").fetchone()[0], 0)
        self.assertEqual(self.containers[self.app]["Name"], "/" + self.app)

    def test_adapter_mounts_copied_home_on_later_launches(self):
        home = self.root / "node-home"
        home.mkdir()
        adapter = migration.get_adapter("deepseek-harness")
        adapter.run_command = Mock(return_value=(0, ""))
        candidate = dict(self.row, port=41234)
        migration.checked(adapter._launch_containers(candidate, self.root, self.root / "gateway-auth",
                                                    self.app, adapter.tenant_network(candidate)))
        args = adapter.run_command.call_args_list[0].args[0]
        self.assertIn(f"type=bind,src={home},dst=/home/node", args)
        home.rmdir()
        (self.root / ".port-migration.json").touch()
        self.assertNotEqual(adapter._launch_containers(candidate, self.root, self.root / "gateway-auth",
                                                       self.app, adapter.tenant_network(candidate))[0], 0)

    def test_failed_ingress_restores_original_containers(self):
        self.adapter.configure_ingress.return_value = (1, "TLS failed")
        with self.assertRaisesRegex(RuntimeError, "TLS failed"), self.db:
            migration.migrate(self.adapter, self.db, self.row, True, False)
        self.assertTrue(self.conf.exists())
        for name, original in self.containers.items():
            self.assertTrue(original["State"]["Running"])
            self.assertEqual(original["Name"], "/" + name)
        self.assertEqual(self.db.execute("SELECT count(*) FROM ports").fetchone()[0], 0)
