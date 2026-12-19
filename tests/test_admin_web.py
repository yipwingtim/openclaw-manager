import csv
import importlib.util
import io
import sys
import types
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch


ROOT_DIR = Path(__file__).resolve().parents[1]
ADMIN_APP = ROOT_DIR / "services" / "manager-web" / "admin_app.py"


def load_admin_app():
    flask = types.ModuleType("flask")

    class FakeFlask:
        def __init__(self, *args, **kwargs):
            self.config = {}

        def get(self, *args, **kwargs):
            return lambda func: func

        post = get

        def before_request(self, func):
            return func

        def context_processor(self, func):
            return func

    flask.Flask = FakeFlask
    flask.Response = lambda body, **kwargs: (body, kwargs)
    flask.redirect = lambda value: value
    flask.render_template = lambda template, **context: (template, context)
    flask.request = types.SimpleNamespace(headers={}, args={}, form={}, files={})
    flask.url_for = lambda endpoint, **kwargs: endpoint

    control_client = types.ModuleType("control_client")

    class ControlError(Exception):
        pass

    control_client.ControlError = ControlError
    control_client.get_admin_metadata = lambda: {}
    control_client.get_activity_snapshots = lambda actor: []
    control_client.get_admin_instance_usage = lambda *args, **kwargs: {}
    control_client.list_admin_instances = lambda: []
    control_client.list_admin_users = lambda: []
    control_client.list_platform_users = lambda **kwargs: {
        "users": [],
        "pagination": {"page": 1, "per_page": 20, "total": 0, "total_pages": 1},
    }
    control_client.update_admin_user_status = lambda *args: {}
    control_client.import_platform_users = lambda *args: {}
    control_client.create_admin_instance = lambda payload: payload
    control_client.create_instance_batch = lambda payload: payload
    control_client.get_instance_batch = lambda request_id: {}
    control_client.create_model_provider_batch = lambda payload: payload
    control_client.get_model_provider_batch = lambda request_id: {}
    control_client.create_device_batch = lambda payload: payload
    control_client.get_device_batch = lambda request_id: {}
    control_client.create_action_batch = lambda payload: payload
    control_client.get_action_batch = lambda request_id: {}
    control_client.create_execution_job = lambda payload: payload
    executor_client = types.ModuleType("executor_client")

    class ExecutorError(Exception):
        pass

    executor_client.ExecutorError = ExecutorError
    executor_client.admin_instance_statuses = lambda actor, instance_ids: []
    executor_client.collect_activity_snapshots = lambda actor, instance_ids: []
    web_common = types.ModuleType("web_common")
    web_common.SESSION_SECRET = "test"
    web_common.require_internal_token = lambda: None
    web_common.require_csrf = lambda: None
    web_common.context = lambda: {}
    web_common.actor = lambda: None
    web_common.auth_provider_health = lambda **kwargs: {"status": "ok"}

    previous = {name: sys.modules.get(name) for name in ("flask", "control_client", "executor_client", "web_common")}
    sys.modules.update(
        flask=flask, control_client=control_client,
        executor_client=executor_client, web_common=web_common,
    )
    spec = importlib.util.spec_from_file_location("manager_admin_web_app", ADMIN_APP)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        for name, value in previous.items():
            if value is None:
                del sys.modules[name]
            else:
                sys.modules[name] = value
    return module


class AdminWebTests(unittest.TestCase):
    def test_csv_download_templates_have_bom_headers_and_one_example(self):
        templates = (
            ("platform_users_uis_template", "platform-users-uis", "user_id,name,email,status"),
            ("platform_users_local_template", "platform-users-local", "username,name,email,password"),
            ("create_instances_template", "create-instances", "owner_identity_type,owner_identity,legacy_user_id,instance_name,product,version,confirm_latest,basic_auth_password,basic_auth_enabled"),
            ("model_provider_template", "model-provider", "user_id,model_provider_id,model_id,model_base_url,model_api_key,model_alias"),
            ("device_approvals_template", "device-approvals", "instance_public_id"),
        )
        for endpoint, filename, header in templates:
            with self.subTest(endpoint=endpoint), patch.object(
                self.admin.web_common, "actor", return_value={"role": "admin"}
            ):
                body, options = getattr(self.admin, endpoint)()
                self.assertTrue(body.encode("utf-8").startswith(b"\xef\xbb\xbf"))
                rows = list(csv.reader(io.StringIO(body.lstrip("\ufeff"))))
                self.assertEqual(rows[0], header.split(","))
                self.assertEqual(len(rows), 2)
                self.assertEqual(len(rows[0]), len(rows[1]))
                self.assertIn(filename + "-template.csv", options["headers"]["Content-Disposition"])
                self.assertIn("text/csv", options["mimetype"])
                if filename == "platform-users-uis":
                    self.assertEqual(rows[1][-1], "disabled")
                if filename == "model-provider":
                    self.assertEqual(rows[1][3:5], ["", ""])

    def test_all_csv_templates_require_admin(self):
        for endpoint in ("platform_users_uis_template", "platform_users_local_template",
                         "create_instances_template", "model_provider_template", "device_approvals_template"):
            for actor in (None, {"role": "user"}):
                with self.subTest(endpoint=endpoint, actor=actor), patch.object(
                    self.admin.web_common, "actor", return_value=actor
                ):
                    response, status = getattr(self.admin, endpoint)()
                    self.assertEqual(status, 403)
                    self.assertEqual(response[1]["message"], "Forbidden")

    def test_platform_config_round_trips_whitelisted_value(self):
        with TemporaryDirectory() as temp_dir:
            config = Path(temp_dir) / "openclaw-manager.env"
            config.write_text("PUBLIC_HOST=test\nHERMES_UPLOAD_MAX_BODY_SIZE=20M\n", encoding="utf-8")
            with patch.object(self.admin, "manager_env_file", return_value=config):
                values, error = self.admin.read_platform_config()
                self.assertEqual((values["HERMES_UPLOAD_MAX_BODY_SIZE"], error), ("20M", ""))
                self.admin.write_platform_config({"HERMES_UPLOAD_MAX_BODY_SIZE": "50M"})
            self.assertIn("HERMES_UPLOAD_MAX_BODY_SIZE=50M\n", config.read_text(encoding="utf-8"))
            self.assertIn("PUBLIC_HOST=test\n", config.read_text(encoding="utf-8"))

    def test_configuration_refresh_job_carries_saved_upload_size(self):
        with patch.object(self.admin.web_common, "actor", return_value={"role": "admin", "public_id": "admin-1"}), patch.object(
            self.admin.request, "form", {"hermes_upload_max_body_size": "60M"}
        ), patch.object(self.admin, "write_platform_config"), patch.dict(self.admin.os.environ, {}), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=[{"product": "hermes", "public_id": "instance-1"}]
        ), patch.object(self.admin.control_client, "create_execution_job", create=True) as create_job:
            self.admin.update_configuration()
        self.assertEqual(create_job.call_args.args[0]["params"], {"hermes_upload_max_body_size": "60M"})

    def test_active_import_pages_link_templates_and_warn_about_examples(self):
        pages = {
            "admin_platform_users.html": ("platform-users-uis", "platform-users-local"),
            "admin_create_instance.html": ("create-instances",),
            "admin_model_provider_batch.html": ("model-provider",),
            "admin_device_approvals.html": ("device-approvals",),
        }
        for page, names in pages.items():
            source = (ROOT_DIR / "services/manager-web/templates" / page).read_text()
            for name in names:
                self.assertIn(f'href="/admin/templates/{name}.csv"', source)
            self.assertIn("请替换或删除后再导入", source)

    def test_create_template_marks_hermes_basic_auth_as_not_required(self):
        template = (
            ROOT_DIR / "services" / "manager-web" / "templates"
            / "admin_create_instance.html"
        ).read_text(encoding="utf-8")

        self.assertIn("Hermes 使用 campus-uis-bridge，不需要 Basic Auth 密码", template)
        self.assertIn("password.required = !hermes", template)

    @classmethod
    def setUpClass(cls):
        cls.admin = load_admin_app()

    def test_egress_admin_and_csv_forwarding(self):
        actor = {"public_id": "admin-1", "role": "admin"}
        with patch.object(self.admin.web_common, "actor", return_value={"role": "user"}):
            self.assertEqual(self.admin.egress_page()[1], 403)
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "admin_egress", create=True, return_value={"instances": []}
        ) as client, patch.object(self.admin.request, "method", "GET", create=True):
            self.assertEqual(self.admin.egress_page()[0], "admin_egress.html")
            client.assert_called_once_with("admin-1", None)
            self.admin.request.method = "POST"
            form = types.SimpleNamespace(to_dict=lambda: dict(action="import", revision="2", csrf_token="secret"))
            with patch.object(self.admin.request, "form", form), patch.object(
                self.admin.request, "files", {"csv": io.BytesIO(b"\xef\xbb\xbfname,level,kind,value")}
            ):
                self.admin.egress_page()
                client.assert_called_with("admin-1", dict(action="import", revision="2", csv="name,level,kind,value"))
            with patch.object(self.admin.request, "form", form), patch.object(
                self.admin.request, "files", {"csv": io.BytesIO(b"\xff")}
            ):
                self.assertEqual(self.admin.egress_page()[1], 400)

    def test_admin_metadata_renders_empty_summary_when_control_fails(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client,
            "get_admin_metadata",
            side_effect=self.admin.control_client.ControlError("control unavailable"),
        ):
            template, context = self.admin.metadata()

        self.assertEqual(template, "admin_metadata.html")
        self.assertEqual(context["error"], "control unavailable")
        self.assertEqual(context["counts"], {})
        self.assertEqual(context["overview"]["runtime"], {
            "running": 0, "stopped": 0, "unknown": 0,
        })
        self.assertEqual(context["instances"], [])
        self.assertEqual(context["operations"], [])

    def test_instance_usage_passes_date_filters_and_pagination(self):
        actor = {"public_id": "admin-1", "role": "admin"}
        usage = {
            "instance": {"public_id": "instance-1", "instance_name": "One"},
            "summary": {"request_count": 25, "input_tokens": 1,
                        "output_tokens": 2, "total_tokens": 3},
            "events": [{"id": 11}],
            "pagination": {"page": 2, "per_page": 10, "total": 25,
                           "total_pages": 3},
        }
        self.admin.request.args = {
            "start": "2026-09-01", "end": "2026-09-27",
            "page": "2", "per_page": "10",
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_admin_instance_usage", return_value=usage
        ) as get_usage:
            template, context = self.admin.instance_usage_page("instance-1")

        get_usage.assert_called_once_with(
            "instance-1", start="2026-09-01", end="2026-09-27",
            page=2, per_page=10,
        )
        self.assertEqual(template, "admin_usage.html")
        self.assertEqual(context["pagination"]["start"], 11)
        self.assertEqual(context["pagination"]["end"], 20)
        self.assertTrue(context["pagination"]["has_next"])

    def test_admin_metadata_adds_runtime_summary_in_bounded_batches(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        instance_ids = [f"instance-{index}" for index in range(101)]
        summary = {
            "counts": {"operation_records": 0},
            "overview": {
                "users": {}, "identities": {}, "instances": {"products": {}},
                "activity": {},
            },
            "instance_public_ids": instance_ids,
            "instances": [], "operations": [],
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_admin_metadata", return_value=summary
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses",
            side_effect=lambda _, ids: [
                {"instance_public_id": value, "status": "running"}
                for value in ids
            ],
        ) as statuses:
            template, context = self.admin.metadata()

        self.assertEqual(template, "admin_metadata.html")
        self.assertEqual([len(call[0][1]) for call in statuses.call_args_list], [100, 1])
        self.assertEqual(context["overview"]["runtime"], {
            "running": 101, "stopped": 0, "unknown": 0,
        })

    def test_admin_metadata_keeps_summary_when_runtime_status_fails(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        summary = {
            "counts": {},
            "overview": {
                "users": {"total": 2}, "identities": {},
                "instances": {"products": {}}, "activity": {},
            },
            "instance_public_ids": ["instance-1"],
            "instances": [], "operations": [],
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_admin_metadata", return_value=summary
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses",
            side_effect=self.admin.executor_client.ExecutorError("executor unavailable"),
        ):
            _, context = self.admin.metadata()

        self.assertEqual(context["overview"]["users"]["total"], 2)
        self.assertEqual(context["overview"]["runtime"]["unknown"], 1)
        self.assertIn("executor unavailable", context["error"])

    def test_admin_metadata_counts_missing_runtime_status_as_unknown(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        summary = {
            "counts": {},
            "overview": {
                "users": {}, "identities": {},
                "instances": {"products": {}}, "activity": {},
            },
            "instance_public_ids": ["instance-1", "instance-2"],
            "instances": [], "operations": [],
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_admin_metadata", return_value=summary
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses", return_value=[
                {"instance_public_id": "instance-1", "status": "running"},
            ],
        ):
            _, context = self.admin.metadata()

        self.assertEqual(context["overview"]["runtime"], {
            "running": 1, "stopped": 0, "unknown": 1,
        })

    def test_admin_metadata_preserves_successful_batches_when_one_fails(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        instance_ids = [f"instance-{index}" for index in range(101)]
        summary = {
            "counts": {},
            "overview": {
                "users": {}, "identities": {},
                "instances": {"products": {}}, "activity": {},
            },
            "instance_public_ids": instance_ids,
            "instances": [], "operations": [],
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_admin_metadata", return_value=summary
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses", side_effect=[
                [
                    {"instance_public_id": value, "status": "running"}
                    for value in instance_ids[:100]
                ],
                self.admin.executor_client.ExecutorError("last batch unavailable"),
            ],
        ):
            _, context = self.admin.metadata()

        self.assertEqual(context["overview"]["runtime"], {
            "running": 100, "stopped": 0, "unknown": 1,
        })
        self.assertIn("last batch unavailable", context["error"])

    def test_activity_page_filters_snapshots_without_exposing_details(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        snapshots = [{
            "instance_public_id": "instance-1", "instance_name": "Alice Lab",
            "owner_username": "alice", "owner_display_name": "张三",
            "owner_uis_user_id": "uis-12345",
            "product": "hermes", "metrics": {
                "sessions": 2, "last_activity_at_s": 1785557569.2623322,
            }, "status": "success",
        }, {
            "instance_public_id": "instance-2", "instance_name": "Bob Lab",
            "owner_username": "bob", "owner_display_name": None,
            "product": "openclaw", "metrics": {}, "status": None,
        }]
        self.admin.request.args = {"product": "hermes", "q": "uis-12345"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_activity_snapshots", return_value=snapshots
        ) as get_snapshots, patch.object(
            self.admin.executor_client, "admin_instance_statuses",
            return_value=[
                {"instance_public_id": "instance-1", "status": "running"},
                {"instance_public_id": "instance-2", "status": "stopped"},
            ],
        ):
            template, context = self.admin.activity_page()
        self.assertEqual(template, "admin_activity.html")
        self.assertEqual([item["instance_public_id"] for item in context["snapshots"]], ["instance-1"])
        self.assertEqual(context["status_filter"], "running")
        self.assertIn(
            ("last_activity_at_s", "2026-08-01 12:12:49"),
            context["snapshots"][0]["metric_items"],
        )
        self.assertEqual(
            self.admin.activity_metric_items({"last_activity_at_ms": 1785557569262})[0],
            ("last_activity_at_ms", "2026-08-01 12:12:49"),
        )
        get_snapshots.assert_called_once_with("admin-1")
        source = (ROOT_DIR / "services" / "manager-web" / "templates" / "admin_activity.html").read_text(encoding="utf-8")
        for sensitive in ("prompt", "reasoning", "tool_name", "filename", "source_cursor"):
            self.assertNotIn(sensitive, source.lower())
        self.assertIn("UIS user_id", source)
        self.assertIn("snapshot.owner_uis_user_id", source)

    def test_activity_collection_batches_instance_ids(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        instances = [
            {"public_id": f"instance-{index}", "status": "active"}
            for index in range(101)
        ]
        self.admin.request.form = {"status": "all"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.executor_client, "collect_activity_snapshots",
            side_effect=lambda _, ids: [
                {"instance_public_id": value, "status": "success"} for value in ids
            ],
        ) as collect, patch.object(self.admin, "url_for", return_value="activity-url"):
            response = self.admin.collect_activity()
        self.assertEqual(response, "activity-url")
        self.assertEqual([len(call[0][1]) for call in collect.call_args_list], [100, 1])

    def test_activity_page_filters_stopped_instances_and_paginates(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        snapshots = [
            {
                "instance_public_id": f"instance-{index}",
                "instance_name": f"Instance {index:02d}", "owner_username": "owner",
                "owner_display_name": None, "product": "openclaw", "metrics": {},
                "status": None,
            }
            for index in range(1, 26)
        ]
        self.admin.request.args = {"status": "stopped", "page": "2", "per_page": "10"}
        statuses = [
            {"instance_public_id": item["instance_public_id"], "status": "stopped"}
            for item in snapshots
        ]
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_activity_snapshots", return_value=snapshots
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses", return_value=statuses
        ):
            _, context = self.admin.activity_page()

        self.assertEqual(len(context["snapshots"]), 10)
        self.assertEqual(context["snapshots"][0]["instance_public_id"], "instance-11")
        self.assertEqual(context["status_filter"], "stopped")
        self.assertEqual(context["pagination"]["page"], 2)
        self.assertEqual(context["pagination"]["total"], 25)

    def test_activity_collection_defaults_to_running_instances(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        instances = [
            {"public_id": "instance-1", "status": "active"},
            {"public_id": "instance-2", "status": "active"},
        ]
        self.admin.request.form = {}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses", return_value=[
                {"instance_public_id": "instance-1", "status": "running"},
                {"instance_public_id": "instance-2", "status": "stopped"},
            ],
        ), patch.object(
            self.admin.executor_client, "collect_activity_snapshots",
            return_value=[{"instance_public_id": "instance-1", "status": "success"}],
        ) as collect, patch.object(self.admin, "url_for", return_value="activity-url"):
            self.admin.collect_activity()

        collect.assert_called_once_with("admin-1", ["instance-1"])

    def test_activity_collection_can_target_one_instance(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"instance_public_id": "instance-2"}
        instances = [
            {"public_id": "instance-1", "status": "active"},
            {"public_id": "instance-2", "status": "active"},
        ]
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.executor_client, "collect_activity_snapshots",
            return_value=[{"instance_public_id": "instance-2", "status": "success"}],
        ) as collect, patch.object(self.admin, "url_for", return_value="activity-url"):
            response = self.admin.collect_activity()
        self.assertEqual(response, "activity-url")
        collect.assert_called_once_with("admin-1", ["instance-2"])

    def test_admin_instances_filters_searches_and_paginates(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        instances = [
            {
                "public_id": f"instance-{index}", "legacy_user_id": f"user-{index}",
                "instance_name": f"Instance {index:02d}", "product": "openclaw",
                "status": "deleted" if index == 25 else "active",
            }
            for index in range(1, 26)
        ]
        self.admin.request.args = {
            "status": "running", "q": "instance", "page": "2", "per_page": "10",
        }
        statuses = [
            {"instance_public_id": item["public_id"], "status": "running"}
            for item in instances if item["status"] != "deleted"
        ]
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses", return_value=statuses
        ):
            template, context = self.admin.instances()

        self.assertEqual(template, "admin_instances.html")
        self.assertEqual(len(context["instances"]), 10)
        self.assertEqual(context["pagination"]["page"], 2)
        self.assertEqual(context["pagination"]["total"], 24)
        self.assertEqual(context["status_filter"], "running")
        self.assertEqual(context["query"], "instance")

    def test_admin_instances_filters_by_product(self):
        instances = [
            {"public_id": "openclaw-1", "instance_name": "OpenClaw", "product": "openclaw", "status": "active", "runtime_status": "running"},
            {"public_id": "hermes-1", "instance_name": "Hermes", "product": "hermes", "status": "active", "runtime_status": "running"},
        ]
        self.admin.request.args = {"status": "all", "product": "hermes"}

        context = self.admin.instance_list_context(instances)

        self.assertEqual(context["product_filter"], "hermes")
        self.assertEqual([item["public_id"] for item in context["instances"]], ["hermes-1"])

    def test_failed_instance_cleanup_button_uses_product_capability(self):
        template = (ADMIN_APP.parent / "templates" / "admin_instances.html").read_text()
        self.assertIn('instance.status == "failed" and "cleanup_failed" in instance.capabilities', template)

    def test_admin_instances_template_preserves_table_and_collapses_extra_actions(self):
        template = (
            ROOT_DIR / "services" / "manager-web" / "templates" / "admin_instances.html"
        ).read_text(encoding="utf-8")

        self.assertIn("data-instance-table", template)
        self.assertIn("select-current-page", template)
        self.assertIn('not instances|selectattr("status", "ne", "deleted")|list', template)
        self.assertIn("data-instance-actions", template)
        self.assertIn('(\"hermes\", \"Hermes\"), (\"evoscientist\", \"EvoScientist\")', template)
        self.assertIn("product={{ product_filter }}", template)
        self.assertIn("显示 {{ pagination.start }}-{{ pagination.end }}", template)
        self.assertIn("<th>访问认证</th><th>操作</th>", template)
        self.assertIn("{% block page_shell_class %}page-shell-wide{% endblock %}", template)
        self.assertIn("data-table-scroll-top", template)
        self.assertIn("data-table-scroll-body", template)

    def test_admin_instances_shortens_evoscientist_digest_in_version_column(self):
        template = (
            ROOT_DIR / "services" / "manager-web" / "templates" / "admin_instances.html"
        ).read_text(encoding="utf-8")

        self.assertIn('instance.product == "evoscientist"', template)
        self.assertIn('instance.version.startswith("sha256:")', template)
        self.assertIn('title="{{ instance.version }}"', template)
        self.assertIn('{{ instance.version[:21] }}…', template)

    def test_activity_page_shortens_source_digest(self):
        template = (
            ROOT_DIR / "services" / "manager-web" / "templates" / "admin_activity.html"
        ).read_text(encoding="utf-8")

        self.assertIn('snapshot.source_version.startswith("sha256:")', template)
        self.assertIn('title="{{ snapshot.source_version }}"', template)
        self.assertIn('{{ snapshot.source_version[:21] }}…', template)
        self.assertIn("{% block page_shell_class %}page-shell-wide{% endblock %}", template)
        self.assertIn("data-table-scroll-top", template)
        self.assertIn("data-table-scroll-body", template)

    def test_base_template_synchronizes_wide_table_scrollbars(self):
        template = (
            ROOT_DIR / "services" / "manager-web" / "templates" / "base.html"
        ).read_text(encoding="utf-8")

        self.assertIn(".page-shell-wide", template)
        self.assertIn("document.querySelectorAll('[data-table-scroll-top]')", template)
        self.assertIn("body.scrollLeft = top.scrollLeft", template)
        self.assertIn("top.scrollLeft = body.scrollLeft", template)
        self.assertIn("top.hidden = body.scrollWidth <= body.clientWidth", template)

    def test_admin_instances_fetches_runtime_statuses_in_bounded_batches(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        instances = [
            {"public_id": f"instance-{index}", "instance_name": str(index),
             "product": "openclaw", "status": "active"}
            for index in range(101)
        ]
        self.admin.request.args = {"status": "all"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.executor_client, "admin_instance_statuses", return_value=[]
        ) as statuses:
            self.admin.instances()

        self.assertEqual([len(call[0][1]) for call in statuses.call_args_list], [100, 1])

    def test_admin_sidebar_calls_model_provider_page_model_settings(self):
        template = (ROOT_DIR / "services" / "manager-web" / "templates" / "base.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("<span>模型设置</span>", template)
        self.assertNotIn("<span>模型供应商</span>", template)

    def test_auth_provider_page_is_admin_only_and_supports_explicit_probe(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        health = {"provider": "campus-uis", "status": "ok"}
        self.admin.request.args = {"probe": "true"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.web_common, "auth_provider_health", return_value=health
        ) as provider_health:
            template, context = self.admin.auth_provider_page()

        self.assertEqual(template, "admin_auth_provider.html")
        self.assertEqual(context["health"], health)
        provider_health.assert_called_once_with(probe=True)

    def test_auth_provider_page_rejects_non_admin(self):
        with patch.object(self.admin.web_common, "actor", return_value=None):
            response = self.admin.auth_provider_page()

        self.assertEqual(response[1], 403)

    def test_authenticated_sidebar_always_shows_logout_button(self):
        template = (ROOT_DIR / "services" / "manager-web" / "templates" / "base.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('{% if current_user %}', template)
        self.assertNotIn('current_user and auth_provider == "local"', template)
        self.assertIn("退出登录", template)

    def test_admin_metadata_is_in_the_admin_sidebar(self):
        template = (ROOT_DIR / "services" / "manager-web" / "templates" / "base.html").read_text(
            encoding="utf-8"
        )
        admin_nav = template.split('{% if show_admin_instance_nav %}', 1)[1].split(
            '{% if show_global_admin_nav %}', 1
        )[0]
        self.assertIn('href="/admin/metadata"', admin_nav)
        self.assertIn("平台总览", admin_nav)
        self.assertNotIn('元数据与操作记录', (
            ROOT_DIR / "services" / "manager-web" / "templates" / "admin_instances.html"
        ).read_text(encoding="utf-8"))

    def test_platform_users_filters_by_provider_status_and_name(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        users = [
            {
                "public_id": "user-1", "username": "uis-alice", "display_name": "张三",
                "role": "user", "status": "active",
                "uis_user_id": "uis-123",
                "identity_providers": ["campus-uis"], "provisioning_source": "uis-import",
            },
            {
                "public_id": "user-2", "username": "local-bob", "display_name": "李四",
                "role": "user", "status": "disabled",
                "uis_user_id": None,
                "identity_providers": ["local"], "provisioning_source": "local",
            },
        ]
        pagination = {"page": 2, "per_page": 10, "total": 12, "total_pages": 2}
        self.admin.request.args = {
            "provider": "campus-uis", "status": "active", "q": "uis-123",
            "page": "2", "per_page": "10",
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_platform_users",
            return_value={"users": users[:1], "pagination": pagination},
        ) as list_users:
            template, context = self.admin.platform_users()

        self.assertEqual(template, "admin_platform_users.html")
        self.assertEqual([user["public_id"] for user in context["users"]], ["user-1"])
        self.assertEqual(context["actor_public_id"], "admin-1")
        self.assertEqual(context["pagination"]["start"], 11)
        list_users.assert_called_once_with(
            provider="campus-uis", status="active", query="uis-123", page=2, per_page=10
        )

    def test_platform_user_status_update_includes_admin_actor(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"status": "disabled"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "update_admin_user_status"
        ) as update_status, patch.object(
            self.admin, "url_for", return_value="platform-users-url"
        ):
            response = self.admin.update_platform_user_status("user-1")

        self.assertEqual(response, "platform-users-url")
        update_status.assert_called_once_with("admin-1", "user-1", "disabled")

    def test_platform_user_import_parses_local_csv_and_includes_admin_actor(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"provider": "local"}
        self.admin.request.files = {
            "input_csv": types.SimpleNamespace(
                read=lambda: "username,name,email,password\nalice,张三,, long-password \n".encode()
            )
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "import_platform_users",
            return_value={"created": 1, "updated": 0},
        ) as import_users, patch.object(
            self.admin, "url_for", side_effect=lambda endpoint, **kwargs: (endpoint, kwargs)
        ):
            response = self.admin.import_platform_users()

        self.assertEqual(response[0], "platform_users")
        self.assertEqual(response[1]["imported"], "created=1 updated=0")
        import_users.assert_called_once_with(
            "admin-1", "local",
            [{"username": "alice", "name": "张三", "email": "", "password": " long-password "}],
        )

    def test_platform_user_import_rejects_wrong_csv_columns_before_control(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"provider": "campus-uis"}
        self.admin.request.files = {
            "input_csv": types.SimpleNamespace(read=lambda: b"username,name\nalice,Alice\n")
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "import_platform_users"
        ) as import_users, patch.object(
            self.admin, "url_for", side_effect=lambda endpoint, **kwargs: (endpoint, kwargs)
        ):
            response = self.admin.import_platform_users()

        self.assertIn("CSV missing required columns", response[1]["error"])
        import_users.assert_not_called()

    def test_platform_user_import_rejects_rows_with_extra_values(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"provider": "campus-uis"}
        self.admin.request.files = {
            "input_csv": types.SimpleNamespace(
                read=lambda: b"user_id,name,email,status\n1,Alice,,active,extra\n"
            )
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "import_platform_users"
        ) as import_users, patch.object(
            self.admin, "url_for", side_effect=lambda endpoint, **kwargs: (endpoint, kwargs)
        ):
            response = self.admin.import_platform_users()

        self.assertEqual(response[1]["error"], "row 2: too many columns")
        import_users.assert_not_called()

    def test_platform_user_import_rejects_empty_or_oversized_csv(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        for body, expected in [
            (b"user_id,name,email,status\n", "CSV must contain 1 to 100 rows"),
            (
                b"user_id,name,email,status\n" + b"1,Alice,,active\n" * 101,
                "CSV must contain 1 to 100 rows",
            ),
        ]:
            self.admin.request.form = {"provider": "campus-uis"}
            self.admin.request.files = {
                "input_csv": types.SimpleNamespace(read=lambda body=body: body)
            }
            with self.subTest(expected=expected), patch.object(
                self.admin.web_common, "actor", return_value=actor
            ), patch.object(
                self.admin.control_client, "import_platform_users"
            ) as import_users, patch.object(
                self.admin, "url_for", side_effect=lambda endpoint, **kwargs: (endpoint, kwargs)
            ):
                response = self.admin.import_platform_users()
            self.assertEqual(response[1]["error"], expected)
            import_users.assert_not_called()

    def test_platform_user_import_requires_admin(self):
        self.admin.request.form = {"provider": "campus-uis"}
        self.admin.request.files = {}
        with patch.object(
            self.admin.web_common, "actor",
            return_value={"public_id": "user-1", "role": "user"},
        ):
            response, status = self.admin.import_platform_users()

        self.assertEqual(status, 403)
        self.assertEqual(response[1]["message"], "Forbidden")

    def test_platform_users_navigation_and_template_hide_identity_details(self):
        base = (ROOT_DIR / "services" / "manager-web" / "templates" / "base.html").read_text(
            encoding="utf-8"
        )
        template = (
            ROOT_DIR / "services" / "manager-web" / "templates" / "admin_platform_users.html"
        ).read_text(encoding="utf-8")

        self.assertIn('href="/admin/platform-users"', base)
        self.assertIn("UIS user_id", template)
        self.assertIn('action="/admin/platform-users/import"', template)
        self.assertIn('enctype="multipart/form-data"', template)
        self.assertIn("user_id,name,email,status", template)
        self.assertIn("username,name,email,password", template)
        self.assertIn("pagination.next_page", template)
        for sensitive_name in ("user.subject", "profile_json", "password_hash", "access_token"):
            self.assertNotIn(sensitive_name, template.lower())

    def test_admin_create_instance_does_not_load_all_users(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.args = {}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_users"
        ) as list_users:
            template, context = self.admin.create_instance_page()

        self.assertEqual(template, "admin_create_instance.html")
        self.assertNotIn("users", context)
        list_users.assert_not_called()

    def test_create_status_refresh_stays_on_page_during_proxy_restart(self):
        template = (
            ROOT_DIR
            / "services"
            / "manager-web"
            / "templates"
            / "admin_create_instance.html"
        ).read_text(encoding="utf-8")

        self.assertEqual(
            template.count('<a class="btn btn-oc" data-status-refresh'), 2
        )
        self.assertIn("event.preventDefault()", template)
        self.assertIn("fetch(link.href", template)

    def test_create_status_refresh_polls_running_jobs_every_two_seconds(self):
        template = (
            ROOT_DIR
            / "services"
            / "manager-web"
            / "templates"
            / "admin_create_instance.html"
        ).read_text(encoding="utf-8")

        self.assertIn('data-auto-refresh="true"', template)
        self.assertIn('selectattr("status", "in", ["queued", "running"])', template)
        self.assertIn("scheduleRefresh(2000)", template)
        self.assertIn("new AbortController()", template)
        self.assertIn("controller.abort()", template)
        self.assertIn("bindStatusRefresh()", template)

    def test_admin_create_instance_submits_structured_payload(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {
            "owner_identity_type": "campus-uis",
            "owner_identity": "12345",
            "legacy_user_id": "alice-instance",
            "instance_name": "Alice instance",
            "basic_auth_enabled": "true",
            "basic_auth_password": "secret",
        }
        result = {
            "instance": {"public_id": "instance-1"},
            "job": {"request_id": "create-1"},
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_admin_instance", return_value=result
        ) as create_instance, patch.object(
            self.admin, "url_for", return_value="job-url"
        ) as url_for:
            response = self.admin.create_instance()

        self.assertEqual(response, "job-url")
        self.assertEqual(
            create_instance.call_args[0][0],
            {
                "request_id": create_instance.call_args[0][0]["request_id"],
                "actor_user_public_id": "admin-1",
                "owner_identity_type": "campus-uis",
                "owner_identity": "12345",
                "legacy_user_id": "alice-instance",
                "instance_name": "Alice instance",
                "product": "openclaw",
                "basic_auth_enabled": True,
                "basic_auth_password": "secret",
            },
        )
        self.assertTrue(create_instance.call_args[0][0]["request_id"].startswith("instance-create-"))
        url_for.assert_called_once_with("create_instance_job", request_id="create-1")

    def test_admin_creates_hermes_without_basic_auth_fields(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {
            "owner_identity_type": "campus-uis",
            "owner_identity": "12345",
            "legacy_user_id": "alice-hermes",
            "instance_name": "Alice Hermes",
            "product": "hermes",
        }
        result = {"job": {"request_id": "create-hermes-1"}}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_admin_instance", return_value=result
        ) as create_instance, patch.object(self.admin, "url_for", return_value="job-url"):
            response = self.admin.create_instance()

        self.assertEqual(response, "job-url")
        payload = create_instance.call_args[0][0]
        self.assertNotIn("basic_auth_enabled", payload)
        self.assertNotIn("basic_auth_password", payload)

    def test_admin_batch_create_resolves_owner_and_submits_rows(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(read=lambda: (
            b"owner_username,legacy_user_id,instance_name,basic_auth_password,basic_auth_enabled\n"
            b"alice,alice-one,Alice One,secret,true\n"
        ))
        self.admin.request.files = {"input_csv": upload}
        users = [{"public_id": "user-1", "username": "alice", "status": "active"}]
        result = {"parent": {"request_id": "batch-1"}, "children": []}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_users", return_value=users
        ), patch.object(
            self.admin.control_client, "create_instance_batch", return_value=result
        ) as create_batch, patch.object(
            self.admin, "url_for", return_value="batch-url"
        ) as url_for:
            response = self.admin.create_instance_batch()

        payload = create_batch.call_args[0][0]
        self.assertEqual(payload["actor_user_public_id"], "admin-1")
        self.assertTrue(payload["request_id"].startswith("instance-batch-"))
        self.assertEqual(payload["instances"], [{
            "owner_user_public_id": "user-1",
            "legacy_user_id": "alice-one",
            "instance_name": "Alice One",
            "product": "openclaw",
            "basic_auth_enabled": True,
            "basic_auth_password": "secret",
        }])
        self.assertEqual(response, "batch-url")
        url_for.assert_called_once_with(
            "create_instance_batch_job", request_id="batch-1"
        )

    def test_admin_batch_create_submits_hermes_and_evoscientist_rows(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(read=lambda: (
            b"owner_username,legacy_user_id,instance_name,product,version,confirm_latest,basic_auth_password,basic_auth_enabled\n"
            b"alice,alice-hermes,Alice Hermes,hermes,v2026.7.20,false,,\n"
            b"alice,alice-evo,Alice Evo,evoscientist,latest,true,e-secret,true\n"
        ))
        self.admin.request.files = {"input_csv": upload}
        users = [{"public_id": "user-1", "username": "alice", "status": "active"}]
        result = {"parent": {"request_id": "batch-1"}, "children": []}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_users", return_value=users
        ), patch.object(
            self.admin.control_client, "create_instance_batch", return_value=result
        ) as create_batch, patch.object(
            self.admin, "url_for", return_value="batch-url"
        ):
            response = self.admin.create_instance_batch()

        self.assertEqual(response, "batch-url")
        self.assertEqual(
            create_batch.call_args[0][0]["instances"],
            [
                {
                    "owner_user_public_id": "user-1",
                    "legacy_user_id": "alice-hermes",
                    "instance_name": "Alice Hermes",
                    "product": "hermes",
                    "version": "v2026.7.20",
                    "confirm_latest": False,
                },
                {
                    "owner_user_public_id": "user-1",
                    "legacy_user_id": "alice-evo",
                    "instance_name": "Alice Evo",
                    "product": "evoscientist",
                    "version": "latest",
                    "confirm_latest": True,
                    "basic_auth_enabled": True,
                    "basic_auth_password": "e-secret",
                },
            ],
        )

    def test_admin_batch_create_submits_owner_identities_without_listing_users(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(read=lambda: (
            b"owner_identity_type,owner_identity,legacy_user_id,instance_name,product,version,confirm_latest,basic_auth_password,basic_auth_enabled\n"
            b"local,alice,alice-hermes,Alice Hermes,hermes,,false,,\n"
            b"campus-uis,12345,alice-evo,Alice Evo,evoscientist,latest,true,e-secret,true\n"
        ))
        self.admin.request.files = {"input_csv": upload}
        result = {"parent": {"request_id": "batch-1"}, "children": []}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_users"
        ) as list_users, patch.object(
            self.admin.control_client, "create_instance_batch", return_value=result
        ) as create_batch, patch.object(
            self.admin, "url_for", return_value="batch-url"
        ):
            response = self.admin.create_instance_batch()

        self.assertEqual(response, "batch-url")
        list_users.assert_not_called()
        self.assertEqual(create_batch.call_args[0][0]["instances"], [
            {
                "owner_identity_type": "local", "owner_identity": "alice",
                "legacy_user_id": "alice-hermes", "instance_name": "Alice Hermes",
                "product": "hermes", "confirm_latest": False,
            },
            {
                "owner_identity_type": "campus-uis", "owner_identity": "12345",
                "legacy_user_id": "alice-evo", "instance_name": "Alice Evo",
                "product": "evoscientist", "version": "latest",
                "basic_auth_enabled": True, "basic_auth_password": "e-secret",
                "confirm_latest": True,
            },
        ])

    def test_admin_model_provider_batch_discards_legacy_api_key(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(read=lambda: (
            b"user_id,model_provider_id,model_id,model_base_url,model_api_key,model_alias\n"
            b"alice,openai,openai/gpt-5,https://models.example/v1,legacy-secret,GPT-5\n"
        ))
        self.admin.request.files = {"input_csv": upload}
        instances = [{
            "public_id": "instance-1", "legacy_user_id": "alice", "status": "active",
            "capabilities": ["batch_set_model_provider"],
        }]
        result = {"parent": {"request_id": "batch-1"}, "children": []}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.control_client, "create_model_provider_batch", return_value=result
        ) as create_batch, patch.object(
            self.admin, "url_for", return_value="batch-url"
        ):
            response = self.admin.create_model_provider_batch()

        payload = create_batch.call_args[0][0]
        self.assertEqual(response, "batch-url")
        self.assertEqual(payload["instances"], [{
            "instance_public_id": "instance-1",
            "model_provider_id": "openai",
            "model_id": "openai/gpt-5",
            "model_base_url": "https://models.example/v1",
            "model_alias": "GPT-5",
        }])
        self.assertNotIn("legacy-secret", repr(payload))

    def test_admin_model_provider_batch_rejects_instance_without_capability(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(read=lambda: (
            b"user_id,model_provider_id,model_id,model_base_url,model_api_key,model_alias\n"
            b"alice,gpustack,qwen3.6-35b,,,Qwen\n"
        ))
        self.admin.request.files = {"input_csv": upload}
        instances = [{
            "public_id": "instance-1", "legacy_user_id": "alice", "status": "active",
            "capabilities": [],
        }]
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.control_client, "create_model_provider_batch"
        ) as create_batch, patch.object(
            self.admin, "url_for", return_value="error-url"
        ):
            response = self.admin.create_model_provider_batch()

        self.assertEqual(response, "error-url")
        create_batch.assert_not_called()

    def test_admin_basic_auth_queues_structured_boolean_action(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"enabled": "false"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_execution_job"
        ) as create_job:
            response = self.admin.basic_auth("instance-1")

        payload = create_job.call_args[0][0]
        self.assertEqual(payload["instance_public_id"], "instance-1")
        self.assertEqual(payload["action"], "instance.set_basic_auth")
        self.assertEqual(payload["params"], {"enabled": False})
        self.assertNotIn("legacy_user_id", payload)
        self.assertEqual(response, "instances")

    def test_admin_model_provider_queues_proxy_managed_action(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {
            "model_provider_id": "gpustack",
            "model_id": "qwen3.6-27b-fp8",
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_execution_job"
        ) as create_job:
            response = self.admin.set_model_provider("instance-1")

        payload = create_job.call_args[0][0]
        self.assertEqual(payload["instance_public_id"], "instance-1")
        self.assertEqual(payload["action"], "instance.set_model_provider")
        self.assertEqual(
            payload["params"],
            {
                "model_provider_id": "gpustack",
                "model_id": "qwen3.6-27b-fp8",
                "model_base_url": "",
                "model_alias": "qwen3.6-27b-fp8",
            },
        )
        self.assertEqual(response, "instances")

    def test_admin_basic_auth_redirects_control_error(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"enabled": "true"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client,
            "create_execution_job",
            side_effect=self.admin.control_client.ControlError("control unavailable"),
        ), patch.object(self.admin, "url_for", return_value="error-url") as url_for:
            response = self.admin.basic_auth("instance-1")

        self.assertEqual(response, "error-url")
        url_for.assert_called_once_with("instances", error="control unavailable")

    def test_admin_version_queues_structured_action(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {
            "version": "2026.7.28",
            "restore_model_provider": "true",
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_execution_job"
        ) as create_job:
            response = self.admin.update_version("instance-1")

        payload = create_job.call_args[0][0]
        self.assertEqual(payload["instance_public_id"], "instance-1")
        self.assertEqual(payload["action"], "instance.update_version")
        self.assertEqual(
            payload["params"],
            {"version": "2026.7.28", "restore_model_provider": True},
        )
        self.assertNotIn("legacy_user_id", payload)
        self.assertEqual(response, "instances")

    def test_admin_skill_queues_structured_action(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"skill_id": "weather@1.0"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_execution_job"
        ) as create_job:
            response = self.admin.install_skill("instance-1")

        payload = create_job.call_args[0][0]
        self.assertEqual(payload["action"], "instance.install_skill")
        self.assertEqual(payload["params"], {"skill_id": "weather@1.0"})
        self.assertNotIn("legacy_user_id", payload)
        self.assertEqual(response, "instances")

    def test_admin_device_action_queues_structured_action(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"action": "approve_latest"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_execution_job"
        ) as create_job:
            response = self.admin.devices("instance-1")

        payload = create_job.call_args[0][0]
        self.assertEqual(payload["instance_public_id"], "instance-1")
        self.assertEqual(payload["action"], "instance.approve_latest_device")
        self.assertEqual(payload["params"], {})
        self.assertNotIn("legacy_user_id", payload)
        self.assertEqual(response, "instances")

    def test_harness_uses_lifecycle_actions_without_separate_ingress_button(self):
        template = (ADMIN_APP.parent / "templates/admin_instances.html").read_text()
        self.assertNotIn("接入／刷新入口", template)
        self.assertNotIn("/ingress", template)

    def test_admin_retention_queues_structured_instance_action(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        self.admin.request.form = {"action": "delete"}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "create_execution_job"
        ) as create_job:
            response = self.admin.retention("instance-1")

        payload = create_job.call_args[0][0]
        self.assertEqual(payload["instance_public_id"], "instance-1")
        self.assertEqual(payload["action"], "instance.delete")
        self.assertEqual(payload["params"], {})
        self.assertNotIn("legacy_user_id", payload)
        self.assertEqual(response, "instances")

    def test_admin_batch_action_submits_instance_uuids_and_configured_skill(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        values = {
            "action": "install_skill", "skill_id": "weather@1.0",
            "instance_public_ids": ["instance-1", "instance-2"],
        }
        self.admin.request.form = types.SimpleNamespace(
            get=lambda key, default="": values.get(key, default),
            getlist=lambda key: values.get(key, []),
        )
        with patch.dict(self.admin.os.environ, {"MANAGER_SKILL_PRESETS": "weather@1.0"}), \
             patch.object(self.admin.web_common, "actor", return_value=actor), \
             patch.object(self.admin.control_client, "create_action_batch",
                          return_value={"parent": {"request_id": "batch-1"}}) as create_batch, \
             patch.object(self.admin, "url_for", return_value="batch-url"):
            response = self.admin.run_action_batch()

        payload = create_batch.call_args[0][0]
        self.assertEqual(payload["actor_user_public_id"], "admin-1")
        self.assertEqual(payload["action"], "install_skill")
        self.assertEqual(payload["skill_id"], "weather@1.0")
        self.assertEqual(payload["instance_public_ids"], ["instance-1", "instance-2"])
        self.assertEqual(response, "batch-url")

    def test_admin_batch_action_rejects_unconfigured_skill(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        values = {
            "action": "install_skill", "skill_id": "unknown",
            "instance_public_ids": ["instance-1"],
        }
        self.admin.request.form = types.SimpleNamespace(
            get=lambda key, default="": values.get(key, default),
            getlist=lambda key: values.get(key, []),
        )
        with patch.dict(self.admin.os.environ, {"MANAGER_SKILL_PRESETS": "weather@1.0"}), \
             patch.object(self.admin.web_common, "actor", return_value=actor), \
             patch.object(self.admin.control_client, "create_action_batch") as create_batch:
            response, status = self.admin.run_action_batch()

        self.assertEqual(status, 400)
        self.assertIn("Skill", response[1]["error"])
        create_batch.assert_not_called()

    def test_admin_device_batch_resolves_legacy_ids_to_instance_uuids(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(read=lambda: b"user_id\nalice\nalice\n")
        self.admin.request.form = {"action": "approve"}
        self.admin.request.files = {"input_csv": upload}
        instances = [{"public_id": "instance-1", "legacy_user_id": "alice"}]
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=instances
        ), patch.object(
            self.admin.control_client, "create_device_batch",
            return_value={"parent": {"request_id": "batch-1"}, "children": []},
        ) as create_batch, patch.object(
            self.admin, "url_for", return_value="batch-url"
        ):
            response = self.admin.run_device_approvals()

        payload = create_batch.call_args[0][0]
        self.assertEqual(payload["actor_user_public_id"], "admin-1")
        self.assertEqual(payload["action"], "approve")
        self.assertEqual(payload["instance_public_ids"], ["instance-1"])
        self.assertEqual(response, "batch-url")

    def test_admin_device_batch_rejects_unknown_instance_without_submission(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(read=lambda: b"instance_public_id\nunknown\n")
        self.admin.request.form = {"action": "preview"}
        self.admin.request.files = {"input_csv": upload}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances", return_value=[]
        ), patch.object(self.admin.control_client, "create_device_batch") as create_batch:
            response, status = self.admin.run_device_approvals()

        self.assertEqual(status, 400)
        self.assertIn("实例不存在", response[1]["error"])
        create_batch.assert_not_called()

    def test_admin_device_batch_rejects_explicit_request_id(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        upload = types.SimpleNamespace(
            read=lambda: b"user_id,request_id\nalice,device-request-1\n"
        )
        self.admin.request.form = {"action": "approve"}
        self.admin.request.files = {"input_csv": upload}
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "list_admin_instances"
        ) as list_instances, patch.object(
            self.admin.control_client, "create_device_batch"
        ) as create_batch:
            response, status = self.admin.run_device_approvals()

        self.assertEqual(status, 400)
        self.assertIn("仅支持审批最新请求", response[1]["error"])
        list_instances.assert_not_called()
        create_batch.assert_not_called()

    def test_admin_device_batch_downloads_structured_csv(self):
        actor = {"public_id": "admin-1", "username": "admin", "role": "admin"}
        result = {
            "children": [{
                "instance_public_id": "instance-1", "request_id": "batch-1:1",
                "status": "succeeded", "summary": "No pending request",
            }]
        }
        with patch.object(self.admin.web_common, "actor", return_value=actor), patch.object(
            self.admin.control_client, "get_device_batch", return_value=result
        ):
            body, options = self.admin.download_device_batch("batch-1")

        self.assertIn("instance_public_id,request_id,status,message", body)
        self.assertIn("instance-1,batch-1:1,succeeded,No pending request", body)
        self.assertEqual(options["mimetype"], "text/csv")


if __name__ == "__main__":
    unittest.main()
