#!/usr/bin/env python3

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import ssl
import sys
import subprocess
import urllib.parse
import ipaddress
from collections import namedtuple
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
MANAGER_DIR = SCRIPT_DIR.parent
CONFIG_FILE = Path(os.environ.get(
    "OPENCLAW_MANAGER_CONFIG_FILE",
    str(MANAGER_DIR / "config" / "openclaw-manager.env"),
))
HERMES_BRIDGE_CA_CONTAINER_FILE = "/opt/data/manager-auth/bridge-ca.crt"


def load_env_file(path):
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(CONFIG_FILE)

OPENCLAW_PUBLIC_DIR = Path(os.environ.get("OPENCLAW_PUBLIC_DIR", "/data/docker/openclaw-public"))
USERS_CSV = Path(os.environ.get("USERS_CSV", OPENCLAW_PUBLIC_DIR / "users.csv"))
PORT_FILE = Path(os.environ.get("PORT_FILE", OPENCLAW_PUBLIC_DIR / "ports.txt"))
METADATA_DB_FILE = Path(os.environ.get("METADATA_DB_FILE", OPENCLAW_PUBLIC_DIR / "manager.db"))
NGINX_USERS_CONF_DIR = Path(os.environ.get("NGINX_USERS_CONF_DIR", "/data/docker/nginx/conf"))
NGINX_COMPOSE_FILE = Path(os.environ.get("NGINX_COMPOSE_FILE", "/data/docker/nginx/compose/docker-compose.yml"))
NGINX_HTPASSWD_FILE_IN_CONTAINER = os.environ.get(
    "NGINX_HTPASSWD_FILE_IN_CONTAINER",
    "/etc/nginx/auth/.htpasswd",
)
NGINX_AUTH_DIR = Path(os.environ.get("NGINX_AUTH_DIR", "/data/docker/nginx/auth"))


Issue = namedtuple("Issue", "level code message")


class Reporter:
    def __init__(self):
        self.issues = []

    def add(self, level, code, message):
        self.issues.append(Issue(level=level, code=code, message=message))

    def error(self, code, message):
        self.add("ERROR", code, message)

    def warn(self, code, message):
        self.add("WARN", code, message)

    def print(self):
        for issue in self.issues:
            print(f"[{issue.level}] {issue.code}: {issue.message}")
        errors = sum(1 for issue in self.issues if issue.level == "ERROR")
        warnings = sum(1 for issue in self.issues if issue.level == "WARN")
        if errors == 0 and warnings == 0:
            print("[OK] Metadata consistency check passed.")
        else:
            print(f"[SUMMARY] errors={errors} warnings={warnings}")
        return errors


def read_text(path):
    return path.read_text(encoding="utf-8", errors="ignore")


def service_id(user_id):
    value = re.sub(r"[^a-z0-9]+", "-", user_id.lower()).strip("-")
    return value


def parse_users_csv(path, reporter):
    records_by_user = {}
    if not path.is_file():
        reporter.warn("users_csv_missing", f"users.csv not found: {path}")
        return {}

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        values = list(csv.reader(handle))

    if not values:
        return {}

    first = [item.strip() for item in values[0]]
    has_header = {"user_id", "port", "created_at"}.issubset(set(first))
    data_rows = values[1:] if has_header else values
    header = first if has_header else ["user_id", "port", "created_at", "status"]

    for index, values in enumerate(data_rows, 2 if has_header else 1):
        if not values or not any(value.strip() for value in values):
            continue
        row = {
            header[column]: values[column].strip() if column < len(values) else ""
            for column in range(len(header))
        }
        user_id = row.get("user_id", "")
        if not user_id:
            reporter.warn("users_csv_empty_user", f"empty user_id at row {index}")
            continue
        records_by_user.setdefault(user_id, []).append({
            "port": parse_int(row.get("port")),
            "status": (row.get("status") or "active").strip() or "active",
            "line": index,
        })

    rows = {}
    for user_id, records in records_by_user.items():
        active_records = [record for record in records if record["status"] == "active"]
        if len(active_records) > 1:
            lines = ", ".join(str(record["line"]) for record in active_records)
            reporter.error(
                "users_csv_duplicate_active_user",
                f"multiple active rows for user_id={user_id} in users.csv lines: {lines}",
            )
            rows[user_id] = active_records[-1]
        elif active_records:
            rows[user_id] = active_records[-1]
        else:
            rows[user_id] = records[-1]
    return rows


def parse_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def scan_user_dirs(public_dir):
    users_root = public_dir / "users"
    if not users_root.is_dir():
        return {}
    return {
        path.name: path
        for path in users_root.iterdir()
        if path.is_dir()
    }


def recycle_user_id(path):
    match = re.match(r"^(.+)_\d{8}_\d{6}$", path.name)
    if match:
        return match.group(1)
    return path.name.rsplit("_", 1)[0]


def scan_deleted_recycle_dirs(public_dir):
    deleted_root = public_dir / "deleted"
    if not deleted_root.is_dir():
        return []
    recycle_dirs = []
    for path in sorted(deleted_root.iterdir(), key=lambda item: item.name):
        if path.is_dir():
            recycle_dirs.append({"user_id": recycle_user_id(path), "path": path})
    return recycle_dirs


def detect_compose(path):
    result = {
        "exists": path.is_file(),
        "service": None,
        "container_name": None,
        "version": None,
        "has_agent_net": False,
        "has_tenant_net": False,
        "has_old_gateway_service": False,
        "has_bad_empty_service": False,
        "has_gateway_token_env": False,
    }
    if not path.is_file():
        return result
    text = read_text(path)
    service_match = re.search(r"(?m)^  ([A-Za-z0-9][A-Za-z0-9_.-]*):\s*$", text)
    container_match = re.search(r"(?m)^\s*container_name:\s*([^\s]+)\s*$", text)
    image_match = re.search(r"image:\s*ghcr\.io/openclaw/openclaw:([^\s\"']+)", text)
    result["service"] = service_match.group(1) if service_match else None
    result["container_name"] = container_match.group(1).strip('"').strip("'") if container_match else None
    result["version"] = image_match.group(1) if image_match else None
    result["has_agent_net"] = "agent-net" in text
    result["has_tenant_net"] = "tenant-net" in text
    result["has_old_gateway_service"] = bool(re.search(r"(?m)^  openclaw-gateway:\s*$", text))
    result["has_bad_empty_service"] = bool(re.search(r"(?m)^  openclaw-:\s*$", text))
    result["has_gateway_token_env"] = "OPENCLAW_GATEWAY_TOKEN=" in text
    return result


def detect_openclaw_auth(path):
    if not path.is_file():
        return {}
    try:
        import json
        return json.loads(read_text(path)).get("gateway", {})
    except (ValueError, AttributeError):
        return {}


def expected_tenant_proxy_ip(user_id):
    network = f"{os.environ.get('OPENCLAW_TENANT_NETWORK_PREFIX', 'openclaw-user')}-{hashlib.sha256(user_id.encode()).hexdigest()}"
    result = subprocess.run(
        ["docker", "network", "inspect", network, "--format", "{{json .IPAM.Config}}"],
        universal_newlines=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    try:
        configs = json.loads(result.stdout)
        subnets = [ipaddress.ip_network(item["Subnet"]) for item in configs if item.get("Subnet") and ":" not in item["Subnet"]]
        return str(subnets[0].network_address + 2) if len(subnets) == 1 else None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
def detect_nginx_conf(path):
    result = {
        "exists": path.is_file(),
        "port": None,
        "proxy_user": None,
        "basic_auth_enabled": None,
        "admin_htpasswd": None,
        "root_proxy": None,
        "dynamic_upstream": False,
        "instance_auth": False,
        "trusted_identity_headers": False,
    }
    if not path.is_file():
        return result
    text = read_text(path)
    listen = re.search(r"(?m)^\s*listen\s+([0-9]+)\b", text)
    admin_block = extract_block(text, "location /admin/ {")
    root_block = extract_block(text, "location / {")
    root_text = root_block or ""
    dynamic_proxy_user = re.search(
        r"""set\s+\$openclaw_upstream\s+["']?openclaw_([^:;"']+):18789["']?;""",
        root_text,
    )
    static_proxy_user = re.search(r"proxy_pass\s+http://openclaw_([^:;]+):18789;", root_text)
    generic_dynamic_user = None
    for upstream_match in re.finditer(
        r"(?ms)^\s*upstream\s+(?P<name>[A-Za-z0-9_.-]+)\s*\{(?P<body>.*?)^\s*\}",
        text,
    ):
        upstream_body = upstream_match.group("body")
        server_match = re.search(
            r"server\s+openclaw_([^:;\s]+):18789\s+resolve;",
            upstream_body,
        )
        if not server_match:
            continue
        if not re.search(r"resolver\s+127\.0\.0\.11\b", upstream_body):
            continue
        if not re.search(r"zone\s+[A-Za-z0-9_.-]+\s+[^;]+;", upstream_body):
            continue
        upstream_name = upstream_match.group("name")
        if not re.search(
            rf"proxy_pass\s+http://{re.escape(upstream_name)}(?:[/;])",
            root_text,
        ):
            continue
        generic_dynamic_user = server_match
        break

    proxy_user = generic_dynamic_user or dynamic_proxy_user or static_proxy_user
    result["port"] = int(listen.group(1)) if listen else None
    result["proxy_user"] = proxy_user.group(1) if proxy_user else None
    result["root_proxy"] = f"openclaw_{result['proxy_user']}" if result["proxy_user"] else None
    variable_dynamic = bool(
        dynamic_proxy_user
        and re.search(r"resolver\s+127\.0\.0\.11\b", root_text)
        and re.search(r"proxy_pass\s+http://\$openclaw_upstream;", root_text)
    )
    generic_dynamic = bool(
        re.search(r"resolver\s+127\.0\.0\.11\b", text)
        and re.search(r"zone\s+[A-Za-z0-9_.-]+\s+[^;]+;", text)
        and re.search(r"server\s+[A-Za-z0-9_.-]+:[0-9]+\s+resolve;", text)
        and re.search(r"proxy_pass\s+http://[A-Za-z0-9_.-]+(?:[/;])", text)
    )
    result["dynamic_upstream"] = bool(generic_dynamic_user or variable_dynamic or generic_dynamic)
    result["instance_auth"] = bool(
        "auth_request /_instance_auth;" in text
        and "openclaw-instance-auth-proxy:8084 resolve;" in text
    )
    result["trusted_identity_headers"] = bool(
        "auth_request_set $authenticated_user $upstream_http_x_openclaw_authenticated_user;" in text
        and "proxy_set_header X-Forwarded-User $authenticated_user;" in root_text
        and 'proxy_set_header X-OpenClaw-Authenticated-By "openclaw-manager";' in root_text
    )
    if root_block is not None:
        if "auth_basic off;" in root_block:
            result["basic_auth_enabled"] = False
        elif 'auth_basic "OpenClaw Login";' in root_block:
            result["basic_auth_enabled"] = True
        else:
            result["basic_auth_enabled"] = False
    if admin_block is not None:
        match = re.search(r"auth_basic_user_file\s+([^;]+);", admin_block)
        if match:
            result["admin_htpasswd"] = match.group(1).strip()
    return result


def extract_block(text, marker):
    start = text.find(marker)
    if start < 0:
        return None
    next_location = text.find("\n    location ", start + len(marker))
    next_server = text.find("\n}", start + len(marker))
    candidates = [value for value in [next_location, next_server] if value >= 0]
    end = min(candidates) if candidates else len(text)
    return text[start:end]


def load_db(path, reporter):
    instances = {}
    ports = {}
    if not path.is_file():
        reporter.warn("metadata_db_missing", f"metadata database not found: {path}")
        return instances, ports
    with sqlite3.connect(str(path)) as conn:
        conn.row_factory = sqlite3.Row
        try:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_settings'").fetchone():
                sys.path.insert(0, str(MANAGER_DIR / "services" / "manager-control"))
                try:
                    import egress_preview as egress
                    for key, check, code in (
                        (egress.KEY, egress.validate, "egress_draft_invalid"),
                        (egress.PUBLISHED, egress.validate_policy, "egress_publication_invalid"),
                        (egress.REPORT, egress.validate_report, "egress_report_invalid"),
                    ):
                        row = conn.execute("SELECT value FROM auth_settings WHERE key=?", (key,)).fetchone()
                        if row:
                            try:
                                check(json.loads(row["value"]))
                            except (TypeError, ValueError, KeyError, AttributeError):
                                reporter.error(code, f"invalid {key}")
                finally:
                    sys.path.pop(0)
            instance_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(instances)")
            }
            if "legacy_user_id" in instance_columns:
                for row in conn.execute("SELECT * FROM instances"):
                    value = dict(row)
                    value["user_id"] = value["legacy_user_id"]
                    key = value["legacy_user_id"] or f"@{value['public_id']}"
                    instances[key] = value
                for row in conn.execute(
                    """
                    SELECT p.*, i.legacy_user_id AS user_id
                    FROM ports p
                    LEFT JOIN instances i ON i.id = p.instance_id
                    """
                ):
                    ports[int(row["port"])] = dict(row)
            else:
                for row in conn.execute("SELECT * FROM instances"):
                    instances[row["user_id"]] = dict(row)
                for row in conn.execute("SELECT * FROM ports"):
                    ports[int(row["port"])] = dict(row)
        except sqlite3.Error as exc:
            reporter.error("metadata_db_read_failed", f"could not read metadata database: {exc}")
    return instances, ports


def check_hermes_auth_bridge(path, reporter):
    if not path.is_file():
        return
    with sqlite3.connect(str(path)) as conn:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "hermes_auth_clients" not in tables:
            return
        for client_id, redirect_uri, secret_hash, product in conn.execute(
            "SELECT c.client_id, c.redirect_uri, c.client_secret_hash, i.product "
            "FROM hermes_auth_clients c JOIN instances i ON i.id = c.instance_id"
        ):
            if product != "hermes":
                reporter.error(
                    "hermes_auth_client_product_mismatch",
                    f"client_id={client_id} belongs to product={product}",
                )
            try:
                parsed_redirect = urllib.parse.urlsplit(redirect_uri)
                redirect_valid = bool(
                    parsed_redirect.scheme == "https" and parsed_redirect.hostname
                    and not parsed_redirect.username and not parsed_redirect.password
                    and not parsed_redirect.query and not parsed_redirect.fragment
                    and parsed_redirect.path.endswith("/auth/callback")
                )
            except (TypeError, ValueError):
                redirect_valid = False
            if not redirect_valid:
                reporter.error(
                    "hermes_auth_redirect_not_https",
                    f"client_id={client_id} redirect URI is not HTTPS",
                )
            if not secret_hash.startswith("scrypt$"):
                reporter.error(
                    "hermes_auth_secret_hash_invalid",
                    f"client_id={client_id} secret is not stored as scrypt",
                )
        mismatches = conn.execute(
            "SELECT COUNT(*) FROM hermes_auth_grants g "
            "JOIN hermes_auth_clients c ON c.id = g.client_id "
            "WHERE g.instance_id != c.instance_id"
        ).fetchone()[0]
        if mismatches:
            reporter.error(
                "hermes_auth_grant_instance_mismatch",
                f"{mismatches} grant(s) do not match their client instance",
            )
        for client_id, redirect_uri, data_path, status in conn.execute(
            "SELECT c.client_id, c.redirect_uri, i.data_path, i.status FROM hermes_auth_clients c "
            "JOIN instances i ON i.id = c.instance_id WHERE c.revoked_at IS NULL"
        ):
            if status not in {"active", "stopped"}:
                continue
            root = Path(data_path or "")
            env_file = root / ".env"
            config_file = root / "config.yaml"
            plugin = root / "plugins" / "campus-uis-bridge" / "plugin.yaml"
            try:
                env_text = env_file.read_text(encoding="utf-8")
                config_text = config_file.read_text(encoding="utf-8")
                mode = env_file.stat().st_mode & 0o777
            except (OSError, UnicodeError) as exc:
                reporter.error(
                    "hermes_auth_provider_files_missing",
                    f"client_id={client_id} provider files cannot be read: {exc}",
                )
                continue
            if not plugin.is_file() or "- campus-uis-bridge" not in config_text:
                reporter.error(
                    "hermes_auth_provider_not_enabled",
                    f"client_id={client_id} campus-uis-bridge is not installed and enabled",
                )
            elif plugin.is_file():
                plugin_root = plugin.parent
                try:
                    root_stat = root.stat()
                    plugin_paths = [
                        plugin_root.parent, plugin_root, *sorted(plugin_root.rglob("*"))
                    ]
                    invalid_paths = []
                    for plugin_path in plugin_paths:
                        plugin_stat = plugin_path.stat()
                        expected_mode = 0o750 if plugin_path.is_dir() else 0o640
                        if (
                            plugin_path.is_symlink()
                            or not (plugin_path.is_dir() or plugin_path.is_file())
                            or plugin_stat.st_uid != root_stat.st_uid
                            or plugin_stat.st_gid != root_stat.st_gid
                            or plugin_stat.st_mode & 0o777 != expected_mode
                        ):
                            invalid_paths.append(str(plugin_path))
                    if invalid_paths:
                        reporter.error(
                            "hermes_auth_provider_permissions_invalid",
                            f"client_id={client_id} provider ownership or modes are invalid",
                        )
                except OSError as exc:
                    reporter.error(
                        "hermes_auth_provider_permissions_invalid",
                        f"client_id={client_id} provider permissions cannot be checked: {exc}",
                    )
            env = {
                key: value
                for line in env_text.splitlines()
                if "=" in line
                for key, value in [line.split("=", 1)]
            }
            if mode & 0o077 or any(
                f"{key}=" not in env_text for key in (
                    "HERMES_UIS_BRIDGE_ISSUER", "HERMES_UIS_BRIDGE_CLIENT_ID",
                    "HERMES_UIS_BRIDGE_CLIENT_SECRET", "HERMES_UIS_BRIDGE_INSTANCE_ID",
                    "HERMES_UIS_BRIDGE_REDIRECT_URI", "HERMES_UIS_BRIDGE_CA_FILE",
                )
            ):
                reporter.error(
                    "hermes_auth_provider_env_invalid",
                    f"client_id={client_id} provider env is incomplete or not private",
                )
            elif env["HERMES_UIS_BRIDGE_REDIRECT_URI"] != redirect_uri:
                reporter.error(
                    "hermes_auth_provider_redirect_mismatch",
                    f"client_id={client_id} provider redirect URI does not match metadata",
                )
            if "HERMES_UIS_BRIDGE_CA_FILE" in env:
                ca_file = root / "manager-auth" / "bridge-ca.crt"
                try:
                    root_stat = root.stat()
                    ca_parent_stat = os.stat(str(ca_file.parent), follow_symlinks=False)
                    ca_stat = os.stat(str(ca_file), follow_symlinks=False)
                    ca_valid = bool(
                        env["HERMES_UIS_BRIDGE_CA_FILE"]
                        == HERMES_BRIDGE_CA_CONTAINER_FILE
                        and not ca_file.parent.is_symlink()
                        and ca_file.parent.is_dir()
                        and not ca_file.is_symlink()
                        and ca_file.is_file()
                        and ca_parent_stat.st_uid == root_stat.st_uid
                        and ca_parent_stat.st_gid == root_stat.st_gid
                        and ca_parent_stat.st_mode & 0o777 == 0o750
                        and ca_stat.st_uid == root_stat.st_uid
                        and ca_stat.st_gid == root_stat.st_gid
                        and ca_stat.st_mode & 0o777 == 0o640
                    )
                    if ca_valid and b"PRIVATE KEY-----" in ca_file.read_bytes():
                        ca_valid = False
                    if ca_valid:
                        ssl.create_default_context(cafile=str(ca_file))
                except (OSError, ssl.SSLError):
                    ca_valid = False
                if not ca_valid:
                    reporter.error(
                        "hermes_auth_provider_ca_invalid",
                        f"client_id={client_id} provider CA is missing, unsafe, or invalid",
                    )


def container_htpasswd_path(user_id):
    base = NGINX_HTPASSWD_FILE_IN_CONTAINER.rstrip("/")
    if base.endswith("/.htpasswd"):
        auth_root = base[: -len("/.htpasswd")]
    else:
        auth_root = "/etc/nginx/auth"
    return f"{auth_root}/users/{user_id}/.htpasswd"


def host_htpasswd_path(user_id):
    return NGINX_AUTH_DIR / "users" / user_id / ".htpasswd"


def nginx_user_conf_candidates(user_id):
    return [
        NGINX_USERS_CONF_DIR / f"{user_id}.conf",
        NGINX_USERS_CONF_DIR / "_disabled" / f"{user_id}.conf",
        Path(f"{NGINX_USERS_CONF_DIR}.disabled") / f"{user_id}.conf",
    ]


def resolve_nginx_user_conf(user_id, reporter=None):
    candidates = nginx_user_conf_candidates(user_id)
    existing = [path for path in candidates if path.is_file()]
    if len(existing) > 1 and reporter is not None:
        reporter.error(
            "nginx_conf_multiple_locations",
            f"{user_id}: nginx config exists in multiple locations: "
            + ", ".join(str(path) for path in existing),
        )
    return existing[0] if existing else candidates[0]


def verbose_check(enabled, user_id, label):
    if enabled:
        print(f"[CHECK] {user_id}: {label}")



def check_evoscientist_user(user_id, user_dir, db_row, db_ports, reporter, is_deleted=False):
    if is_deleted:
        return
    nginx_conf = None
    public_id = (db_row or {}).get("public_id")
    canonical = NGINX_USERS_CONF_DIR / f"evoscientist-{public_id}.conf" if public_id else None
    legacy = (
        OPENCLAW_PUBLIC_DIR / "deleted" / "evoscientist" / f"{public_id}.nginx.conf"
        if public_id else None
    )
    configured_path = Path(db_row["nginx_conf_path"]) if (db_row or {}).get("nginx_conf_path") else None
    if canonical and canonical.is_file():
        nginx_conf = canonical
    elif configured_path and configured_path.is_file():
        nginx_conf = configured_path
    elif legacy and legacy.is_file():
        nginx_conf = legacy
    if canonical and legacy and canonical.is_file() and legacy.is_file():
        reporter.error(
            "nginx_conf_multiple_locations",
            f"{user_id}: EvoScientist config exists in canonical and legacy locations",
        )
    elif nginx_conf == legacy:
        reporter.warn(
            "nginx_conf_legacy_path",
            f"{user_id}: EvoScientist ingress uses legacy config path; migrate to {canonical}",
        )
    if canonical and canonical.is_file() and configured_path and configured_path != canonical:
        reporter.error(
            "nginx_conf_metadata_mismatch",
            f"{user_id}: metadata nginx_conf_path={configured_path} expected {canonical}",
        )
    if nginx_conf is None or not nginx_conf.is_file():
        nginx_conf = resolve_nginx_user_conf(user_id, reporter)
    nginx = detect_nginx_conf(nginx_conf)
    expected_container = f"evoscientist_{user_id}"

    if not (user_dir / "workspace").is_dir():
        reporter.error("evoscientist_workspace_missing", f"{user_id}: workspace directory missing")
    if not (user_dir / "evoscientist-data").is_dir():
        reporter.error("evoscientist_data_missing", f"{user_id}: evoscientist-data directory missing")
    if not nginx["exists"]:
        reporter.error("nginx_conf_missing", f"{user_id}: nginx conf missing: {nginx_conf}")
    elif not nginx["dynamic_upstream"]:
        reporter.warn(
            "nginx_upstream_not_dynamic",
            f"{user_id}: nginx upstream does not use runtime Docker DNS",
        )
    if os.environ.get("MANAGER_CONTROL_INSTANCE_AUTH_TOKEN", "").strip() and not nginx["instance_auth"]:
        reporter.error(
            "instance_auth_missing",
            f"{user_id}: EvoScientist ingress lacks UIS authorization; run scripts/migrate_instance_auth.py --apply",
        )

    if db_row is None:
        reporter.warn("metadata_missing_user", f"{user_id}: EvoScientist user dir exists but metadata has no instance row")
        return
    if db_row.get("container_name") != expected_container:
        reporter.error(
            "metadata_container_mismatch",
            f"{user_id}: metadata container={db_row.get('container_name')} expected={expected_container}",
        )
    external_port = db_row.get("port")
    if (
        nginx["port"] is not None
        and external_port is not None
        and nginx["port"] != 443
        and int(external_port) != nginx["port"]
    ):
        reporter.error(
            "metadata_port_mismatch",
            f"{user_id}: metadata port={db_row['port']} nginx port={nginx['port']}",
        )

    port = external_port if external_port is not None else nginx["port"]
    if port is not None:
        port_row = db_ports.get(int(port))
        if port_row is None:
            reporter.warn("metadata_port_row_missing", f"{user_id}: ports table missing port={port}")
        elif port_row.get("user_id") != user_id or port_row.get("status") != "allocated":
            reporter.warn(
                "metadata_port_row_mismatch",
                f"{user_id}: ports row port={port} user_id={port_row.get('user_id')} status={port_row.get('status')}",
            )
def check_user(user_id, user_dir, users_csv, db_instances, db_ports, reporter, verbose=False):
    csv_row = users_csv.get(user_id)
    db_row = db_instances.get(user_id)
    csv_status = (csv_row or {}).get("status")
    db_status = (db_row or {}).get("status")
    is_deleted = csv_status == "deleted" or db_status == "deleted"
    if db_row is None:
        reporter.warn(
            "metadata_orphan_dir",
            f"{user_id}: users directory has no metadata instance; skipping product checks",
        )
        return
    if db_status in {"failed", "deleted"}:
        return
    product = (db_row or {}).get("product")
    if product == "deepseek-harness":
        return  # UUID-based state paths are checked directly in check_global.
    if product == "hermes":
        expected_container = f"hermes_{user_id}"
        if db_row.get("container_name") != expected_container:
            reporter.error(
                "metadata_container_mismatch",
                f"{user_id}: metadata container={db_row.get('container_name')} expected={expected_container}",
            )
        if os.environ.get("MANAGER_CONTROL_INSTANCE_AUTH_TOKEN", "").strip():
            public_id = db_row.get("public_id") or user_id
            hermes_conf = NGINX_USERS_CONF_DIR / f"hermes-{public_id}.conf"
            if not detect_nginx_conf(hermes_conf)["instance_auth"]:
                reporter.error(
                    "instance_auth_missing",
                    f"{user_id}: Hermes ingress lacks UIS authorization; run scripts/migrate_instance_auth.py --apply",
                )
        return
    compose_file = user_dir / "docker-compose.yml"
    nginx_conf = resolve_nginx_user_conf(user_id, reporter)
    verbose_check(verbose, user_id, "compose file")
    compose = detect_compose(compose_file)
    verbose_check(verbose, user_id, "nginx conf")
    nginx = detect_nginx_conf(nginx_conf)
    if not product and (
        (user_dir / "evoscientist-data").is_dir()
        or (user_dir / "workspace").is_dir()
        or user_id.lower().startswith(("evo_", "evosci-"))
    ):
        product = "evoscientist"
    product = product or "openclaw"
    if product == "evoscientist":
        check_evoscientist_user(user_id, user_dir, db_row, db_ports, reporter, is_deleted=is_deleted)
        return
    expected_service = f"openclaw-{service_id(user_id)}"
    expected_container = f"openclaw_{user_id}"
    expected_htpasswd = container_htpasswd_path(user_id)
    gateway = detect_openclaw_auth(user_dir / "config" / "openclaw.json")
    auth_mode = gateway.get("auth", {}).get("mode", "token")

    if not service_id(user_id):
        reporter.error("invalid_service_id", f"{user_id}: could not derive compose service id")
    if compose["has_old_gateway_service"]:
        reporter.error("old_compose_service", f"{user_id}: compose still uses openclaw-gateway service")
    if compose["has_bad_empty_service"]:
        reporter.error("bad_compose_service", f"{user_id}: compose service is openclaw-")
    if compose["service"] and compose["service"] != expected_service:
        reporter.warn("unexpected_compose_service", f"{user_id}: service={compose['service']} expected={expected_service}")
    if compose["container_name"] != expected_container:
        reporter.error(
            "container_name_mismatch",
            f"{user_id}: container_name={compose['container_name']} expected={expected_container}",
        )
    if compose["has_agent_net"]:
        reporter.error("compose_uses_shared_agent_net", f"{user_id}: compose references shared agent-net")
    if not compose["has_tenant_net"]:
        reporter.error("compose_missing_tenant_net", f"{user_id}: compose does not reference tenant-net")

    if not nginx["exists"] and not is_deleted:
        reporter.error("nginx_conf_missing", f"{user_id}: nginx conf missing: {nginx_conf}")
    if nginx["proxy_user"] and nginx["proxy_user"] != user_id:
        reporter.error("nginx_proxy_mismatch", f"{user_id}: proxy target user={nginx['proxy_user']}")
    if nginx["exists"] and not is_deleted and not nginx["dynamic_upstream"]:
        reporter.warn(
            "nginx_upstream_not_dynamic",
            f"{user_id}: nginx upstream does not use runtime Docker DNS; run scripts/migrate_nginx_upstreams.sh {user_id}",
        )
    if nginx["admin_htpasswd"] and nginx["admin_htpasswd"] != expected_htpasswd:
        reporter.error(
            "admin_htpasswd_mismatch",
            f"{user_id}: admin htpasswd={nginx['admin_htpasswd']} expected={expected_htpasswd}",
        )
    if auth_mode != "trusted-proxy" and not host_htpasswd_path(user_id).is_file() and not is_deleted:
        reporter.error("htpasswd_missing", f"{user_id}: htpasswd missing: {host_htpasswd_path(user_id)}")
    if auth_mode == "trusted-proxy" and (
        not nginx["instance_auth"] or not nginx["trusted_identity_headers"]
        or "x-forwarded-user" != gateway.get("auth", {}).get("trustedProxy", {}).get("userHeader")
        or len(gateway.get("trustedProxies", [])) != 1
    ):
        reporter.error(
            "openclaw_trusted_proxy_mismatch",
            f"{user_id}: trusted-proxy config and active Nginx authorization are inconsistent",
        )
    if auth_mode == "trusted-proxy" and compose["has_gateway_token_env"]:
        reporter.error(
            "openclaw_trusted_proxy_token_conflict",
            f"{user_id}: trusted-proxy instance still configures OPENCLAW_GATEWAY_TOKEN",
        )
    if auth_mode == "trusted-proxy" and not gateway.get("auth", {}).get("password"):
        reporter.error(
            "openclaw_trusted_proxy_password_missing",
            f"{user_id}: trusted-proxy instance has no local Gateway control password",
        )
    if auth_mode == "trusted-proxy" and nginx["exists"]:
        expected_proxy = expected_tenant_proxy_ip(user_id)
        configured_proxy = (gateway.get("trustedProxies") or [None])[0]
        if expected_proxy and configured_proxy != expected_proxy:
            reporter.error(
                "openclaw_trusted_proxy_ip_mismatch",
                f"{user_id}: trustedProxies={configured_proxy} expected tenant proxy IP={expected_proxy}",
            )

    verbose_check(verbose, user_id, "users.csv row")
    if csv_row is None:
        reporter.warn("users_csv_missing_user", f"{user_id}: user dir exists but users.csv has no row")
    elif nginx["port"] is not None and csv_row["port"] is not None and csv_row["port"] != nginx["port"]:
        reporter.error(
            "csv_port_mismatch",
            f"{user_id}: users.csv port={csv_row['port']} nginx port={nginx['port']}",
        )

    verbose_check(verbose, user_id, "metadata instance row")
    if db_row is None:
        reporter.warn("metadata_missing_user", f"{user_id}: user dir exists but metadata has no instance row")
        return

    if csv_status == "deleted":
        reporter.warn("users_csv_deleted_but_dir_exists", f"{user_id}: users.csv status is deleted but user dir exists")
    if db_status == "deleted":
        reporter.warn("metadata_deleted_but_dir_exists", f"{user_id}: metadata status is deleted but user dir exists")
    if nginx["port"] is not None and db_row.get("port") is not None and int(db_row["port"]) != nginx["port"]:
        reporter.error(
            "metadata_port_mismatch",
            f"{user_id}: metadata port={db_row['port']} nginx port={nginx['port']}",
        )
    if db_row.get("container_name") and db_row["container_name"] != expected_container:
        reporter.error(
            "metadata_container_mismatch",
            f"{user_id}: metadata container={db_row['container_name']} expected={expected_container}",
        )
    if compose["version"] and db_row.get("openclaw_version") and db_row["openclaw_version"] != compose["version"]:
        reporter.warn(
            "metadata_version_mismatch",
            f"{user_id}: metadata version={db_row['openclaw_version']} compose version={compose['version']}",
        )
    if nginx["basic_auth_enabled"] is not None and db_row.get("basic_auth_enabled") is not None:
        db_auth = bool(db_row["basic_auth_enabled"])
        if db_auth != nginx["basic_auth_enabled"]:
            reporter.warn(
                "metadata_basic_auth_mismatch",
                f"{user_id}: metadata basic_auth={db_auth} nginx basic_auth={nginx['basic_auth_enabled']}",
            )

    port = nginx["port"] if nginx["port"] is not None else db_row.get("port")
    if port is not None:
        verbose_check(verbose, user_id, "metadata port row")
        port_row = db_ports.get(int(port))
        if port_row is None:
            reporter.warn("metadata_port_row_missing", f"{user_id}: ports table missing port={port}")
        elif db_status in {"stopped", "deleted"} and port_row.get("status") == "released":
            pass
        elif port_row.get("user_id") != user_id or port_row.get("status") != "allocated":
            reporter.warn(
                "metadata_port_row_mismatch",
                f"{user_id}: ports row port={port} user_id={port_row.get('user_id')} status={port_row.get('status')}",
            )


def check_deleted_recycle_dirs(recycle_dirs, reporter):
    for item in recycle_dirs:
        user_id = item["user_id"]
        recycle_dir = item["path"]
        user_compose = recycle_dir / "user" / "docker-compose.yml"
        nginx_conf = recycle_dir / "nginx" / f"{user_id}.conf"
        legacy_compose = recycle_dir / "docker-compose.yml"

        if user_compose.is_file():
            if not nginx_conf.is_file():
                reporter.warn(
                    "deleted_recycle_nginx_conf_missing",
                    f"{recycle_dir}: missing nginx/{user_id}.conf; automatic restore requires manual nginx recovery",
                )
            continue

        if legacy_compose.is_file():
            reporter.warn(
                "deleted_recycle_legacy_layout",
                f"{recycle_dir}: legacy recycle layout; restore_user.sh can restore user dir but nginx config may require manual recovery",
            )
            if not nginx_conf.is_file():
                reporter.warn(
                    "deleted_recycle_nginx_conf_missing",
                    f"{recycle_dir}: missing nginx/{user_id}.conf",
                )
            continue

        restore_backups = [
            path
            for path in recycle_dir.iterdir()
            if path.is_dir() and path.name.startswith("restore-backup-")
        ]
        if restore_backups:
            continue

        reporter.warn(
            "deleted_recycle_incomplete",
            (
                f"{recycle_dir}: no restorable user/docker-compose.yml or "
                "legacy docker-compose.yml; historical recycle directory may be incomplete"
            ),
        )


def check_global(users_dirs, users_csv, db_instances, recycle_dirs, reporter):
    recycle_users = {item["user_id"] for item in recycle_dirs}

    for user_id, row in users_csv.items():
        if row["status"] != "deleted" and user_id not in users_dirs:
            reporter.warn("users_csv_dir_missing", f"{user_id}: users.csv row exists but user dir is missing")
        if row["status"] != "deleted" and user_id not in users_dirs and user_id in recycle_users:
            reporter.warn("users_csv_active_but_only_deleted_recycle", f"{user_id}: users.csv status is active but only deleted recycle dir exists")

    for user_id, row in db_instances.items():
        legacy_user_id = row.get("legacy_user_id", row.get("user_id"))
        if row.get("product") == "deepseek-harness":
            if row.get("status") in {"active", "stopped", "deleted"}:
                root = OPENCLAW_PUBLIC_DIR / "instances" / "deepseek-harness" / row["public_id"]
                if str(root) != row.get("data_path") or not all(
                    (root / name).is_dir() for name in ("state", "workspace")
                ):
                    reporter.error("harness_data_missing", f"{user_id}: Harness state or workspace missing")
            if row.get("status") in {"active", "stopped"} and (root / ".managed-defaults").is_file():
                tokens = Path(os.environ.get("MODEL_PROXY_TOKEN_DIR") or OPENCLAW_PUBLIC_DIR / "model-proxy-tokens")
                if not all((tokens / (str(legacy_user_id or "") + ext)).is_file() for ext in (".token", ".models")):
                    reporter.error("harness_proxy_missing", f"{user_id}: managed Harness proxy files missing")
            if row.get("port") and row.get("status") in {"active", "stopped", "deleted"}:
                url = "https://{}:{}/".format(os.environ.get("PUBLIC_HOST", ""), row["port"])
                if any(row.get(field) != url for field in ("access_url", "admin_url")):
                    reporter.error("harness_endpoint_unexpected", f"{user_id}: invalid Harness HTTPS endpoint")
                if row["status"] != "deleted":
                    if (root / ".port-migration.json").is_file() and not (root / "node-home").is_dir():
                        reporter.error("harness_home_missing", f"{user_id}: migrated Harness home missing")
                    ingress = root / "https.conf"
                    runtime = row.get("runtime_identifier") or row.get("container_name")
                    text = read_text(ingress) if ingress.is_file() else ""
                    if f"http://{runtime}-ingress:3081" not in text or "listen 443 ssl;" not in text:
                        reporter.error("harness_ingress_missing", f"{user_id}: dedicated HTTPS ingress missing")
                continue
            expected_path = "/" + str(row.get("legacy_user_id") or "") + "/"
            if row.get("status") == "active" and not row.get("access_url"):
                reporter.warn("harness_access_pending", f"{user_id}: start or restart Harness to prepare its access path")
            if row.get("port") or any(
                row.get(field) not in {None, "", expected_path} for field in ("access_url", "admin_url")
            ):
                reporter.error("harness_endpoint_unexpected", f"{user_id}: invalid Harness path endpoint")
            if row.get("status") in {"active", "stopped"} and row.get("access_url"):
                ingress = NGINX_USERS_CONF_DIR / "harness-paths" / (row["public_id"] + ".inc")
                text = read_text(ingress) if ingress.is_file() else ""
                runtime = row.get("runtime_identifier") or row.get("container_name") or ""
                if (f"location ^~ {expected_path}" not in text
                        or f"http://{runtime}-ingress:3081" not in text):
                    reporter.error("harness_ingress_missing", f"{user_id}: Harness path ingress missing or mismatched")
                elif f"location = {expected_path}api/session/uploadFileBinary" not in text or "client_max_body_size 100M;" not in text:
                    reporter.warn("harness_upload_limit_pending", f"{user_id}: start or restart Harness to refresh its upload limit")
            continue
        if legacy_user_id is None:
            data_path = row.get("data_path")
            status = (row.get("status") or "active").strip().lower()
            if status in {"provisioning", "active", "stopped"} and (
                not data_path or not Path(data_path).is_dir()
            ):
                reporter.warn(
                    "metadata_data_path_missing",
                    f"instance {row.get('public_id')}: data path missing: {data_path}",
                )
            continue
        status = (row.get("status") or "active").strip().lower()
        data_path = row.get("data_path")
        requires_data_dir = status in {"provisioning", "active", "stopped"}
        if requires_data_dir and (not data_path or not Path(data_path).is_dir()):
            reporter.warn("metadata_dir_missing", f"{user_id}: metadata data path is missing: {data_path}")
        if requires_data_dir and user_id not in users_dirs and user_id in recycle_users:
            reporter.warn("metadata_active_but_only_deleted_recycle", f"{user_id}: metadata status is active but only deleted recycle dir exists")

    if NGINX_COMPOSE_FILE.is_file():
        text = read_text(NGINX_COMPOSE_FILE)
        mapped_ports = {
            int(match.group(1))
            for match in re.finditer(r'["\']?([0-9]+):\1["\']?', text)
        }
        for user_id, user_dir in users_dirs.items():
            port = detect_nginx_conf(resolve_nginx_user_conf(user_id))["port"]
            if port is not None and port not in mapped_ports:
                reporter.warn("nginx_compose_port_missing", f"{user_id}: port {port} missing from nginx compose")
    else:
        reporter.warn("nginx_compose_missing", f"nginx compose not found: {NGINX_COMPOSE_FILE}")

    if PORT_FILE.is_file():
        current = parse_int(read_text(PORT_FILE).strip())
        used_ports = [
            detect_nginx_conf(resolve_nginx_user_conf(user_id))["port"]
            for user_id in users_dirs
        ]
        used_ports = [port for port in used_ports if port is not None]
        if current is None:
            reporter.warn("port_file_invalid", f"ports.txt does not contain an integer: {PORT_FILE}")
    else:
        reporter.warn("port_file_missing", f"ports.txt not found: {PORT_FILE}")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Check consistency between OpenClaw runtime files and SQLite metadata."
    )
    parser.add_argument("--user-id", help="check a single user only")
    parser.add_argument("--quiet", action="store_true", help="only print issues and summary")
    parser.add_argument("--verbose", action="store_true", help="print each checked category")
    parser.add_argument(
        "--include-history",
        action="store_true",
        help="also check deleted recycle directories (historical restore data)",
    )
    return parser


def main():
    args = build_parser().parse_args()
    reporter = Reporter()
    users_csv = parse_users_csv(USERS_CSV, reporter)
    users_dirs = scan_user_dirs(OPENCLAW_PUBLIC_DIR)
    recycle_dirs = scan_deleted_recycle_dirs(OPENCLAW_PUBLIC_DIR)
    db_instances, db_ports = load_db(METADATA_DB_FILE, reporter)
    check_hermes_auth_bridge(METADATA_DB_FILE, reporter)
    for user_id, row in db_instances.items():
        status = (row.get("status") or "active").strip().lower()
        data_path = row.get("data_path")
        if (
            status in {"provisioning", "active", "stopped"}
            and isinstance(data_path, str)
            and Path(data_path).is_dir()
            and user_id not in users_dirs
        ):
            users_dirs[user_id] = Path(data_path)

    if args.user_id:
        if args.user_id not in users_dirs:
            reporter.error("user_dir_missing", f"user dir not found or compose missing: {args.user_id}")
        else:
            check_user(
                args.user_id,
                users_dirs[args.user_id],
                users_csv,
                db_instances,
                db_ports,
                reporter,
                verbose=args.verbose,
            )
    else:
        for user_id, user_dir in sorted(users_dirs.items()):
            check_user(user_id, user_dir, users_csv, db_instances, db_ports, reporter, verbose=args.verbose)
        if args.include_history:
            check_deleted_recycle_dirs(recycle_dirs, reporter)
        check_global(users_dirs, users_csv, db_instances, recycle_dirs, reporter)

    if not args.quiet:
        print(f"[INFO] OpenClaw public dir: {OPENCLAW_PUBLIC_DIR}")
        print(f"[INFO] users.csv: {USERS_CSV}")
        print(f"[INFO] metadata db: {METADATA_DB_FILE}")
        print(f"[INFO] nginx conf dir: {NGINX_USERS_CONF_DIR}")
        print(f"[INFO] checked user dirs: {len(users_dirs)}")
        print(f"[INFO] checked deleted recycle dirs: {len(recycle_dirs)}")

    errors = reporter.print()
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
