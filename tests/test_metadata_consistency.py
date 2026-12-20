#!/usr/bin/env python3

import runpy
import os
import sqlite3
import unittest
import tempfile
from unittest.mock import Mock, patch
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.tls_fixtures import write_test_ca


ROOT_DIR = Path(__file__).resolve().parents[1]
_saved_config = os.environ.get("OPENCLAW_MANAGER_CONFIG_FILE")
_saved_backend = os.environ.get("METADATA_DB_BACKEND")
_saved_url = os.environ.get("METADATA_DATABASE_URL")
os.environ["OPENCLAW_MANAGER_CONFIG_FILE"] = str(
    Path(tempfile.gettempdir()) / "openclaw-manager-test-config-missing"
)
os.environ["METADATA_DB_BACKEND"] = "sqlite"
os.environ.pop("METADATA_DATABASE_URL", None)
CHECKER = runpy.run_path(str(ROOT_DIR / "scripts" / "check_metadata_consistency.py"))
if _saved_config is None:
    os.environ.pop("OPENCLAW_MANAGER_CONFIG_FILE", None)
else:
    os.environ["OPENCLAW_MANAGER_CONFIG_FILE"] = _saved_config
if _saved_backend is None:
    os.environ.pop("METADATA_DB_BACKEND", None)
else:
    os.environ["METADATA_DB_BACKEND"] = _saved_backend
if _saved_url is None:
    os.environ.pop("METADATA_DATABASE_URL", None)
else:
    os.environ["METADATA_DATABASE_URL"] = _saved_url
Reporter = CHECKER["Reporter"]
check_deleted_recycle_dirs = CHECKER["check_deleted_recycle_dirs"]
check_global = CHECKER["check_global"]
check_user = CHECKER["check_user"]
load_db = CHECKER["load_db"]
check_hermes_auth_bridge = CHECKER["check_hermes_auth_bridge"]


class MetadataConsistencyTests(unittest.TestCase):
    def test_egress_invalid_draft(self):
        with TemporaryDirectory() as root:
            db = Path(root) / "test.db"
            with sqlite3.connect(db) as conn:
                conn.executescript((ROOT_DIR / "db/schema.sql").read_text())
                conn.execute("INSERT INTO auth_settings VALUES ('egress.preview.v1', '{}', 'now')")
                conn.execute("INSERT INTO auth_settings VALUES ('egress.p0.v1', '{}', 'now')")
                conn.execute("INSERT INTO auth_settings VALUES ('egress.p0.report.v1', '{}', 'now')")
            reporter = CHECKER["Reporter"]()
            CHECKER["load_db"](db, reporter)
            self.assertIn("egress_publication_invalid", [issue.code for issue in reporter.issues])
            self.assertIn("egress_report_invalid", [issue.code for issue in reporter.issues])
            self.assertIn("egress_draft_invalid", [issue.code for issue in reporter.issues])

    def setUp(self):
        self.instance_auth_token = patch.dict(
            os.environ, {"MANAGER_CONTROL_INSTANCE_AUTH_TOKEN": ""}
        )
        self.instance_auth_token.start()

    def tearDown(self):
        self.instance_auth_token.stop()

    def test_harness_path_endpoint_requires_matching_gateway_route(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "instances/deepseek-harness/i"
            for name in ("state", "workspace"):
                (root / name).mkdir(parents=True)
            conf_dir = Path(tmp) / "nginx"
            conf = conf_dir / "harness-paths/i.inc"
            row = dict(product="deepseek-harness", legacy_user_id="alice", public_id="i",
                       status="active", data_path=str(root), access_url="/alice/",
                       runtime_identifier="deepseek-harness_alice")
            with patch.dict(check_global.__globals__, {"OPENCLAW_PUBLIC_DIR": Path(tmp),
                                                       "NGINX_USERS_CONF_DIR": conf_dir}):
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertIn("harness_ingress_missing", {issue.code for issue in reporter.issues})
                conf.parent.mkdir(parents=True)
                conf.write_text("location ^~ /alice/ { set $backend http://deepseek-harness_alice-ingress:3081; }")
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertIn("harness_upload_limit_pending", {issue.code for issue in reporter.issues})
                with conf.open("a") as out:
                    out.write("location = /alice/api/session/uploadFileBinary { client_max_body_size 100M; }")
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertFalse(any(issue.code.startswith("harness_") for issue in reporter.issues))

                (root / ".managed-defaults").touch()
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertIn("harness_proxy_missing", {issue.code for issue in reporter.issues})

    def test_dedicated_harness_requires_matching_https_endpoint_and_gateway(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"PUBLIC_HOST": "manager.test"}):
            root = Path(tmp) / "instances/deepseek-harness/i"
            for name in ("state", "workspace"):
                (root / name).mkdir(parents=True)
            url = "https://manager.test:41234/"
            row = dict(product="deepseek-harness", public_id="i", legacy_user_id="alice",
                       status="active", data_path=str(root), port=41234, access_url=url,
                       admin_url=url, runtime_identifier="deepseek-harness_alice")
            with patch.dict(check_global.__globals__, {"OPENCLAW_PUBLIC_DIR": Path(tmp)}):
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertIn("harness_ingress_missing", {issue.code for issue in reporter.issues})
                (root / "https.conf").write_text("listen 443 ssl; set $gateway http://deepseek-harness_alice-ingress:3081;")
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertFalse(any(issue.code.startswith("harness_") for issue in reporter.issues))

                (root / ".port-migration.json").touch()
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertIn("harness_home_missing", {issue.code for issue in reporter.issues})

    def test_active_harness_without_path_reports_pending_lifecycle_setup(self):
        row = dict(product="deepseek-harness", legacy_user_id="alice", public_id="i",
                   status="active", data_path="/missing", access_url=None)
        reporter = Reporter()
        check_global({}, {}, {"alice": row}, [], reporter)
        self.assertIn("harness_access_pending", {issue.code for issue in reporter.issues})

    def test_failed_harness_may_lack_data_but_must_have_no_endpoint(self):
        row = dict(product="deepseek-harness", legacy_user_id="alice", public_id="i",
                   status="failed", data_path="/missing", port=12345)
        reporter = Reporter()
        check_global({}, {}, {"alice": row}, [], reporter)
        codes = {issue.code for issue in reporter.issues}
        self.assertIn("harness_endpoint_unexpected", codes)
        self.assertNotIn("harness_data_missing", codes)

    def test_retained_harness_requires_both_directories_and_no_endpoint(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "instances/deepseek-harness/i"
            root.mkdir(parents=True)
            row = dict(product="deepseek-harness", legacy_user_id="alice", public_id="i",
                       data_path=str(root), status="deleted", port=12345)
            with patch.dict(check_global.__globals__, {"OPENCLAW_PUBLIC_DIR": Path(tmp)}):
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertTrue({"harness_data_missing", "harness_endpoint_unexpected"}
                                <= {issue.code for issue in reporter.issues})
                for name in ("state", "workspace"):
                    (root / name).mkdir()
                row["port"] = None
                reporter = Reporter()
                check_global({}, {}, {"alice": row}, [], reporter)
                self.assertFalse(any(issue.code.startswith("harness_") for issue in reporter.issues))

    def test_hermes_bridge_reports_inconsistent_client_and_grant(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_file = Path(temp_dir) / "manager.db"
            with sqlite3.connect(str(db_file)) as conn:
                conn.executescript((ROOT_DIR / "db" / "schema.sql").read_text())
                conn.execute(
                    "INSERT INTO users(public_id,username,normalized_username) "
                    "VALUES('u','u','u')"
                )
                conn.executemany(
                    "INSERT INTO instances(public_id,owner_user_id,product,instance_name,runtime_identifier) "
                    "VALUES(?,1,?,?,?)",
                    [("i1", "openclaw", "one", "r1"),
                     ("i2", "hermes", "two", "r2")],
                )
                conn.execute(
                    "INSERT INTO hermes_auth_clients(instance_id,client_id,client_secret_hash,redirect_uri) "
                    "VALUES(1,'client','sha256','http://bad/auth/callback')"
                )
                conn.execute(
                    "INSERT INTO user_sessions(token_hash,user_id,provider,csrf_token,expires_at,created_at,last_seen_at) "
                    "VALUES('session',1,'campus-uis','csrf','2099-01-01','2026-01-01','2026-01-01')"
                )
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute(
                    "INSERT INTO hermes_auth_grants VALUES('code',1,2,1,'session','uri','challenge','1','2',NULL)"
                )
            reporter = Reporter()
            check_hermes_auth_bridge(db_file, reporter)
            self.assertEqual(
                {issue.code for issue in reporter.issues},
                {
                    "hermes_auth_client_product_mismatch",
                    "hermes_auth_redirect_not_https",
                    "hermes_auth_secret_hash_invalid",
                    "hermes_auth_grant_instance_mismatch",
                    "hermes_auth_provider_files_missing",
                },
            )

    def test_active_hermes_client_requires_provider_files_and_private_env(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_file = root / "manager.db"
            data_path = root / "hermes"
            data_path.mkdir()
            (data_path / ".env").write_text("HERMES_UIS_BRIDGE_CLIENT_ID=client\n")
            (data_path / ".env").chmod(0o644)
            (data_path / "config.yaml").write_text("security: {}\n")
            with sqlite3.connect(str(db_file)) as conn:
                conn.executescript((ROOT_DIR / "db" / "schema.sql").read_text())
                conn.execute("INSERT INTO users(id,public_id,username,normalized_username) VALUES(1,'u','u','u')")
                conn.execute(
                    "INSERT INTO instances(id,public_id,owner_user_id,product,instance_name,runtime_identifier,status,data_path) "
                    "VALUES(1,'i',1,'hermes','h','hermes_h','active',?)", (str(data_path),),
                )
                conn.execute(
                    "INSERT INTO hermes_auth_clients(instance_id,client_id,client_secret_hash,redirect_uri) "
                    "VALUES(1,'client','scrypt$hash','https://example.test/auth/callback')"
                )
            reporter = Reporter()
            check_hermes_auth_bridge(db_file, reporter)
            self.assertEqual(
                {issue.code for issue in reporter.issues},
                {"hermes_auth_provider_not_enabled", "hermes_auth_provider_env_invalid"},
            )

    def test_active_hermes_client_requires_container_readable_provider_permissions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_file = root / "manager.db"
            data_path = root / "hermes"
            plugin = data_path / "plugins" / "campus-uis-bridge"
            plugin.mkdir(parents=True)
            (plugin / "plugin.yaml").write_text("name: campus-uis-bridge\n")
            (plugin / "__init__.py").write_text("def register(ctx): pass\n")
            plugin.chmod(0o770)
            (plugin / "plugin.yaml").chmod(0o660)
            (plugin / "__init__.py").chmod(0o660)
            (data_path / ".env").write_text(
                "HERMES_UIS_BRIDGE_ISSUER=https://manager.test/auth/hermes\n"
                "HERMES_UIS_BRIDGE_CLIENT_ID=client\n"
                "HERMES_UIS_BRIDGE_CLIENT_SECRET=secret\n"
                "HERMES_UIS_BRIDGE_INSTANCE_ID=i\n"
            )
            (data_path / ".env").chmod(0o600)
            (data_path / "config.yaml").write_text(
                "plugins:\n  enabled:\n    - campus-uis-bridge\n"
            )
            with sqlite3.connect(str(db_file)) as conn:
                conn.executescript((ROOT_DIR / "db" / "schema.sql").read_text())
                conn.execute("INSERT INTO users(id,public_id,username,normalized_username) VALUES(1,'u','u','u')")
                conn.execute(
                    "INSERT INTO instances(id,public_id,owner_user_id,product,instance_name,runtime_identifier,status,data_path) "
                    "VALUES(1,'i',1,'hermes','h','hermes_h','active',?)", (str(data_path),),
                )
                conn.execute(
                    "INSERT INTO hermes_auth_clients(instance_id,client_id,client_secret_hash,redirect_uri) "
                    "VALUES(1,'client','scrypt$hash','https://example.test/auth/callback')"
                )
            reporter = Reporter()
            check_hermes_auth_bridge(db_file, reporter)
            self.assertIn(
                "hermes_auth_provider_permissions_invalid",
                {issue.code for issue in reporter.issues},
            )

    def test_hermes_provider_redirect_must_match_registered_client(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_file = root / "manager.db"
            data_path = root / "hermes"
            plugin = data_path / "plugins" / "campus-uis-bridge"
            plugin.mkdir(parents=True)
            plugin.parent.chmod(0o750)
            plugin.chmod(0o750)
            (plugin / "plugin.yaml").write_text("name: campus-uis-bridge\n")
            (plugin / "plugin.yaml").chmod(0o640)
            (plugin / "__init__.py").write_text("def register(ctx): pass\n")
            (plugin / "__init__.py").chmod(0o640)
            ca_file = data_path / "manager-auth" / "bridge-ca.crt"
            ca_file.parent.mkdir()
            ca_file.parent.chmod(0o750)
            write_test_ca(ca_file)
            ca_file.chmod(0o640)
            (data_path / ".env").write_text(
                "HERMES_UIS_BRIDGE_ISSUER=https://manager.test/auth/hermes\n"
                "HERMES_UIS_BRIDGE_CLIENT_ID=client\n"
                "HERMES_UIS_BRIDGE_CLIENT_SECRET=secret\n"
                "HERMES_UIS_BRIDGE_INSTANCE_ID=i\n"
                "HERMES_UIS_BRIDGE_REDIRECT_URI=https://wrong.test/auth/callback\n"
                "HERMES_UIS_BRIDGE_CA_FILE=/opt/data/manager-auth/bridge-ca.crt\n"
            )
            (data_path / ".env").chmod(0o600)
            (data_path / "config.yaml").write_text(
                "plugins:\n  enabled:\n    - campus-uis-bridge\n"
            )
            with sqlite3.connect(str(db_file)) as conn:
                conn.executescript((ROOT_DIR / "db" / "schema.sql").read_text())
                conn.execute("INSERT INTO users(id,public_id,username,normalized_username) VALUES(1,'u','u','u')")
                conn.execute(
                    "INSERT INTO instances(id,public_id,owner_user_id,product,instance_name,runtime_identifier,status,data_path) "
                    "VALUES(1,'i',1,'hermes','h','hermes_h','active',?)", (str(data_path),),
                )
                conn.execute(
                    "INSERT INTO hermes_auth_clients(instance_id,client_id,client_secret_hash,redirect_uri) "
                    "VALUES(1,'client','scrypt$hash','https://example.test/auth/callback')"
                )
            reporter = Reporter()
            check_hermes_auth_bridge(db_file, reporter)
            self.assertIn(
                "hermes_auth_provider_redirect_mismatch",
                {issue.code for issue in reporter.issues},
            )
            self.assertNotIn(
                "hermes_auth_provider_ca_invalid",
                {issue.code for issue in reporter.issues},
            )

            ca_file.write_text("not a certificate\n", encoding="utf-8")
            reporter = Reporter()
            check_hermes_auth_bridge(db_file, reporter)
            self.assertIn(
                "hermes_auth_provider_ca_invalid",
                {issue.code for issue in reporter.issues},
            )

            write_test_ca(ca_file, include_private_key=True)
            ca_file.chmod(0o640)
            reporter = Reporter()
            check_hermes_auth_bridge(db_file, reporter)
            self.assertIn(
                "hermes_auth_provider_ca_invalid",
                {issue.code for issue in reporter.issues},
            )

    def test_trusted_proxy_openclaw_requires_matching_nginx_authorization(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            user_dir = root / "alice"
            (user_dir / "config").mkdir(parents=True)
            (user_dir / "config" / "openclaw.json").write_text(
                '{"gateway":{"auth":{"mode":"trusted-proxy","password":"local-secret","trustedProxy":{"userHeader":"x-forwarded-user"}},"trustedProxies":["10.0.0.2"]}}',
                encoding="utf-8",
            )
            (user_dir / "docker-compose.yml").write_text(
                "services:\n  openclaw-alice:\n    container_name: openclaw_alice\n"
                "    environment:\n      - OPENCLAW_GATEWAY_TOKEN=conflict\n"
                "    networks:\n      - tenant-net\n",
                encoding="utf-8",
            )
            reporter = Reporter()
            check_user(
                "alice", user_dir, {},
                {"alice": {"product": "openclaw", "status": "active", "container_name": "openclaw_alice"}},
                {}, reporter,
            )
            self.assertIn(
                "openclaw_trusted_proxy_mismatch",
                {issue.code for issue in reporter.issues},
            )
            self.assertIn(
                "openclaw_trusted_proxy_token_conflict",
                {issue.code for issue in reporter.issues},
            )

    def test_trusted_proxy_openclaw_requires_local_control_password(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            user_dir = root / "alice"
            (user_dir / "config").mkdir(parents=True)
            (user_dir / "config" / "openclaw.json").write_text(
                '{"gateway":{"auth":{"mode":"trusted-proxy","trustedProxy":{"userHeader":"x-forwarded-user"}},"trustedProxies":["10.0.0.2"]}}',
                encoding="utf-8",
            )
            (user_dir / "docker-compose.yml").write_text(
                "services:\n  openclaw-alice:\n    container_name: openclaw_alice\n",
                encoding="utf-8",
            )
            reporter = Reporter()
            check_user(
                "alice", user_dir, {},
                {"alice": {"product": "openclaw", "status": "active", "container_name": "openclaw_alice"}},
                {}, reporter,
            )
            self.assertIn(
                "openclaw_trusted_proxy_password_missing",
                {issue.code for issue in reporter.issues},
            )

    def test_nginx_detection_requires_manager_owned_identity_headers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            conf = Path(temp_dir) / "alice.conf"
            conf.write_text(
                "upstream auth { server openclaw-instance-auth-proxy:8084 resolve; }\n"
                "server { location / { auth_request /_instance_auth; proxy_set_header X-Forwarded-User $http_x_forwarded_user; } }\n",
                encoding="utf-8",
            )
            detected = CHECKER["detect_nginx_conf"](conf)
            self.assertFalse(detected["trusted_identity_headers"])

    def test_expected_tenant_proxy_ip_uses_reserved_second_address(self):
        inspected = Mock(returncode=0, stdout='[{"Subnet":"10.250.1.16/28"}]')
        with patch.object(CHECKER["subprocess"], "run", return_value=inspected):
            self.assertEqual(CHECKER["expected_tenant_proxy_ip"]("alice"), "10.250.1.18")

    def test_compose_detection_finds_gateway_token_environment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            compose = Path(temp_dir) / "docker-compose.yml"
            compose.write_text(
                "services:\n  openclaw-alice:\n    environment:\n"
                "      - OPENCLAW_GATEWAY_TOKEN=conflict\n",
                encoding="utf-8",
            )
            self.assertTrue(CHECKER["detect_compose"](compose)["has_gateway_token_env"])

    def test_detect_nginx_conf_reports_instance_auth(self):
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "evo.conf"
            path.write_text(
                "upstream auth { server openclaw-instance-auth-proxy:8084 resolve; }\n"
                "server { location / { auth_request /_instance_auth; proxy_pass http://evo; } }\n",
                encoding="utf-8",
            )

            self.assertTrue(CHECKER["detect_nginx_conf"](path)["instance_auth"])

    def test_stopped_instance_allows_released_port(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            conf_dir = self.configure_paths(root)
            user_dir = self.write_user(root, "alice")
            self.write_dynamic_conf(conf_dir / "_disabled" / "alice.conf", "alice", port=30123)
            reporter = Reporter()

            check_user(
                "alice",
                user_dir,
                {"alice": {"status": "stopped", "port": 30123}},
                {
                    "alice": {
                        "product": "openclaw",
                        "status": "stopped",
                        "port": 30123,
                        "container_name": "openclaw_alice",
                    }
                },
                {30123: {"status": "released", "user_id": None}},
                reporter,
            )

            self.assertNotIn("metadata_port_row_mismatch", {issue.code for issue in reporter.issues})

    def test_active_hermes_skips_openclaw_resource_checks(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.configure_paths(root)
            data_dir = root / "hermes" / "Hermes-guwei"
            data_dir.mkdir(parents=True)
            reporter = Reporter()

            check_user(
                "Hermes-guwei",
                data_dir,
                {},
                {
                    "Hermes-guwei": {
                        "product": "hermes",
                        "status": "active",
                        "container_name": "hermes_Hermes-guwei",
                    }
                },
                {},
                reporter,
            )

            self.assertEqual(reporter.issues, [])

    def test_failed_openclaw_skips_runtime_resource_checks(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.configure_paths(root)
            data_dir = root / "instances" / "openclaw" / "instance-1"
            data_dir.mkdir(parents=True)
            reporter = Reporter()

            check_user(
                "failed-openclaw",
                data_dir,
                {},
                {
                    "failed-openclaw": {
                        "product": "openclaw",
                        "status": "failed",
                        "container_name": "openclaw_failed-openclaw",
                    }
                },
                {},
                reporter,
            )

            self.assertEqual(reporter.issues, [])

    def test_global_check_uses_metadata_data_path_for_active_hermes(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            data_dir = root / "hermes" / "Hermes-guwei"
            data_dir.mkdir(parents=True)
            reporter = Reporter()
            check_global.__globals__["NGINX_COMPOSE_FILE"] = root / "missing-compose.yml"
            check_global.__globals__["PORT_FILE"] = root / "missing-ports.txt"

            check_global(
                {},
                {},
                {"Hermes-guwei": {"legacy_user_id": "Hermes-guwei", "status": "active", "data_path": str(data_dir)}},
                [],
                reporter,
            )

            self.assertNotIn("metadata_dir_missing", {issue.code for issue in reporter.issues})

    def test_user_check_does_not_inspect_hermes_data_directory(self):
        with TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir) / "Hermes-guwei"
            data_dir.mkdir()
            data_dir.chmod(0)
            try:
                reporter = Reporter()
                check_user(
                    "Hermes-guwei",
                    data_dir,
                    {},
                    {
                        "Hermes-guwei": {
                            "product": "hermes",
                            "status": "active",
                            "container_name": "hermes_Hermes-guwei",
                        }
                    },
                    {},
                    reporter,
                )
            finally:
                data_dir.chmod(0o700)

            self.assertNotIn(
                "compose_missing", {issue.code for issue in reporter.issues}
            )

    def test_global_check_ignores_missing_data_for_failed_instances(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            reporter = Reporter()
            check_global.__globals__["NGINX_COMPOSE_FILE"] = root / "missing-compose.yml"
            check_global.__globals__["PORT_FILE"] = root / "missing-ports.txt"

            check_global(
                {},
                {},
                {
                    "failed-openclaw": {"legacy_user_id": "failed-openclaw", "status": "failed", "data_path": str(root / "gone")},
                    "failed-hermes": {"legacy_user_id": "failed-hermes", "status": "failed", "data_path": None},
                },
                [],
                reporter,
            )

            self.assertNotIn("metadata_dir_missing", {issue.code for issue in reporter.issues})

    def test_global_check_reports_missing_data_for_active_instance(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            reporter = Reporter()
            check_global.__globals__["NGINX_COMPOSE_FILE"] = root / "missing-compose.yml"
            check_global.__globals__["PORT_FILE"] = root / "missing-ports.txt"

            check_global(
                {},
                {},
                {"alice": {"legacy_user_id": "alice", "status": "active", "data_path": str(root / "gone")}},
                [],
                reporter,
            )

            self.assertIn("metadata_dir_missing", {issue.code for issue in reporter.issues})

    def test_new_instance_data_path_is_checked_as_instance_directory(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            conf_dir = self.configure_paths(root)
            instance_dir = root / "instances" / "openclaw" / "instance-1"
            self.write_user(root, "alice")
            instance_dir.mkdir(parents=True)
            (instance_dir / "docker-compose.yml").write_text(
                "services:\n  openclaw-alice:\n"
                "    container_name: openclaw_alice\n"
                "    networks:\n      - tenant-net\n"
                "networks:\n  tenant-net:\n",
                encoding="utf-8",
            )
            reporter = Reporter()
            check_user(
                "alice",
                instance_dir,
                {},
                {
                    "alice": {
                        "legacy_user_id": "alice",
                        "public_id": "instance-1",
                        "product": "openclaw",
                        "status": "active",
                        "container_name": "openclaw_alice",
                    }
                },
                {},
                reporter,
            )

            self.assertNotIn("metadata_orphan_dir", {issue.code for issue in reporter.issues})

    def test_new_instances_without_legacy_ids_are_not_overwritten(self):
        with TemporaryDirectory() as temp_dir:
            db_file = Path(temp_dir) / "manager.db"
            with sqlite3.connect(str(db_file)) as conn:
                conn.executescript(
                    (ROOT_DIR / "db" / "schema.sql").read_text(encoding="utf-8")
                )
                conn.execute(
                    "INSERT INTO users (public_id, username, normalized_username) VALUES ('u1', 'alice', 'alice')"
                )
                owner_id = conn.execute("SELECT id FROM users").fetchone()[0]
                for public_id, runtime in (("i1", "runtime-1"), ("i2", "runtime-2")):
                    conn.execute(
                        """
                        INSERT INTO instances (
                            public_id, owner_user_id, product, instance_name,
                            runtime_identifier
                        ) VALUES (?, ?, 'openclaw', ?, ?)
                        """,
                        (public_id, owner_id, public_id, runtime),
                    )
            reporter = Reporter()

            instances, _ = load_db(db_file, reporter)

            self.assertEqual(set(instances), {"@i1", "@i2"})
            self.assertEqual(reporter.issues, [])

    def configure_paths(self, root):
        conf_dir = root / "nginx" / "conf"
        auth_dir = root / "nginx" / "auth"
        conf_dir.mkdir(parents=True)
        auth_dir.mkdir(parents=True)
        check_user.__globals__["NGINX_USERS_CONF_DIR"] = conf_dir
        check_user.__globals__["NGINX_AUTH_DIR"] = auth_dir
        return conf_dir

    def write_user(self, root, user_id):
        user_dir = root / "users" / user_id
        user_dir.mkdir(parents=True)
        (user_dir / "docker-compose.yml").write_text(
            "services:\n"
            f"  openclaw-{user_id}:\n"
            f"    container_name: openclaw_{user_id}\n"
            "    networks:\n"
            "      - tenant-net\n"
            "networks:\n"
            "  tenant-net:\n"
            f"    name: openclaw-user-{user_id}\n",
            encoding="utf-8",
        )
        return user_dir

    def write_dynamic_conf(self, path, user_id, port=30123):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"upstream agent_{user_id}_1 {{\n"
            f"    zone agent_{user_id}_1 64k;\n"
            "    resolver 127.0.0.11 valid=10s ipv6=off;\n"
            f"    server openclaw_{user_id}:18789 resolve;\n"
            "}\n"
            "server {\n"
            f"    listen {port} ssl;\n"
            "    location / {\n"
            f"        proxy_pass http://agent_{user_id}_1;\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )

    def test_disabled_nginx_config_is_checked_without_missing_error(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            conf_dir = self.configure_paths(root)
            self.write_dynamic_conf(conf_dir / "_disabled" / "alice.conf", "alice")
            user_dir = self.write_user(root, "alice")
            reporter = Reporter()

            check_user(
                "alice",
                user_dir,
                {"alice": {"status": "active", "port": 30123}},
                {"alice": {"status": "stopped", "port": 30123}},
                {30123: {"status": "allocated", "user_id": "alice"}},
                reporter,
            )

            codes = {issue.code for issue in reporter.issues}
            self.assertNotIn("nginx_conf_missing", codes)

    def test_evoscientist_legacy_ingress_path_is_reported_for_migration(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.configure_paths(root)
            user_dir = root / "users" / "alice"
            (user_dir / "workspace").mkdir(parents=True)
            (user_dir / "evoscientist-data").mkdir()
            ingress = root / "deleted" / "evoscientist" / "evo-public.nginx.conf"
            ingress.parent.mkdir(parents=True, exist_ok=True)
            ingress.write_text("server { listen 443 ssl; }", encoding="utf-8")
            reporter = Reporter()
            original_public_dir = check_user.__globals__["OPENCLAW_PUBLIC_DIR"]
            check_user.__globals__["OPENCLAW_PUBLIC_DIR"] = root
            try:
                check_user("alice", user_dir, {}, {
                    "alice": {"product": "evoscientist", "status": "active",
                              "public_id": "evo-public", "container_name": "evoscientist_alice",
                              "nginx_conf_path": str(ingress)}
                }, {}, reporter)
            finally:
                check_user.__globals__["OPENCLAW_PUBLIC_DIR"] = original_public_dir
            self.assertIn("nginx_conf_legacy_path", {issue.code for issue in reporter.issues})

    def test_active_and_disabled_nginx_configs_report_conflict(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            conf_dir = self.configure_paths(root)
            self.write_dynamic_conf(conf_dir / "alice.conf", "alice")
            self.write_dynamic_conf(conf_dir / "_disabled" / "alice.conf", "alice")
            user_dir = self.write_user(root, "alice")
            reporter = Reporter()

            check_user(
                "alice",
                user_dir,
                {"alice": {"status": "active", "port": 30123}},
                {"alice": {"status": "active", "port": 30123}},
                {30123: {"status": "allocated", "user_id": "alice"}},
                reporter,
            )

            self.assertIn(
                "nginx_conf_multiple_locations",
                {issue.code for issue in reporter.issues},
            )

    def test_legacy_recycle_missing_nginx_is_warning(self):
        with TemporaryDirectory() as temp_dir:
            recycle_dir = Path(temp_dir) / "alice_20260711_120000"
            recycle_dir.mkdir()
            (recycle_dir / "docker-compose.yml").write_text(
                "services:\n  app:\n",
                encoding="utf-8",
            )
            reporter = Reporter()

            check_deleted_recycle_dirs(
                [{"user_id": "alice", "path": recycle_dir}],
                reporter,
            )

            nginx_issues = [
                issue for issue in reporter.issues
                if issue.code == "deleted_recycle_nginx_conf_missing"
            ]
            self.assertEqual(len(nginx_issues), 1)
            self.assertEqual(nginx_issues[0].level, "WARN")

    def test_current_recycle_missing_nginx_is_warning(self):
        with TemporaryDirectory() as temp_dir:
            recycle_dir = Path(temp_dir) / "alice_20260711_120000"
            user_dir = recycle_dir / "user"
            user_dir.mkdir(parents=True)
            (user_dir / "docker-compose.yml").write_text(
                "services:\n  app:\n",
                encoding="utf-8",
            )
            reporter = Reporter()

            check_deleted_recycle_dirs(
                [{"user_id": "alice", "path": recycle_dir}],
                reporter,
            )

            nginx_issues = [
                issue for issue in reporter.issues
                if issue.code == "deleted_recycle_nginx_conf_missing"
            ]
            self.assertEqual(len(nginx_issues), 1)
            self.assertEqual(nginx_issues[0].level, "WARN")

    def test_consumed_recycle_with_restore_backup_is_ignored(self):
        with TemporaryDirectory() as temp_dir:
            recycle_dir = Path(temp_dir) / "alice_20260711_120000"
            backup_dir = recycle_dir / "restore-backup-20260711_121000"
            backup_dir.mkdir(parents=True)
            (backup_dir / "docker-compose.yml").write_text(
                "services:\n  nginx:\n",
                encoding="utf-8",
            )
            (recycle_dir / "nginx").mkdir()
            reporter = Reporter()

            check_deleted_recycle_dirs(
                [{"user_id": "alice", "path": recycle_dir}],
                reporter,
            )

            self.assertEqual(reporter.issues, [])

    def test_empty_recycle_reports_one_incomplete_warning(self):
        with TemporaryDirectory() as temp_dir:
            recycle_dir = Path(temp_dir) / "alice_20260711_120000"
            recycle_dir.mkdir()
            reporter = Reporter()

            check_deleted_recycle_dirs(
                [{"user_id": "alice", "path": recycle_dir}],
                reporter,
            )

            self.assertEqual(len(reporter.issues), 1)
            self.assertEqual(reporter.issues[0].level, "WARN")
            self.assertEqual(
                reporter.issues[0].code,
                "deleted_recycle_incomplete",
            )

    def test_evoscientist_user_uses_product_specific_checks(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            conf_dir = self.configure_paths(root)
            user_dir = root / "users" / "alice"
            (user_dir / "workspace").mkdir(parents=True)
            (user_dir / "evoscientist-data").mkdir()
            (conf_dir / "alice.conf").write_text(
                "upstream agent_alice_1 {\n"
                "    zone agent_alice_1 64k;\n"
                "    resolver 127.0.0.11 valid=10s ipv6=off;\n"
                "    server evoscientist_alice:4716 resolve;\n"
                "}\n"
                "server {\n"
                "    listen 40062 ssl;\n"
                "    location / { proxy_pass http://agent_alice_1; }\n"
                "}\n",
                encoding="utf-8",
            )
            reporter = Reporter()

            check_user(
                "alice",
                user_dir,
                {},
                {
                    "alice": {
                        "product": "evoscientist",
                        "status": "active",
                        "port": 40062,
                        "container_name": "evoscientist_alice",
                    }
                },
                {40062: {"status": "allocated", "user_id": "alice"}},
                reporter,
            )

            codes = {issue.code for issue in reporter.issues}
            self.assertNotIn("container_name_mismatch", codes)
            self.assertNotIn("compose_missing_agent_net", codes)
            self.assertNotIn("nginx_upstream_not_dynamic", codes)

    def test_deleted_evoscientist_skips_active_resource_checks(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            user_dir = root / "users" / "deleted-evo"
            user_dir.mkdir(parents=True)
            reporter = Reporter()
            check_user(
                "deleted-evo", user_dir, {}, {
                    "deleted-evo": {"product": "evoscientist", "status": "deleted",
                                    "public_id": "evo-public", "container_name": "evoscientist_deleted-evo"}
                }, {}, reporter,
            )
            self.assertEqual(reporter.issues, [])

    def test_evoscientist_uses_public_id_ingress_config(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            conf_dir = self.configure_paths(root)
            user_dir = root / "users" / "alice"
            (user_dir / "workspace").mkdir(parents=True)
            (user_dir / "evoscientist-data").mkdir()
            ingress = root / "nginx" / "conf" / "evoscientist-evo-public.conf"
            ingress.parent.mkdir(parents=True, exist_ok=True)
            ingress.write_text("""upstream evosci_ui_40062 {
    zone evosci_ui_40062 64k;
    resolver 127.0.0.11 valid=10s ipv6=off;
    server evoscientist_alice:4716 resolve;
}
server { listen 40062 ssl; location / { proxy_pass http://evosci_ui_40062; } }
""", encoding="utf-8")
            reporter = Reporter()
            original_public_dir = check_user.__globals__["OPENCLAW_PUBLIC_DIR"]
            check_user.__globals__["OPENCLAW_PUBLIC_DIR"] = root
            try:
                check_user("alice", user_dir, {}, {
                    "alice": {"product": "evoscientist", "status": "active", "public_id": "evo-public",
                               "port": 40062, "container_name": "evoscientist_alice"}
                }, {40062: {"status": "allocated", "user_id": "alice"}}, reporter)
            finally:
                check_user.__globals__["OPENCLAW_PUBLIC_DIR"] = original_public_dir
            codes = {issue.code for issue in reporter.issues}
            self.assertNotIn("nginx_conf_missing", codes)

    def test_legacy_evoscientist_layout_is_detected_without_product_metadata(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.configure_paths(root)
            user_dir = root / "users" / "legacy-evo"
            (user_dir / "workspace").mkdir(parents=True)
            (user_dir / "evoscientist-data").mkdir()
            reporter = Reporter()
            check_user("legacy-evo", user_dir, {}, {}, {}, reporter)
            codes = {issue.code for issue in reporter.issues}
            self.assertNotIn("container_name_mismatch", codes)
            self.assertNotIn("compose_missing_tenant_net", codes)

    def test_deleted_legacy_evo_name_skips_openclaw_checks(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.configure_paths(root)
            user_dir = root / "users" / "Evo_jwen_002"
            user_dir.mkdir(parents=True)
            reporter = Reporter()
            check_user(
                "Evo_jwen_002", user_dir,
                {"Evo_jwen_002": {"status": "deleted"}}, {}, {}, reporter,
            )
            codes = {issue.code for issue in reporter.issues}
            self.assertNotIn("container_name_mismatch", codes)
            self.assertNotIn("nginx_conf_missing", codes)
            self.assertNotIn("htpasswd_missing", codes)

    def test_orphan_user_dir_only_reports_warning(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.configure_paths(root)
            user_dir = root / "users" / "old-evo"
            user_dir.mkdir(parents=True)
            reporter = Reporter()
            check_user("old-evo", user_dir, {}, {}, {}, reporter)
            self.assertEqual(
                [(issue.level, issue.code) for issue in reporter.issues],
                [("WARN", "metadata_orphan_dir")],
            )

    def test_evo_ingress_443_does_not_override_external_port(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.configure_paths(root)
            user_dir = root / "users" / "alice"
            (user_dir / "workspace").mkdir(parents=True)
            (user_dir / "evoscientist-data").mkdir()
            ingress = root / "nginx" / "conf" / "evoscientist-evo-public.conf"
            ingress.parent.mkdir(parents=True, exist_ok=True)
            ingress.write_text("server { listen 443 ssl; }", encoding="utf-8")
            reporter = Reporter()
            original = check_user.__globals__["OPENCLAW_PUBLIC_DIR"]
            check_user.__globals__["OPENCLAW_PUBLIC_DIR"] = root
            try:
                check_user("alice", user_dir, {}, {
                    "alice": {"product": "evoscientist", "status": "active", "public_id": "evo-public",
                               "port": 40087, "container_name": "evoscientist_alice"}
                }, {40087: {"status": "allocated", "user_id": "alice"}}, reporter)
            finally:
                check_user.__globals__["OPENCLAW_PUBLIC_DIR"] = original
            self.assertNotIn("metadata_port_mismatch", {issue.code for issue in reporter.issues})


if __name__ == "__main__":
    unittest.main()
