import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/manager-web"))
from instance_adapters import DeepSeekHarnessDockerAdapter, OpenClawDockerAdapter


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.host = patch.dict("os.environ", {"PUBLIC_HOST": "manager.example.test"})
        defaults = patch.object(DeepSeekHarnessDockerAdapter, "_prepare_defaults", autospec=True, return_value=(0, ""))
        self.defaults = defaults.start()
        self.addCleanup(defaults.stop)
        self.host.start()
        self.addCleanup(self.host.stop)

    def test_model_update_uses_proxy_and_restarts_only_after_profile_success(self):
        adapter = DeepSeekHarnessDockerAdapter(".", ".", ".", ".", "nginx")
        instance = {"public_id": "target"}
        self.assertTrue(adapter.supports("batch_set_model_provider"))
        with patch.object(adapter, "restart", return_value=(0, "")) as restart:
            self.assertEqual(adapter.set_model_provider(instance, "gpustack", "gpustack/qwen")[0], 0)
            self.defaults.assert_called_once_with(adapter, instance, "qwen")
            restart.assert_called_once_with(instance)
            restart.reset_mock()
            self.defaults.return_value = (1, "profile failed")
            self.assertEqual(adapter.set_model_provider(instance, "gpustack", "qwen"), (1, "profile failed"))
            restart.assert_not_called()

    def test_image_sets_script_permissions_for_both_runtime_users(self):
        dockerfile = (Path(__file__).resolve().parents[1] / "templates/deepseek-harness/Dockerfile").read_text()
        for name in ("gateway", "start"):
            self.assertIn("COPY --chmod=0644 " + name + ".mjs /opt/harness-" + name + ".mjs", dockerfile)

    def test_private_runtime_preserves_workspace_on_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            root = Path(tmp) / "instance"
            instance = {"public_id": "11111111-1111-4111-8111-111111111111", "legacy_user_id": "alice", "runtime_identifier": "deepseek-harness_alice", "data_path": str(root)}
            with patch.object(adapter, "_allocate_port", return_value=41234), patch("instance_adapters.os.chown"), patch.object(
                adapter, "run_command", return_value=(0, "")
            ) as run, patch.object(adapter, "configure_ingress", return_value=(0, "")):
                self.assertEqual(adapter.create(instance, False)[0], 0)
                launch = run.call_args_list[2][0][0]
                self.assertTrue(launch[launch.index("--network") + 1].startswith("openclaw-user-"))
                self.assertEqual(launch[-1], "openclaw-manager/deepseek-harness:0.2.2-rc.5")
                marker = root / "workspace" / "keep"
                marker.write_text("mine")
                adapter.delete(instance)
                self.assertEqual(adapter.restore(instance)[0], 0)
                self.assertEqual(marker.read_text(), "mine")
                self.assertIn(launch, [call[0][0] for call in run.call_args_list])
                self.assertEqual(adapter.create(instance, False, version="latest")[0], 1)
            with patch.object(OpenClawDockerAdapter, "logs", return_value="/?token=secret"):
                self.assertNotIn("secret", adapter.logs(instance))

    def test_dedicated_listener_publishes_only_tls_and_preserves_root_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            instance = dict(port=41234, data_path=tmp, public_id="11111111-1111-4111-8111-111111111111",
                            runtime_identifier="deepseek-harness_alice")
            with patch.object(adapter, "run_command", side_effect=[(1, "No such object"), (0, "created"), (0, "valid")]) as run:
                self.assertEqual(adapter._dedicated_ingress(instance)[0], 0)
            args = run.call_args_list[1].args[0]
            self.assertEqual(args[args.index("-p") + 1], "41234:443")
            conf = (Path(tmp) / "https.conf").read_text()
            self.assertIn("http://deepseek-harness_alice-ingress:3081", conf)
            self.assertNotIn("rewrite", conf)
            self.assertIn("client_max_body_size 100M", conf)
            self.assertEqual(adapter.access_url(instance), "https://manager.example.test:41234/")

    def test_cleanup_preserves_data_and_tolerates_missing_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            marker = Path(tmp) / "retained"
            marker.write_text("user data")
            instance = dict(public_id="11111111-1111-4111-8111-111111111111", status="failed", runtime_identifier="deepseek-harness_alice", data_path=tmp)
            with patch.object(adapter, "run_command", return_value=(1, "Error: No such container: x")), patch.object(adapter, "reload_nginx", return_value=(0, "")):
                self.assertEqual(adapter.cleanup_failed(instance)[0], 0)
            with patch.object(adapter, "run_command", return_value=(1, "permission denied")):
                self.assertNotEqual(adapter.cleanup_failed(instance)[0], 0)
            instance["status"] = "active"
            with patch.object(adapter, "run_command") as run:
                self.assertNotEqual(adapter.cleanup_failed(instance)[0], 0)
                run.assert_not_called()
            self.assertEqual(marker.read_text(), "user data")


    def test_missing_image_does_not_create_state_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            root = Path(tmp) / "new-instance"
            with patch.object(adapter, "run_command", return_value=(1, "missing")):
                code, message = adapter.create(dict(data_path=str(root)), False)
            self.assertEqual(code, 1)
            self.assertIn("image missing", message)
            self.assertFalse(root.exists())


    def test_ingress_rejects_unsafe_paths_and_preserves_previous_config_on_failure(self):
        from product_capabilities import harness_access_path
        for value in ("admin", "auth", "../other", "alice.conf", "_private"):
            with self.assertRaises(ValueError):
                harness_access_path(value)
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            instance = dict(public_id="11111111-1111-4111-8111-111111111111",
                            legacy_user_id="alice", runtime_identifier="deepseek-harness_alice")
            instance["data_path"] = tmp
            (Path(tmp) / ".managed-defaults").write_bytes(adapter.PROFILE_REVISION)
            conf = adapter.ingress_conf(instance)
            conf.parent.mkdir()
            conf.write_text("previous")
            env = "/deepseek-harness_alice-ingress"
            with patch.object(adapter, "run_command", side_effect=[(0, env), (0, ""), (0, ""), (0, "")]), patch.object(
                adapter, "reload_nginx", return_value=(1, "bad config")
            ):
                self.assertEqual(adapter.configure_ingress(instance)[0], 1)
            self.assertEqual(conf.read_text(), "previous")

    def test_old_instance_upgrade_rolls_back_without_touching_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            instance = dict(runtime_identifier="old", public_id="11111111-1111-4111-8111-111111111111")
            with patch.object(OpenClawDockerAdapter, "status", return_value="Up"), patch.object(
                adapter, "run_command", return_value=(0, "")
            ) as run, patch.object(adapter, "_launch", return_value=(1, "failed")):
                self.assertEqual(adapter.upgrade_ingress(instance), (1, "failed"))
            commands = [call[0][0] for call in run.call_args_list]
            self.assertIn(["docker", "rename", "old-previous", "old"], commands)
            self.assertIn(["docker", "start", "old"], commands)

    def test_absent_runtime_can_be_deleted_and_data_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            instance = dict(runtime_identifier="missing", public_id="11111111-1111-4111-8111-111111111111")
            instance["data_path"] = tmp
            (Path(tmp) / ".managed-defaults").write_bytes(adapter.PROFILE_REVISION)
            conf = adapter.ingress_conf(instance)
            conf.parent.mkdir()
            conf.write_text("old ingress")
            with patch.object(adapter, "run_command", return_value=(1, "No such container")), patch.object(
                adapter, "reload_nginx", return_value=(0, "")
            ):
                self.assertEqual(adapter.delete(instance)[0], 0)
            self.assertFalse(conf.exists())

    def test_ingress_writes_prefix_stripping_proxy_without_external_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            instance = dict(public_id="11111111-1111-4111-8111-111111111111",
                            legacy_user_id="alice", runtime_identifier="deepseek-harness_alice")
            instance["data_path"] = tmp
            (Path(tmp) / ".managed-defaults").write_bytes(adapter.PROFILE_REVISION)
            env = "/deepseek-harness_alice-ingress"
            with patch.object(adapter, "run_command", side_effect=[(0, env), (0, ""), (0, ""), (0, "")]), patch.object(
                adapter, "reload_nginx", return_value=(0, "")
            ):
                self.assertEqual(adapter.configure_ingress(instance)[0], 0)
            text = adapter.ingress_conf(instance).read_text()
            self.assertIn("location ^~ /alice/", text)
            self.assertIn("location = /alice/api/session/uploadFileBinary {\n        client_max_body_size 100M;", text)
            self.assertIn("rewrite ^/alice/(.*)$ /$1 break", text)
            self.assertIn("http://deepseek-harness_alice-ingress:3081", text)
            self.assertIn("proxy_set_header Host $http_host", text)
            self.assertNotIn("listen", text)
            self.assertEqual(adapter.instance_auth_contract()["edge_authorization"], "uis")

    def test_running_instance_receives_defaults_and_reloads_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            instance = dict(public_id="11111111-1111-4111-8111-111111111111",
                            runtime_identifier="harness", legacy_user_id="alice", data_path=tmp)
            (Path(tmp) / ".managed-defaults").touch()  # Previous releases wrote an empty marker.
            with patch.object(OpenClawDockerAdapter, "status", return_value="Up"), patch.object(
                adapter, "run_command", return_value=(0, "")
            ) as run, patch.object(adapter, "reload_nginx", return_value=(0, "")):
                for _ in range(2):
                    self.assertEqual(adapter.configure_ingress(instance)[0], 0)
            self.defaults.assert_called_once_with(adapter, instance)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(commands.count(["docker", "restart", "harness"]), 1)
            self.assertIn(["docker", "network", "connect", adapter.tenant_network(instance),
                           "openclaw-model-proxy"], commands)

    def test_start_prepares_ingress_before_starting_both_containers(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            instance = dict(runtime_identifier="harness")
            with patch.object(adapter, "configure_ingress", return_value=(1, "migration failed")), patch.object(
                adapter, "run_command"
            ) as run:
                self.assertEqual(adapter.start(instance), (1, "migration failed"))
                run.assert_not_called()
            with patch.object(adapter, "configure_ingress", return_value=(0, "")), patch.object(
                adapter, "run_command", return_value=(0, "")
            ) as run:
                self.assertEqual(adapter.start(instance)[0], 0)
                self.assertEqual([call[0][0] for call in run.call_args_list],
                                 [["docker", "start", "harness"], ["docker", "start", "harness-ingress"]])

    def test_readiness_failure_returns_redacted_logs_before_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = DeepSeekHarnessDockerAdapter(tmp, tmp, tmp, tmp, "nginx")
            root = Path(tmp)
            for name in ("state", "workspace"):
                (root / name).mkdir()
            instance = dict(public_id="11111111-1111-4111-8111-111111111111", legacy_user_id="alice",
                            runtime_identifier="harness", data_path=tmp)
            def command(args, **kwargs):
                if args[:2] == ["docker", "exec"]:
                    return 1, "probe failed"
                if args[:2] == ["docker", "logs"]:
                    return 0, "EACCES /state/profiles\n/?token=private-token"
                return 0, ""
            with patch("instance_adapters.os.chown"), patch.object(adapter, "run_command", side_effect=command):
                code, output = adapter._launch(instance)
            self.assertEqual(code, 1)
            self.assertIn("EACCES /state/profiles", output)
            self.assertNotIn("private-token", output)


class ManagedProxyTests(unittest.TestCase):
    def test_scoped_token_rollback_and_revocation(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = DeepSeekHarnessDockerAdapter(Path(__file__).resolve().parents[1], tmp, tmp, tmp, "nginx")
            instance = dict(legacy_user_id="alice", public_id="11111111-1111-4111-8111-111111111111", data_path=tmp)
            with patch.dict("os.environ", {"MODEL_PROXY_TOKEN_DIR": str(root / "tokens")}):
                token, models = adapter._proxy_files(instance)
                with patch.object(adapter, "run_command", side_effect=[(0, "chat"), (1, "failed")]):
                    self.assertNotEqual(adapter._prepare_defaults(instance)[0], 0)
                    self.assertFalse(token.exists())
                    self.assertFalse(models.exists())
                with patch.object(adapter, "run_command", side_effect=[(0, "chat"), (0, "")]) as run:
                    self.assertEqual(adapter._prepare_defaults(instance)[0], 0)
                    secret = token.read_text().strip()
                    self.assertTrue(secret.startswith("ocm_"))
                    self.assertNotIn(secret, str(run.call_args.args))
                    self.assertEqual(run.call_args.kwargs["env"]["OPENCLAW_MANAGER_MODEL_PROXY_TOKEN"], secret)
                    self.assertEqual(models.read_text(), "chat\n")
                with patch.object(adapter, "reload_nginx", return_value=(0, "")):
                    adapter._remove_ingress(instance)
                self.assertFalse(token.exists())
                self.assertFalse(models.exists())
