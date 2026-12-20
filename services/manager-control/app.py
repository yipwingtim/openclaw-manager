import hmac
import json
import os
import re
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

import egress_preview as egress
import metadata_store
from hermes_auth_bridge import BridgeStore, SigningKeys
from product_capabilities import harness_access_path, HARNESS_VERSION, execution_action_capability, product_supports


PUBLIC_DIR = Path(os.environ.get("OPENCLAW_PUBLIC_DIR", "/data/docker/openclaw-public"))
DB_FILE = Path(os.environ.get("METADATA_DB_FILE") or PUBLIC_DIR / "manager.db")
DISPLAY_TIMEZONE = ZoneInfo("Asia/Shanghai")
MIXED_AUTH_ENABLED = (
    os.environ.get("MANAGER_LOCAL_AUTH_ENABLED", "false").lower()
    in {"1", "true", "yes", "on"}
    and os.environ.get("MANAGER_AUTH_PROVIDER", "nginx-basic")
    not in {"nginx-basic", "local"}
)
EXECUTOR_STALE_SECONDS = max(
    1, int(os.environ.get("MANAGER_EXECUTOR_STALE_SECONDS", "900"))
)
TOKEN_ENV = {
    "manager-user-web": "MANAGER_CONTROL_USER_WEB_TOKEN",
    "manager-admin-web": "MANAGER_CONTROL_ADMIN_WEB_TOKEN",
    "manager-executor": "MANAGER_CONTROL_EXECUTOR_TOKEN",
}
INSTANCE_AUTH_TOKEN_ENV = "MANAGER_CONTROL_INSTANCE_AUTH_TOKEN"
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
VERSION_RE = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9._-]{0,63}|sha256:[0-9a-fA-F]{64})$")
SKILL_ID_RE = re.compile(r"^[A-Za-z0-9_.@/-]{1,128}$")
MODEL_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$")
LEGACY_USER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PLATFORM_USER_IMPORT_MAX_ROWS = 100
DEFAULT_VERSION_KEYS = {
    "openclaw": "default_version.openclaw",
    "hermes": "default_version.hermes",
    "evoscientist": "default_version.evoscientist",
}
DEFAULT_EVOSCIENTIST_VERSION = "sha256:51b34e3ead2dd0549aea53032e65e975e23a9ab028f50d054ebdcf7efa6fe896"
RESOURCE_DISK_WARN_BYTES = max(0, int(os.environ.get("MANAGER_RESOURCE_DISK_WARN_BYTES", "0")))
RESOURCE_SESSION_WARN_COUNT = max(0, int(os.environ.get("MANAGER_RESOURCE_SESSION_WARN_COUNT", "0")))
PROVISIONING_SECRET_DIR = PUBLIC_DIR / ".manager-secrets"
JOB_STATUSES = {
    "queued",
    "running",
    "succeeded",
    "failed",
    "partial_failure",
    "interrupted",
    "cancelled",
}
ACTIVITY_METRICS = {
    "openclaw": {
        "sessions", "user_interactions", "model_responses", "tool_calls",
        "task_runs", "subagent_runs", "scheduled_runs", "scheduled_tokens",
        "last_activity_at_ms", "disk_bytes", "session_files",
    },
    "hermes": {
        "sessions", "messages", "tool_calls", "model_calls", "task_runs",
        "scheduled_runs", "last_activity_at_s", "disk_bytes", "session_files",
    },
    "evoscientist": {
        "sessions", "checkpoints", "writes", "write_tasks", "last_activity_at_ms",
        "disk_bytes", "session_files",
    },
}
JOB_ACTION_PARAMS = {
    "instance.start": set(),
    "instance.stop": set(),
    "instance.restart": {"reason"},
    "instance.set_basic_auth": {"enabled"},
    "instance.update_version": {"version", "restore_model_provider"},
    "instance.install_skill": {"skill_id"},
    "instance.set_model_provider": {
        "model_provider_id", "model_id", "model_base_url", "model_alias",
    },
    "instance.refresh_devices": set(),
    "instance.approve_latest_device": set(),
    "instance.delete": set(),
    "instance.restore": set(),
    "instance.purge_deleted": set(),
    "instance.cleanup_failed": set(),
    "instance.wechat_bind": set(),
    "instance.refresh_ingress": {"hermes_upload_max_body_size"},
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
_hermes_signing_keys = None


def hermes_bridge_store():
    return BridgeStore(DB_FILE)


def load_hermes_signing_keys():
    kid = os.environ.get("HERMES_AUTH_BRIDGE_ACTIVE_KID", "").strip()
    configured = os.environ.get("HERMES_AUTH_BRIDGE_SIGNING_KEYS", "").strip()
    if configured:
        key_files = dict(item.split("=", 1) for item in configured.split(","))
    else:
        key_file = os.environ.get("HERMES_AUTH_BRIDGE_SIGNING_KEY_FILE", "").strip()
        key_files = {kid: key_file} if kid and key_file else {}
    if not key_files or not kid:
        raise ValueError("Hermes auth bridge signing key is not configured")
    return SigningKeys.from_pem_files(key_files, kid)


def hermes_signing_keys():
    global _hermes_signing_keys
    if _hermes_signing_keys is None:
        _hermes_signing_keys = load_hermes_signing_keys()
    return _hermes_signing_keys


def portal_instance(instance):
    return {
        "public_id": instance["public_id"],
        "legacy_user_id": instance.get("legacy_user_id"),
        "product": instance["product"],
        "instance_name": instance["instance_name"],
        "status": instance["status"],
        "version": instance.get("openclaw_version"),
        "port": instance.get("port"),
        "access_url": instance.get("access_url"),
        "access_role": instance["access_role"],
        "created_at": instance["created_at"],
        "updated_at": instance["updated_at"],
    }


def instance_for_entry(instance_public_id, user):
    if user["role"] == "admin":
        instance = metadata_store.get_instance_by_public_id(
            instance_public_id, db_file=DB_FILE
        )
        if instance is not None:
            instance["access_role"] = "admin"
        return instance
    return metadata_store.get_instance_for_user(
        instance_public_id, user["public_id"], db_file=DB_FILE
    )


def admin_metadata_instance(instance):
    return {
        "public_id": instance["public_id"],
        "legacy_user_id": instance.get("legacy_user_id"),
        "product": instance["product"],
        "instance_name": instance["instance_name"],
        "status": instance["status"],
        "port": instance.get("port"),
        "version": instance.get("openclaw_version"),
        "basic_auth_enabled": bool(instance.get("basic_auth_enabled")),
        "created_at": instance["created_at"],
        "updated_at": instance["updated_at"],
    }


def default_version(product, conn=None):
    if product == "deepseek-harness":
        return HARNESS_VERSION
    env_defaults = {
        "openclaw": os.environ.get("OPENCLAW_VERSION", "").strip(),
        "hermes": os.environ.get("HERMES_VERSION", "v2026.7.20").strip(),
        "evoscientist": os.environ.get("EVOSCIENTIST_IMAGE", "").strip() or DEFAULT_EVOSCIENTIST_VERSION,
    }
    value = metadata_store.get_setting(DEFAULT_VERSION_KEYS[product], None, conn=conn)
    if product == "evoscientist" and value:
        value = value.rsplit("@", 1)[-1]
        if not value.startswith("sha256:") and ":" in value:
            value = value.rsplit(":", 1)[-1]
    if not value:
        value = env_defaults[product]
        if product == "evoscientist" and value:
            value = value.rsplit("@", 1)[-1]
            if not value.startswith("sha256:") and ":" in value:
                value = value.rsplit(":", 1)[-1]
    return value


def product_version_error(product, version, confirm_latest=False):
    if product == "deepseek-harness" and version != HARNESS_VERSION:
        return f"Harness requires version {HARNESS_VERSION}"
    if product == "evoscientist":
        if version != "latest" and not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", version or ""):
            return "EvoScientist version must be latest or a sha256 digest"
        if version == "latest" and not confirm_latest:
            return "latest requires explicit confirmation"
    if product == "hermes" and (version or "").startswith("sha256:"):
        return "Hermes version must be an image tag"
    return None


def configured_tokens():
    return {
        service: token
        for service, env_name in TOKEN_ENV.items()
        if (token := os.environ.get(env_name, "").strip())
    }


def service_tokens_valid(tokens):
    return len(tokens) == len(TOKEN_ENV) and len(set(tokens.values())) == len(TOKEN_ENV)


def bearer_token():
    value = request.headers.get("Authorization", "")
    if not value.lower().startswith("bearer "):
        return ""
    return value.split(None, 1)[1].strip()


def actor_public_id():
    return request.headers.get("X-Actor-User-Public-Id", "").strip()


def member_payload(member):
    return {
        "user_public_id": member["user_public_id"],
        "username": member["username"],
        "display_name": member["display_name"],
        "role": member["role"],
    }


def execution_job_payload(
    job,
    actor_user_public_id=None,
    instance_public_id=None,
):
    return {
        "request_id": job["request_id"],
        "parent_request_id": job["parent_request_id"],
        "actor_user_public_id": actor_user_public_id
        or job.get("actor_user_public_id"),
        "instance_public_id": instance_public_id
        or job.get("instance_public_id"),
        "action": job["action"],
        "params": json.loads(job["params_json"]),
        "status": job["status"],
        "current_step": job["current_step"],
        "error_summary": job["error_summary"],
        "output": job["output"],
    }


def device_batch_child_payload(job):
    value = execution_job_payload(job)
    output = job.get("output") or ""
    if job["status"] in {"queued", "running"}:
        summary = job["status"]
    elif job["status"] != "succeeded":
        summary = job.get("error_summary") or "failed"
    elif "No pending device request found" in output:
        summary = "No pending request"
    elif job["action"] == "instance.refresh_devices" and re.search(
        r"^Pending(?:\s*\([1-9][0-9]*\)|\s*$)", output, re.MULTILINE
    ):
        summary = "Pending request found"
    elif job["action"] == "instance.approve_latest_device":
        summary = "Approved successfully"
    else:
        summary = "No pending request"
    value["summary"] = summary
    value["output"] = None
    return value


def action_batch_child_payload(job):
    value = execution_job_payload(job)
    value["summary"] = (
        job["status"]
        if job["status"] in {"queued", "running", "succeeded"}
        else job.get("error_summary") or job["status"]
    )
    value["output"] = None
    return value


def validate_model_provider_params(params):
    provider_id = params.get("model_provider_id")
    model_id = params.get("model_id")
    base_url = params.get("model_base_url")
    alias = params.get("model_alias")
    if not isinstance(provider_id, str) or not MODEL_PROVIDER_ID_RE.fullmatch(provider_id):
        return "invalid model_provider_id"
    if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
        return "invalid model_id"
    if not isinstance(base_url, str) or len(base_url) > 2048:
        return "invalid model_base_url"
    if base_url:
        parsed_url = urllib.parse.urlparse(base_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            return "invalid model_base_url"
    if not isinstance(alias, str) or not alias or len(alias) > 128 or any(
        ord(character) < 32 for character in alias
    ):
        return "invalid model_alias"
    return None


def create_batch_child_payload(job):
    value = execution_job_payload(job)
    value["params"] = {}
    value["summary"] = (
        job["status"]
        if job["status"] in {"queued", "running", "succeeded"}
        else job.get("error_summary") or job["status"]
    )
    return value


def authenticated_user_payload(user):
    display_name = user["display_name"]
    if user.get("provider") == "campus-uis":
        try:
            profile = json.loads(user.get("identity_profile_json") or "{}")
            display_name = profile.get("user_name") or profile.get("display_name") or display_name
        except (TypeError, ValueError):
            pass
    return {
        "id": user["id"],
        "public_id": user["public_id"],
        "username": user["username"],
        "display_name": display_name,
        "email": user["email"],
        "role": user["role"],
        "status": user["status"],
        "provider": user["provider"],
        "session_kind": user["session_kind"],
        "csrf_token": user["csrf_token"],
    }


def executor_instance_payload(instance):
    return {
        "public_id": instance["public_id"],
        "legacy_user_id": instance.get("legacy_user_id"),
        "product": instance["product"],
        "runtime_identifier": instance["runtime_identifier"],
        "data_path": instance.get("data_path"),
        "port": instance.get("port"),
        "basic_auth_enabled": bool(instance.get("basic_auth_enabled")),
        "status": instance["status"],
        "restore_state": instance.get("restore_state"),
        "access_role": instance.get("access_role"),
        "version": instance.get("openclaw_version"),
    }


def require_services(*allowed_services):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            tokens = configured_tokens()
            if not service_tokens_valid(tokens):
                return jsonify({"error": "manager-control service tokens are invalid"}), 503
            provided = bearer_token()
            service = next(
                (
                    name
                    for name, token in tokens.items()
                    if provided and hmac.compare_digest(provided, token)
                ),
                None,
            )
            if service is None:
                return jsonify({"error": "invalid service token"}), 401
            if service not in allowed_services:
                return jsonify({"error": "service is not allowed"}), 403
            g.source_service = service
            return view(*args, **kwargs)

        return wrapped

    return decorator


def require_instance_auth(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        expected = os.environ.get(INSTANCE_AUTH_TOKEN_ENV, "").strip()
        provided = bearer_token()
        if not expected:
            return jsonify({"error": "instance auth token is not configured"}), 503
        if not provided or not hmac.compare_digest(provided, expected):
            return jsonify({"error": "invalid service token"}), 401
        g.source_service = "instance-auth-proxy"
        return view(*args, **kwargs)
    return wrapped


@app.get("/health")
def health():
    tokens_valid = service_tokens_valid(configured_tokens())
    try:
        load_hermes_signing_keys()
        signing_ready = True
    except (OSError, TypeError, ValueError):
        signing_ready = False
    try:
        with metadata_store.connect(DB_FILE, readonly=True) as conn:
            version = conn.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]
    except metadata_store.DATABASE_ERROR + (RuntimeError, OSError):
        return jsonify(
            {
                "ok": False,
                "hermes_signing_ready": signing_ready,
                "schema_version": None,
                "service_tokens_configured": tokens_valid,
            }
        ), 503
    ready = version == 8 and tokens_valid and signing_ready
    return jsonify(
        {
            "ok": ready,
            "hermes_signing_ready": signing_ready,
            "schema_version": version,
            "service_tokens_configured": tokens_valid,
        }
    ), (
        200 if ready else 503
    )


@app.get("/internal/v1/auth/session")
@require_services("manager-user-web", "manager-admin-web")
def resolve_auth_session():
    token_hash = request.args.get("token_hash", "")
    provider = request.args.get("provider", "")
    if not token_hash or not provider:
        return jsonify({"error": "token_hash and provider are required"}), 400
    if not MIXED_AUTH_ENABLED:
        metadata_store.activate_auth_provider(provider, db_file=DB_FILE)
    user = metadata_store.get_session(token_hash, db_file=DB_FILE)
    if user is None or user["provider"] != provider or user["status"] != "active":
        return jsonify({"error": "active session not found"}), 404
    if g.source_service == "manager-admin-web" and user["role"] != "admin":
        return jsonify({"error": "administrator role is required"}), 403
    return jsonify({"user": authenticated_user_payload(user)})


@app.get("/internal/v1/instance-access/<instance_public_id>")
@require_instance_auth
def authorize_instance_access(instance_public_id):
    token_hash = request.args.get("token_hash", "")
    if not re.fullmatch(r"[0-9a-f]{64}", token_hash):
        return jsonify({"error": "valid token_hash is required"}), 400
    user = metadata_store.get_session(token_hash, db_file=DB_FILE)
    required_provider = os.environ.get("MANAGER_AUTH_PROVIDER", "").strip()
    if (
        user is None
        or user["status"] != "active"
        or required_provider in {"", "local", "nginx-basic"}
        or user["provider"] != required_provider
    ):
        return jsonify({"error": "active session not found"}), 401
    instance = instance_for_entry(instance_public_id, user)
    if instance is None or instance["status"] not in {"active", "stopped"}:
        return jsonify({"error": "instance access is forbidden"}), 403
    if instance["product"] == "deepseek-harness" and (
        user["provider"] != "campus-uis" or instance["owner_user_id"] != user["id"]
    ):
        return jsonify({"error": "instance access is forbidden"}), 403
    return jsonify({"allowed": True, "identity": user["public_id"]})


@app.post("/internal/v1/hermes-auth/authorize")
@require_services("manager-user-web")
def authorize_hermes_bridge():
    payload = request.get_json(silent=True) or {}
    required = ("client_id", "redirect_uri", "code_challenge", "session_hash")
    if any(not isinstance(payload.get(key), str) or not payload[key] for key in required):
        return jsonify({"error": "invalid_request"}), 400
    try:
        ttl = max(1, int(os.environ.get("HERMES_AUTH_BRIDGE_GRANT_TTL_SECONDS", "60")))
        code = hermes_bridge_store().issue_grant(
            client_id=payload["client_id"],
            instance_id=None,
            user_id=None,
            session_id=payload["session_hash"],
            redirect_uri=payload["redirect_uri"],
            code_challenge=payload["code_challenge"],
            ttl=ttl,
        )
    except ValueError:
        return jsonify({"error": "access_denied"}), 403
    except metadata_store.DATABASE_ERROR:
        return jsonify({"error": "temporarily_unavailable"}), 503
    return jsonify({"code": code})


@app.post("/internal/v1/hermes-auth/token")
@require_services("manager-user-web")
def redeem_hermes_bridge():
    payload = request.get_json(silent=True) or {}
    required = ("code", "client_id", "client_secret", "redirect_uri", "code_verifier")
    if any(not isinstance(payload.get(key), str) or not payload[key] for key in required):
        return jsonify({"error": "invalid_request"}), 400
    try:
        ttl = max(1, int(os.environ.get("HERMES_AUTH_BRIDGE_TOKEN_TTL_SECONDS", "900")))
        keys = hermes_signing_keys()
        issuer = os.environ["HERMES_AUTH_BRIDGE_ISSUER"]
    except (KeyError, ValueError, OSError):
        return jsonify({"error": "temporarily_unavailable"}), 503
    try:
        token = hermes_bridge_store().redeem(
            code=payload["code"], client_id=payload["client_id"],
            secret=payload["client_secret"], redirect_uri=payload["redirect_uri"],
            verifier=payload["code_verifier"],
            issue_token=lambda principal: keys.issue_access_token(principal, issuer, ttl=ttl),
        )
    except ValueError:
        return jsonify({"error": "invalid_grant"}), 400
    except metadata_store.DATABASE_ERROR:
        return jsonify({"error": "temporarily_unavailable"}), 503
    except OSError:
        return jsonify({"error": "temporarily_unavailable"}), 503
    return jsonify({"access_token": token, "token_type": "Bearer", "expires_in": ttl})


@app.get("/internal/v1/hermes-auth/jwks.json")
@require_services("manager-user-web")
def hermes_bridge_jwks():
    try:
        return jsonify(hermes_signing_keys().jwks())
    except (ValueError, OSError):
        return jsonify({"error": "temporarily_unavailable"}), 503


@app.post("/internal/v1/executor/hermes-auth/clients/<instance_public_id>")
@require_services("manager-executor")
def create_hermes_bridge_client(instance_public_id):
    payload = request.get_json(silent=True) or {}
    required = ("client_id", "client_secret", "redirect_uri")
    if any(not isinstance(payload.get(key), str) or not payload[key] for key in required):
        return jsonify({"error": "invalid client metadata"}), 400
    instance = metadata_store.get_instance_by_public_id(instance_public_id, db_file=DB_FILE)
    if instance is None or instance["product"] != "hermes":
        return jsonify({"error": "Hermes instance not found"}), 404
    try:
        hermes_bridge_store().create_client(
            instance["id"], payload["client_id"], payload["client_secret"],
            payload["redirect_uri"],
        )
    except (ValueError,) + metadata_store.INTEGRITY_ERROR:
        return jsonify({"error": "could not create Hermes auth client"}), 409
    return "", 204


@app.delete("/internal/v1/executor/hermes-auth/clients/<instance_public_id>")
@require_services("manager-executor")
def delete_hermes_bridge_client(instance_public_id):
    instance = metadata_store.get_instance_by_public_id(instance_public_id, db_file=DB_FILE)
    if instance is None:
        return "", 204
    with hermes_bridge_store().connect() as conn:
        conn.execute("DELETE FROM hermes_auth_clients WHERE instance_id = ?", (instance["id"],))
    return "", 204


@app.get("/internal/v1/instances/<instance_public_id>/entry")
@require_services("manager-user-web")
def get_instance_entry(instance_public_id):
    actor_id = actor_public_id()
    user = metadata_store.get_user_by_public_id(actor_id, db_file=DB_FILE) if actor_id else None
    if user is None or user["status"] != "active":
        return jsonify({"error": "active actor is required"}), 403
    instance = instance_for_entry(instance_public_id, user)
    if instance is None or instance["status"] not in {"active", "stopped"}:
        return jsonify({"error": "instance access is forbidden"}), 403
    if instance["product"] == "deepseek-harness" and instance["owner_user_id"] != user["id"]:
        return jsonify({"error": "instance access is forbidden"}), 403
    return jsonify({"instance": portal_instance(instance)})


@app.delete("/internal/v1/auth/session")
@require_services("manager-user-web", "manager-admin-web")
def delete_auth_session():
    payload = request.get_json(silent=True) or {}
    token_hash = payload.get("token_hash")
    if not isinstance(token_hash, str) or not token_hash:
        return jsonify({"error": "token_hash is required"}), 400
    metadata_store.delete_session(token_hash, db_file=DB_FILE)
    return "", 204


@app.delete("/internal/v1/auth/external-session")
@require_services("manager-user-web")
def delete_external_auth_session():
    payload = request.get_json(silent=True) or {}
    external_token_hash = payload.get("external_token_hash")
    if not isinstance(external_token_hash, str) or not re.fullmatch(
        r"[0-9a-f]{64}", external_token_hash
    ):
        return jsonify({"error": "external_token_hash is required"}), 400
    metadata_store.delete_session_by_external_token(
        external_token_hash, db_file=DB_FILE
    )
    return "", 204


@app.get("/internal/v1/auth/identity")
@require_services("manager-user-web", "manager-admin-web")
def resolve_auth_identity():
    provider = request.args.get("provider", "")
    subject = request.args.get("subject", "")
    if not provider or not subject:
        return jsonify({"error": "provider and subject are required"}), 400
    if not MIXED_AUTH_ENABLED:
        metadata_store.activate_auth_provider(provider, db_file=DB_FILE)
    user = metadata_store.get_user_by_identity(provider, subject, db_file=DB_FILE)
    if user is None or user["status"] != "active":
        return jsonify({"error": "active identity not found"}), 404
    if g.source_service == "manager-admin-web" and user["role"] != "admin":
        return jsonify({"error": "administrator role is required"}), 403
    user = {**user, "provider": provider, "session_kind": "proxy", "csrf_token": ""}
    return jsonify({"user": authenticated_user_payload(user)})


@app.post("/internal/v1/auth/external-login")
@require_services("manager-user-web", "manager-admin-web")
def external_auth_login():
    payload = request.get_json(silent=True) or {}
    required = {"provider", "subject", "token_hash", "csrf_token", "expires_at"}
    if any(not isinstance(payload.get(field), str) or not payload[field] for field in required):
        return jsonify({"error": "invalid external login payload"}), 400
    external_token_hash = payload.get("external_token_hash")
    if external_token_hash is not None and (
        not isinstance(external_token_hash, str)
        or not re.fullmatch(r"[0-9a-f]{64}", external_token_hash)
    ):
        return jsonify({"error": "invalid external login payload"}), 400
    if not MIXED_AUTH_ENABLED:
        metadata_store.activate_auth_provider(payload["provider"], db_file=DB_FILE)
    user = metadata_store.get_user_by_identity(
        payload["provider"], payload["subject"], db_file=DB_FILE
    )
    if user is None or user["status"] != "active":
        return jsonify({"error": "active identity not found"}), 403
    if g.source_service == "manager-admin-web" and user["role"] != "admin":
        return jsonify({"error": "administrator role is required"}), 403
    metadata_store.record_identity_login(
        payload["provider"], payload["subject"], payload.get("profile", {}), db_file=DB_FILE
    )
    metadata_store.create_session(
        payload["token_hash"], user["id"], payload["provider"],
        payload["csrf_token"], payload["expires_at"],
        session_kind="admin" if g.source_service == "manager-admin-web" else "user",
        external_token_hash=external_token_hash,
        db_file=DB_FILE,
    )
    session = metadata_store.get_session(payload["token_hash"], db_file=DB_FILE)
    return jsonify({"user": authenticated_user_payload(session)})


@app.post("/internal/v1/auth/emergency-login")
@require_services("manager-admin-web")
def emergency_auth_login():
    payload = request.get_json(silent=True) or {}
    required = {"username", "provider", "token_hash", "csrf_token", "expires_at"}
    if any(not isinstance(payload.get(field), str) or not payload[field] for field in required):
        return jsonify({"error": "invalid emergency login payload"}), 400
    user = metadata_store.get_user_by_username(payload["username"], db_file=DB_FILE)
    if user is None or user["status"] != "active" or user["role"] != "admin":
        return jsonify({"error": "active administrator not found"}), 403
    metadata_store.create_session(
        payload["token_hash"], user["id"], payload["provider"],
        payload["csrf_token"], payload["expires_at"], session_kind="emergency",
        db_file=DB_FILE,
    )
    session = metadata_store.get_session(payload["token_hash"], db_file=DB_FILE)
    return jsonify({"user": authenticated_user_payload(session)})


@app.post("/internal/v1/auth/local-login")
@require_services("manager-user-web", "manager-admin-web")
def local_auth_login():
    payload = request.get_json(silent=True) or {}
    required = {"username", "password", "token_hash", "csrf_token", "expires_at"}
    if any(not isinstance(payload.get(field), str) or not payload[field] for field in required):
        return jsonify({"error": "invalid local login payload"}), 400
    if not MIXED_AUTH_ENABLED:
        metadata_store.activate_auth_provider("local", db_file=DB_FILE)
    user = metadata_store.get_user_by_identity(
        "local",
        metadata_store.normalize_username(payload["username"]),
        db_file=DB_FILE,
    )
    credential = (
        metadata_store.get_local_credential(user["id"], db_file=DB_FILE)
        if user
        else None
    )
    locked = False
    if credential and credential.get("locked_until"):
        try:
            locked = datetime.fromisoformat(credential["locked_until"]) > datetime.now(
                timezone.utc
            )
        except ValueError:
            locked = True
    valid = (
        user is not None
        and user["status"] == "active"
        and credential is not None
        and not locked
        and check_password_hash(credential["password_hash"], payload["password"])
    )
    if not valid:
        if user and credential and not locked:
            metadata_store.record_login_failure(user["id"], db_file=DB_FILE)
        return jsonify({"error": "invalid username or password"}), 401
    if g.source_service == "manager-admin-web" and user["role"] != "admin":
        return jsonify({"error": "administrator role is required"}), 403
    metadata_store.reset_login_failures(user["id"], db_file=DB_FILE)
    metadata_store.create_session(
        payload["token_hash"],
        user["id"],
        "local",
        payload["csrf_token"],
        payload["expires_at"],
        session_kind="admin" if g.source_service == "manager-admin-web" else "user",
        db_file=DB_FILE,
    )
    session = metadata_store.get_session(payload["token_hash"], db_file=DB_FILE)
    return jsonify({"user": authenticated_user_payload(session)})


@app.get("/internal/v1/users/<user_public_id>/instances")
@require_services("manager-user-web", "manager-admin-web")
def user_instances(user_public_id):
    if g.source_service == "manager-user-web":
        if actor_public_id() != user_public_id:
            return jsonify({"error": "user service cannot impersonate another user"}), 403
        actor = metadata_store.get_user_by_public_id(
            user_public_id,
            db_file=DB_FILE,
        )
        if actor is None or actor["status"] != "active":
            return jsonify({"error": "active actor user is required"}), 403
    instances = metadata_store.list_instances_for_user(
        user_public_id,
        db_file=DB_FILE,
    )
    return jsonify({"instances": [portal_instance(instance) for instance in instances]})


@app.get("/internal/v1/admin/instances")
@require_services("manager-admin-web")
def admin_instances():
    instances = metadata_store.list_instances(db_file=DB_FILE)
    snapshots = {
        item["instance_public_id"]: item
        for item in metadata_store.list_latest_activity_snapshots(db_file=DB_FILE)
    }

    def resource_usage(instance):
        snapshot = snapshots.get(instance["public_id"]) or {}
        metrics = snapshot.get("metrics") or {}
        status = (
            "failed" if snapshot.get("status") == "failed"
            else "success" if {"disk_bytes", "session_files"} <= set(metrics)
            else "uncollected"
        )
        return {
            "status": status,
            "disk_bytes": metrics.get("disk_bytes"),
            "session_file_count": metrics.get("session_files"),
            "collected_at": snapshot.get("collected_at"),
            "error": snapshot.get("error_summary"),
            "warnings": [name for name, enabled in (
                ("disk_bytes", status == "success" and RESOURCE_DISK_WARN_BYTES and metrics["disk_bytes"] >= RESOURCE_DISK_WARN_BYTES),
                ("session_file_count", status == "success" and RESOURCE_SESSION_WARN_COUNT and metrics["session_files"] >= RESOURCE_SESSION_WARN_COUNT),
            ) if enabled],
        }
    return jsonify(
        {
            "instances": [
                {
                    "public_id": instance["public_id"],
                    "legacy_user_id": instance.get("legacy_user_id"),
                    "product": instance["product"],
                    "instance_name": instance["instance_name"],
                    "status": instance["status"],
                    "restore_state": instance.get("restore_state"),
                    "access_url": instance.get("access_url"),
                    "version": instance.get("openclaw_version"),
                    "basic_auth_enabled": bool(instance.get("basic_auth_enabled")),
                    "resource_usage": resource_usage(instance),
                    "owner_username": instance.get("owner_username"),
                    "capabilities": sorted(
                        capability
                        for capability in (
                            "basic_auth", "update_version", "skill_install", "device_pairing",
                            "delete", "restore", "purge_deleted", "cleanup_failed", "batch_set_model_provider",
                        )
                        if product_supports(instance["product"], capability)
                    ),
                }
                for instance in instances
            ]
        }
    )


@app.get("/internal/v1/admin/instances/<instance_public_id>/usage")
@require_services("manager-admin-web")
def admin_instance_usage(instance_public_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", instance_public_id):
        return jsonify({"error": "invalid instance id"}), 400
    start = request.args.get("start", "").strip()
    end = request.args.get("end", "").strip()
    try:
        page = int(request.args.get("page", 1))
        per_page = int(request.args.get("per_page", 20))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid pagination"}), 400
    if page < 1 or per_page not in {10, 20, 50, 100}:
        return jsonify({"error": "invalid pagination"}), 400
    if any(value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) for value in (start, end)):
        return jsonify({"error": "invalid date"}), 400
    if start:
        start = datetime.fromisoformat(start).replace(tzinfo=DISPLAY_TIMEZONE).isoformat()
    if end:
        end = (datetime.fromisoformat(end) + timedelta(days=1)).replace(
            tzinfo=DISPLAY_TIMEZONE
        ).isoformat()
    try:
        return jsonify(metadata_store.get_model_usage(
            instance_public_id, start, end, page=page, per_page=per_page,
            db_file=DB_FILE,
        ))
    except ValueError:
        return jsonify({"error": "instance not found"}), 404


@app.get("/internal/v1/admin/users")
@require_services("manager-admin-web")
def admin_users():
    with metadata_store.connect(DB_FILE) as conn:
        users = conn.execute(
            """
            SELECT
                u.public_id, u.username, u.display_name, u.role, u.status,
                u.provisioning_source,
                GROUP_CONCAT(DISTINCT i.provider) AS identity_providers
            FROM users u
            LEFT JOIN user_identities i ON i.user_id = u.id
            WHERE u.status != 'deleted'
            GROUP BY u.id
            ORDER BY u.normalized_username
            """
        ).fetchall()
    return jsonify({"users": [
        {
            **dict(user),
            "identity_providers": sorted(
                filter(None, (user["identity_providers"] or "").split(","))
            ),
        }
        for user in users
    ]})


@app.get("/internal/v1/admin/platform-users")
@require_services("manager-admin-web")
def admin_platform_users():
    provider = request.args.get("provider", "all").strip().lower()
    status = request.args.get("status", "all").strip().lower()
    query = request.args.get("q", "").strip()
    try:
        page = int(request.args.get("page", "1"))
        per_page = int(request.args.get("per_page", "20"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid pagination"}), 400
    if (
        provider not in {"all", "local", "campus-uis"}
        or status not in {"all", "active", "disabled", "locked"}
        or page < 1
        or per_page not in {10, 20, 50, 100}
        or len(query) > 128
    ):
        return jsonify({"error": "invalid platform user filters"}), 400

    conditions = ["u.status != 'deleted'"]
    params = []
    if provider != "all":
        conditions.append(
            "EXISTS (SELECT 1 FROM user_identities WHERE user_id = u.id AND provider = ?)"
        )
        params.append(provider)
    if status != "all":
        conditions.append("u.status = ?")
        params.append(status)
    if query:
        conditions.append(
            """
            (INSTR(LOWER(u.username), LOWER(?)) > 0
             OR INSTR(LOWER(COALESCE(u.display_name, '')), LOWER(?)) > 0
             OR EXISTS (
                 SELECT 1 FROM user_identities
                 WHERE user_id = u.id AND provider = 'campus-uis'
                   AND INSTR(LOWER(subject), LOWER(?)) > 0
             ))
            """
        )
        params.extend([query, query, query])
    where = " AND ".join(conditions)

    with metadata_store.connect(DB_FILE) as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM users u WHERE {where}", params
        ).fetchone()[0]
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        users = conn.execute(
            f"""
            SELECT
                u.public_id, u.username, u.display_name, u.role, u.status,
                u.provisioning_source,
                (SELECT subject FROM user_identities
                 WHERE user_id = u.id AND provider = 'campus-uis'
                 LIMIT 1) AS uis_user_id,
                (SELECT GROUP_CONCAT(provider) FROM user_identities
                 WHERE user_id = u.id) AS identity_providers
            FROM users u
            WHERE {where}
            ORDER BY u.normalized_username
            LIMIT ? OFFSET ?
            """,
            [*params, per_page, (page - 1) * per_page],
        ).fetchall()
    return jsonify({
        "users": [
            {
                **dict(user),
                "identity_providers": sorted(
                    filter(None, (user["identity_providers"] or "").split(","))
                ),
            }
            for user in users
        ],
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
        },
    })


def import_error_message(provider, exc):
    message = str(exc)
    if provider == "local" and not message.startswith("local username already exists:"):
        return "local credential import failed"
    return message


def validate_platform_user_import(provider, rows):
    if provider not in {"campus-uis", "local"} or not isinstance(rows, list):
        raise ValueError("invalid platform user import")
    if not 1 <= len(rows) <= PLATFORM_USER_IMPORT_MAX_ROWS:
        raise ValueError("platform user import must contain 1 to 100 rows")
    required = {"user_id", "name"} if provider == "campus-uis" else {
        "username", "name", "password",
    }
    allowed = required | ({"email", "status"} if provider == "campus-uis" else {"email"})
    identities = set()
    normalized_rows = []
    for number, raw in enumerate(rows, 2):
        if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - allowed:
            raise ValueError(f"row {number}: invalid columns")
        row = {
            key: value if key == "password" or not isinstance(value, str) else value.strip()
            for key, value in raw.items()
        }
        if any(not isinstance(row[key], str) or not row[key] for key in required):
            raise ValueError(f"row {number}: required value is missing")
        identity = row["user_id"] if provider == "campus-uis" else metadata_store.normalize_username(row["username"])
        if len(identity) > 128 or len(row["name"]) > 128:
            raise ValueError(f"row {number}: identity or name is too long")
        if identity in identities:
            raise ValueError(f"row {number}: duplicate identity")
        identities.add(identity)
        email = row.get("email", "")
        if not isinstance(email, str) or email and not metadata_store.valid_email(email):
            raise ValueError(f"row {number}: invalid email")
        if provider == "campus-uis":
            status = row.get("status", "")
            if not isinstance(status, str) or status not in {"", "active", "disabled", "locked"}:
                raise ValueError(f"row {number}: invalid status")
        elif not 12 <= len(row["password"]) <= 1024:
            raise ValueError(f"row {number}: password must contain 12 to 1024 characters")
        normalized_rows.append(row)
    return normalized_rows


@app.post("/internal/v1/admin/platform-users/import")
@require_services("manager-admin-web")
def import_platform_users():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict) or set(payload) != {"provider", "rows"}:
        return jsonify({"error": "invalid platform user import"}), 400
    provider = payload.get("provider")
    try:
        rows = validate_platform_user_import(provider, payload.get("rows"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        with metadata_store.connect(DB_FILE) as conn:
            actor = metadata_store.get_user_by_public_id(actor_public_id(), conn=conn)
            if actor is None or actor["status"] != "active" or actor["role"] != "admin":
                return jsonify({"error": "active administrator not found"}), 403
            created = updated = 0
            if provider == "campus-uis":
                created, updated, _ = metadata_store.import_uis_users(rows, conn=conn)
            else:
                for row in rows:
                    if metadata_store.get_user_by_username(row["username"], conn=conn):
                        raise ValueError(f"local username already exists: {row['username']!r}")
                    user = metadata_store.create_user(
                        row["username"], display_name=row["name"],
                        email=row.get("email") or None, provisioning_source="local-import",
                        conn=conn,
                    )
                    subject = metadata_store.normalize_username(user["username"])
                    metadata_store.upsert_identity(
                        user["id"], "local", subject, user["username"], conn=conn
                    )
                    metadata_store.set_local_credential(
                        user["id"], generate_password_hash(row["password"], method="scrypt"),
                        conn=conn,
                    )
                    created += 1
            metadata_store.record_operation(
                action="platform_user.import", status="success",
                actor_user_id=actor["id"], source_service=g.source_service,
                message=f"provider={provider} rows={len(rows)} created={created} updated={updated}",
                conn=conn,
            )
    except metadata_store.DATABASE_ERROR + (ValueError,) as exc:
        return jsonify({"error": import_error_message(provider, exc)}), 409
    return jsonify({"created": created, "updated": updated})


@app.patch("/internal/v1/admin/users/<user_public_id>/status")
@require_services("manager-admin-web")
def update_admin_user_status(user_public_id):
    payload = request.get_json(silent=True) or {}
    new_status = payload.get("status")
    if set(payload) != {"status"} or new_status not in {"active", "disabled", "locked"}:
        return jsonify({"error": "invalid user status"}), 400

    with metadata_store.connect(DB_FILE) as conn:
        actor = metadata_store.get_user_by_public_id(actor_public_id(), conn=conn)
        if actor is None or actor["status"] != "active" or actor["role"] != "admin":
            return jsonify({"error": "active administrator not found"}), 403
        target = metadata_store.get_user_by_public_id(user_public_id, conn=conn)
        if target is None:
            return jsonify({"error": "platform user not found"}), 404
        if target["id"] == actor["id"] and new_status != "active":
            return jsonify({"error": "administrator cannot disable or lock self"}), 409

        conn.execute(
            "UPDATE users SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, metadata_store.utc_now(), target["id"]),
        )
        if new_status != "active":
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (target["id"],))
        metadata_store.record_operation(
            action="platform_user.status",
            status="success",
            actor_user_id=actor["id"],
            source_service=g.source_service,
            message=f"user={target['public_id']} status={new_status}",
            conn=conn,
        )
        updated = conn.execute(
            """
            SELECT public_id, username, display_name, role, status, provisioning_source
            FROM users WHERE id = ?
            """,
            (target["id"],),
        ).fetchone()
    return jsonify({"user": dict(updated)})


@app.post("/internal/v1/admin/instances")
@require_services("manager-admin-web")
def create_admin_instance():
    payload = request.get_json(silent=True) or {}
    allowed = {
        "request_id", "actor_user_public_id", "owner_user_public_id",
        "owner_identity_type", "owner_identity",
        "legacy_user_id", "instance_name", "product",
        "basic_auth_enabled", "basic_auth_password", "version", "confirm_latest",
    }
    if set(payload) - allowed:
        return jsonify({"error": "unsupported instance fields"}), 400
    request_id = payload.get("request_id")
    actor_public_id = payload.get("actor_user_public_id")
    owner_public_id = payload.get("owner_user_public_id")
    owner_identity_type = payload.get("owner_identity_type")
    owner_identity = payload.get("owner_identity")
    legacy_user_id = payload.get("legacy_user_id")
    instance_name = payload.get("instance_name")
    product = payload.get("product")
    basic_auth_enabled = payload.get("basic_auth_enabled")
    password = payload.get("basic_auth_password")
    version = payload.get("version")
    confirm_latest = payload.get("confirm_latest", False)
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        return jsonify({"error": "invalid request_id"}), 400
    if owner_public_id is not None and (
        owner_identity_type is not None or owner_identity is not None
    ):
        return jsonify({"error": "owner fields are mutually exclusive"}), 400
    if owner_public_id is None:
        if owner_identity_type not in {"local", "campus-uis"}:
            return jsonify({"error": "invalid owner_identity_type"}), 400
        if not isinstance(owner_identity, str) or not owner_identity.strip() or len(owner_identity) > 128:
            return jsonify({"error": "invalid owner_identity"}), 400
        owner_identity = owner_identity.strip()
    if not isinstance(legacy_user_id, str) or not LEGACY_USER_ID_RE.fullmatch(legacy_user_id):
        return jsonify({"error": "invalid legacy_user_id"}), 400
    if not isinstance(instance_name, str) or not instance_name.strip() or len(instance_name) > 128:
        return jsonify({"error": "invalid instance_name"}), 400
    if not isinstance(product, str) or not product_supports(product, "create"):
        return jsonify({"error": "instance product does not support create"}), 400
    if product == "deepseek-harness" and owner_identity_type != "campus-uis":
        return jsonify({"error": "Harness requires a campus-uis owner"}), 400
    if product == "deepseek-harness":
        try:
            harness_access_path(legacy_user_id)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    if product in {"hermes", "deepseek-harness"}:
        if password is not None or basic_auth_enabled not in {None, False}:
            return jsonify({"error": f"{product.capitalize()} does not accept Basic Auth credentials"}), 400
        basic_auth_enabled = False
    elif not isinstance(basic_auth_enabled, bool):
        return jsonify({"error": "basic_auth_enabled must be a boolean"}), 400
    if product == "evoscientist" and not basic_auth_enabled:
        return jsonify({"error": f"{product} requires Basic Auth"}), 400
    if product not in {"hermes", "deepseek-harness"} and (not isinstance(password, str) or not password):
        return jsonify({"error": "basic_auth_password is required"}), 400
    if version is not None and (not isinstance(version, str) or not VERSION_RE.fullmatch(version)):
        return jsonify({"error": "version must be valid"}), 400
    if not isinstance(confirm_latest, bool):
        return jsonify({"error": "confirm_latest must be a boolean"}), 400
    if product == "evoscientist" and version == "latest" and not confirm_latest:
        return jsonify({"error": "latest requires explicit confirmation"}), 400
    if version is None:
        with metadata_store.connect(DB_FILE) as conn:
            version = default_version(product, conn=conn)
    if error := product_version_error(product, version, confirm_latest):
        return jsonify({"error": error}), 400

    existing_job = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if existing_job is not None:
        if (
            existing_job["action"] == "instance.create"
            and existing_job.get("actor_user_public_id") == actor_public_id
            and existing_job.get("instance_public_id")
        ):
            instance = metadata_store.get_instance_by_public_id(
                existing_job["instance_public_id"], db_file=DB_FILE
            )
            return jsonify(
                {"instance": admin_metadata_instance(instance), "job": execution_job_payload(existing_job)}
            ), 202
        return jsonify({"error": "request_id already used for another operation"}), 409

    secret_path = PROVISIONING_SECRET_DIR / secrets.token_urlsafe(32)
    try:
        actor = metadata_store.get_user_by_public_id(actor_public_id, db_file=DB_FILE)
        if owner_public_id is not None:
            owner = metadata_store.get_user_by_public_id(owner_public_id, db_file=DB_FILE)
        elif owner_identity_type == "local":
            owner = metadata_store.get_user_by_username(owner_identity, db_file=DB_FILE)
        else:
            owner = metadata_store.get_user_by_identity(
                "campus-uis", owner_identity, db_file=DB_FILE
            )
        if actor is None or actor["status"] != "active" or actor["role"] != "admin":
            raise ValueError("active administrator not found")
        if owner is None or owner["status"] != "active":
            raise ValueError("active owner user not found")
        owner_public_id = owner["public_id"]
        params = {"version": version} if version else {}
        if product not in {"hermes", "deepseek-harness"}:
            PROVISIONING_SECRET_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            PROVISIONING_SECRET_DIR.chmod(0o700)
            descriptor = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as secret_file:
                secret_file.write(password)
            params["secret_path"] = str(secret_path)
        with metadata_store.connect(DB_FILE) as conn:
            instance = metadata_store.create_instance(
                owner_public_id=owner_public_id,
                product=product,
                instance_name=instance_name.strip(),
                legacy_user_id=legacy_user_id,
                runtime_identifier=f"{product}_{legacy_user_id}",
                status="provisioning",
                basic_auth_enabled=basic_auth_enabled,
                conn=conn,
            )
            job = metadata_store.create_execution_job(
                request_id=request_id,
                actor_user_id=actor["id"],
                instance_public_id=instance["public_id"],
                action="instance.create",
                params=params,
                conn=conn,
            )
    except ValueError as exc:
        secret_path.unlink(missing_ok=True)
        return jsonify({"error": str(exc)}), 409
    except Exception:
        secret_path.unlink(missing_ok=True)
        raise
    return jsonify({"instance": admin_metadata_instance(instance), "job": execution_job_payload(job)}), 202


@app.post("/internal/v1/admin/instance-batches")
@require_services("manager-admin-web")
def create_instance_batch():
    payload = request.get_json(silent=True) or {}
    if set(payload) - {"request_id", "actor_user_public_id", "instances"}:
        return jsonify({"error": "unsupported batch fields"}), 400
    request_id = payload.get("request_id")
    actor_public_id = payload.get("actor_user_public_id")
    rows = payload.get("instances")
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        return jsonify({"error": "invalid request_id"}), 400
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        return jsonify({"error": "instances must contain 1-100 rows"}), 400
    existing = metadata_store.get_execution_job(request_id, db_file=DB_FILE)

    allowed = {
        "owner_user_public_id", "owner_identity_type", "owner_identity",
        "legacy_user_id", "instance_name", "product",
        "basic_auth_enabled", "basic_auth_password", "version", "confirm_latest",
    }
    legacy_ids = []
    summaries = []
    prepared_rows = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) - allowed:
            return jsonify({"error": f"invalid fields in row {index}"}), 400
        owner_public_id = row.get("owner_user_public_id")
        owner_identity_type = row.get("owner_identity_type")
        owner_identity = row.get("owner_identity")
        if owner_public_id is not None and (
            owner_identity_type is not None or owner_identity is not None
        ):
            return jsonify({"error": f"owner fields are mutually exclusive in row {index}"}), 400
        if owner_public_id is None:
            if owner_identity_type not in {"local", "campus-uis"}:
                return jsonify({"error": f"invalid owner_identity_type in row {index}"}), 400
            if (
                not isinstance(owner_identity, str) or not owner_identity.strip()
                or len(owner_identity) > 128
            ):
                return jsonify({"error": f"invalid owner_identity in row {index}"}), 400
            owner_identity = owner_identity.strip()
        elif not isinstance(owner_public_id, str) or not owner_public_id:
            return jsonify({"error": f"invalid owner_user_public_id in row {index}"}), 400
        legacy_user_id = row.get("legacy_user_id")
        instance_name = row.get("instance_name")
        if not isinstance(legacy_user_id, str) or not LEGACY_USER_ID_RE.fullmatch(legacy_user_id):
            return jsonify({"error": f"invalid legacy_user_id in row {index}"}), 400
        if not isinstance(instance_name, str) or not instance_name.strip() or len(instance_name) > 128:
            return jsonify({"error": f"invalid instance_name in row {index}"}), 400
        product = row.get("product")
        if product not in {"openclaw", "hermes", "evoscientist"} or not product_supports(product, "create"):
            return jsonify({"error": f"unsupported product in row {index}"}), 400
        if product == "hermes":
            if row.get("basic_auth_password") is not None or row.get("basic_auth_enabled") not in {None, False}:
                return jsonify({"error": f"Hermes does not accept Basic Auth credentials in row {index}"}), 400
            row["basic_auth_enabled"] = False
        elif not isinstance(row.get("basic_auth_enabled"), bool):
            return jsonify({"error": f"invalid basic_auth_enabled in row {index}"}), 400
        if product != "hermes" and (not isinstance(row.get("basic_auth_password"), str) or not row["basic_auth_password"]):
            return jsonify({"error": f"basic_auth_password is required in row {index}"}), 400
        if product == "evoscientist" and not row["basic_auth_enabled"]:
            return jsonify({"error": f"{product} requires Basic Auth in row {index}"}), 400
        requested_version = row.get("version")
        version = requested_version
        if version is not None and (not isinstance(version, str) or not VERSION_RE.fullmatch(version)):
            return jsonify({"error": f"invalid version in row {index}"}), 400
        confirm_latest = row.get("confirm_latest", False)
        if not isinstance(confirm_latest, bool):
            return jsonify({"error": f"invalid confirm_latest in row {index}"}), 400
        if version is None and existing is None:
            with metadata_store.connect(DB_FILE) as conn:
                version = default_version(product, conn=conn)
        if existing is None and (error := product_version_error(product, version, confirm_latest)):
            return jsonify({"error": f"{error} in row {index}"}), 400
        legacy_ids.append(legacy_user_id)
        summaries.append({
            **(
                {"owner_user_public_id": owner_public_id}
                if owner_public_id is not None else {
                    "owner_identity_type": owner_identity_type,
                    "owner_identity": owner_identity,
                }
            ),
            "legacy_user_id": legacy_user_id,
            "instance_name": instance_name.strip(),
            "product": product,
            "basic_auth_enabled": row["basic_auth_enabled"],
            **({"version": requested_version} if requested_version else {}),
        })
        prepared_rows.append({
            **row, "version": version,
            **({"owner_identity": owner_identity} if owner_public_id is None else {}),
        })
    if len(set(legacy_ids)) != len(legacy_ids):
        return jsonify({"error": "legacy_user_id values must be unique"}), 400

    actor = metadata_store.get_user_by_public_id(actor_public_id, db_file=DB_FILE)
    if actor is None or actor["status"] != "active" or actor["role"] != "admin":
        return jsonify({"error": "active admin actor is required"}), 403
    if existing is not None:
        try:
            parent = metadata_store.create_execution_job(
                request_id=request_id, actor_user_id=actor["id"],
                action="batch.create", params={"instances": summaries}, db_file=DB_FILE,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        children = metadata_store.list_execution_jobs(
            parent_request_id=request_id, limit=100, db_file=DB_FILE
        )
        return jsonify({
            "parent": execution_job_payload(parent),
            "children": [create_batch_child_payload(job) for job in children],
        }), 202

    secret_paths = []
    try:
        if any(row["product"] != "hermes" for row in prepared_rows):
            PROVISIONING_SECRET_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            PROVISIONING_SECRET_DIR.chmod(0o700)
        with metadata_store.connect(DB_FILE) as conn:
            metadata_store.begin_write(conn)
            for row in prepared_rows:
                owner_public_id = row.get("owner_user_public_id")
                if owner_public_id is not None:
                    owner = metadata_store.get_user_by_public_id(owner_public_id, conn=conn)
                elif row["owner_identity_type"] == "local":
                    owner = metadata_store.get_user_by_username(row["owner_identity"], conn=conn)
                else:
                    owner = metadata_store.get_user_by_identity(
                        "campus-uis", row["owner_identity"], conn=conn
                    )
                if owner is None or owner["status"] != "active":
                    raise ValueError("active owner user not found")
                row["owner_user_public_id"] = owner["public_id"]
            metadata_store.create_execution_job(
                request_id=request_id, actor_user_id=actor["id"],
                action="batch.create", params={"instances": summaries}, conn=conn,
            )
            metadata_store.update_execution_job(
                request_id, "running", current_step="creating instances", conn=conn
            )
            for index, row in enumerate(prepared_rows, 1):
                params = {"version": row["version"]} if row["version"] else {}
                if row["product"] != "hermes":
                    secret_path = PROVISIONING_SECRET_DIR / secrets.token_urlsafe(32)
                    descriptor = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    secret_paths.append(secret_path)
                    try:
                        secret_file = os.fdopen(descriptor, "w", encoding="utf-8")
                    except Exception:
                        os.close(descriptor)
                        raise
                    with secret_file:
                        secret_file.write(row["basic_auth_password"])
                    params["secret_path"] = str(secret_path)
                instance = metadata_store.create_instance(
                    owner_public_id=row["owner_user_public_id"], product=row["product"],
                    instance_name=row["instance_name"].strip(),
                    legacy_user_id=row["legacy_user_id"],
                    runtime_identifier=f"{row['product']}_{row['legacy_user_id']}",
                    status="provisioning", basic_auth_enabled=row["basic_auth_enabled"],
                    conn=conn,
                )
                metadata_store.create_execution_job(
                    request_id=f"{request_id}:{index}", parent_request_id=request_id,
                    actor_user_id=actor["id"], instance_public_id=instance["public_id"],
                    action="instance.create", params=params,
                    conn=conn,
                )
            parent = metadata_store.update_execution_job(
                request_id, "succeeded", output=f"queued {len(rows)} child jobs", conn=conn
            )
            metadata_store.record_operation(
                request_id=request_id, actor_user_id=actor["id"],
                source_service="manager-control", action="batch.create",
                status="success", message=f"queued {len(rows)} child jobs", conn=conn,
            )
            children = metadata_store.list_execution_jobs(
                parent_request_id=request_id, limit=100, conn=conn
            )
    except (ValueError,) + metadata_store.INTEGRITY_ERROR as exc:
        for secret_path in secret_paths:
            secret_path.unlink(missing_ok=True)
        return jsonify({"error": str(exc)}), 409
    except Exception:
        for secret_path in secret_paths:
            secret_path.unlink(missing_ok=True)
        raise
    return jsonify({
        "parent": execution_job_payload(parent),
        "children": [create_batch_child_payload(job) for job in children],
    }), 202


@app.get("/internal/v1/admin/instance-batches/<request_id>")
@require_services("manager-admin-web")
def get_instance_batch(request_id):
    parent = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if parent is None or parent["action"] != "batch.create":
        return jsonify({"error": "instance batch not found"}), 404
    children = metadata_store.list_execution_jobs(
        parent_request_id=request_id, limit=100, db_file=DB_FILE
    )
    return jsonify({
        "parent": execution_job_payload(parent),
        "children": [create_batch_child_payload(job) for job in children],
    })


@app.get("/internal/v1/admin/metadata")
@require_services("manager-admin-web")
def admin_metadata():
    try:
        instances_page = int(request.args.get("instances_page", "1"))
        operations_page = int(request.args.get("operations_page", "1"))
        per_page = int(request.args.get("per_page", "20"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid pagination"}), 400
    if instances_page < 1 or operations_page < 1 or per_page not in {10, 20, 50, 100}:
        return jsonify({"error": "invalid pagination"}), 400
    with metadata_store.connect(DB_FILE) as conn:
        all_counts = metadata_store.table_counts(conn=conn)
        counts = {
            key: all_counts[key]
            for key in ("instances", "ports", "instance_credentials", "operation_records")
        }
        instance_total = conn.execute("SELECT COUNT(*) FROM instances").fetchone()[0]
        operation_total = conn.execute("SELECT COUNT(*) FROM operation_records").fetchone()[0]
        instance_pages = max(1, (instance_total + per_page - 1) // per_page)
        operation_pages = max(1, (operation_total + per_page - 1) // per_page)
        instances_page = min(instances_page, instance_pages)
        operations_page = min(operations_page, operation_pages)
        all_instances = metadata_store.list_instances(conn=conn)
        active_instances = [
            instance for instance in all_instances if instance["status"] != "deleted"
        ]
        instances = metadata_store.list_instances(conn=conn, limit=per_page, offset=(instances_page - 1) * per_page)
        operations = metadata_store.list_operation_events(per_page, offset=(operations_page - 1) * per_page, conn=conn)
        user_statuses = {
            row["status"]: row["count"]
            for row in conn.execute(
                "SELECT status, COUNT(*) AS count FROM users "
                "WHERE status != 'deleted' GROUP BY status"
            )
        }
        identity_users = {
            row["provider"]: row["count"]
            for row in conn.execute(
                """
                SELECT identity.provider, COUNT(DISTINCT identity.user_id) AS count
                FROM user_identities identity
                JOIN users AS identity_user ON identity_user.id = identity.user_id
                WHERE identity_user.status != 'deleted'
                  AND identity.provider IN ('local', 'campus-uis')
                GROUP BY identity.provider
                """
            )
        }
        product_counts = {product: 0 for product in ("openclaw", "hermes", "evoscientist", "deepseek-harness")}
        for instance in active_instances:
            product_counts[instance["product"]] = product_counts.get(instance["product"], 0) + 1
        activity_counts = {"success": 0, "failed": 0, "uncollected": 0}
        for snapshot in metadata_store.list_latest_activity_snapshots(conn=conn):
            key = snapshot["status"] if snapshot["status"] in {"success", "failed"} else "uncollected"
            activity_counts[key] += 1
    return jsonify(
        {
            "counts": counts,
            "overview": {
                "users": {
                    "total": sum(user_statuses.values()),
                    "active": user_statuses.get("active", 0),
                    "disabled": user_statuses.get("disabled", 0),
                    "locked": user_statuses.get("locked", 0),
                },
                "identities": {
                    "local": identity_users.get("local", 0),
                    "uis": identity_users.get("campus-uis", 0),
                },
                "instances": {
                    "total": len(active_instances),
                    "products": product_counts,
                },
                "activity": activity_counts,
            },
            "instance_public_ids": [instance["public_id"] for instance in active_instances],
            "instances": [admin_metadata_instance(item) for item in instances],
            "operations": operations,
            "instances_pagination": {"page": instances_page, "per_page": per_page, "total": instance_total, "total_pages": instance_pages},
            "operations_pagination": {"page": operations_page, "per_page": per_page, "total": operation_total, "total_pages": operation_pages},
        }
    )


@app.get("/internal/v1/admin/activity-snapshots")
@require_services("manager-admin-web")
def admin_activity_snapshots():
    actor = metadata_store.get_user_by_public_id(actor_public_id(), db_file=DB_FILE)
    if actor is None or actor["status"] != "active" or actor["role"] != "admin":
        return jsonify({"error": "active administrator not found"}), 403
    snapshots = metadata_store.list_latest_activity_snapshots(db_file=DB_FILE)
    return jsonify({"snapshots": [
        {key: value for key, value in snapshot.items() if key not in {
            "id", "instance_id", "source_cursor",
        }}
        for snapshot in snapshots
    ]})


@app.post("/internal/v1/activity-snapshots")
@require_services("manager-executor")
def record_activity_snapshot():
    payload = request.get_json(silent=True) or {}
    allowed = {
        "actor_user_public_id", "instance_public_id", "status", "source_version",
        "source_schema", "source_cursor", "metrics", "error_summary",
    }
    if set(payload) - allowed:
        return jsonify({"error": "unsupported activity snapshot fields"}), 400
    actor = metadata_store.get_user_by_public_id(
        payload.get("actor_user_public_id"), db_file=DB_FILE
    )
    instance = metadata_store.get_instance_by_public_id(
        payload.get("instance_public_id"), db_file=DB_FILE
    )
    status = payload.get("status")
    metrics = payload.get("metrics")
    if actor is None or actor["status"] != "active" or actor["role"] != "admin":
        return jsonify({"error": "active administrator not found"}), 403
    if instance is None or instance["status"] == "deleted":
        return jsonify({"error": "active instance not found"}), 404
    if status not in {"success", "failed"} or not isinstance(metrics, dict):
        return jsonify({"error": "invalid activity snapshot"}), 400
    if set(metrics) - ACTIVITY_METRICS[instance["product"]] or any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0
        for value in metrics.values()
    ):
        return jsonify({"error": "invalid activity metrics"}), 400
    if status == "success" and (
        not metrics
        or not isinstance(payload.get("source_cursor"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", payload["source_cursor"])
        or not isinstance(payload.get("source_schema"), str)
        or len(payload["source_schema"]) > 128
        or not isinstance(payload.get("source_version"), str)
        or not 1 <= len(payload["source_version"]) <= 128
    ):
        return jsonify({"error": "invalid successful activity snapshot"}), 400
    if status == "failed" and (
        metrics
        or payload.get("source_cursor") is not None
        or payload.get("error_summary") not in {
            "activity source not found", "activity source schema mismatch",
            "activity collection failed",
        }
    ):
        return jsonify({"error": "invalid failed activity snapshot"}), 400
    with metadata_store.connect(DB_FILE) as conn:
        snapshot = metadata_store.record_activity_snapshot(
            instance["public_id"],
            status=status,
            source_version=payload.get("source_version"),
            source_schema=payload.get("source_schema"),
            source_cursor=payload.get("source_cursor"),
            metrics=metrics,
            error_summary=payload.get("error_summary"),
            conn=conn,
        )
        metadata_store.record_operation(
            action="activity.collect",
            status=status,
            actor_user_id=actor["id"],
            instance_id=instance["id"],
            source_service=g.source_service,
            message=payload.get("error_summary") or "activity snapshot collected",
            conn=conn,
        )
    return jsonify({"snapshot": snapshot})


@app.get("/internal/v1/admin/egress")
@app.post("/internal/v1/admin/egress")
@require_services("manager-admin-web")
def admin_egress():
    with metadata_store.connect(DB_FILE) as conn:
        actor = metadata_store.get_user_by_public_id(actor_public_id(), conn=conn)
        if not actor or actor["status"] != "active" or actor["role"] != "admin":
            return jsonify({"error": "需要有效管理员身份"}), 403
        if request.method == "POST":
            metadata_store.begin_write(conn)
        raw = metadata_store.get_setting(egress.KEY, conn=conn)
        try:
            data = egress.validate(json.loads(raw if raw is not None else json.dumps(egress.EMPTY)))
        except (ValueError, TypeError, KeyError, AttributeError):
            return jsonify({"error": "已存草稿校验失败，请检查元数据"}), 409
        instances = [dict(row) for row in conn.execute(
            "SELECT public_id, instance_name, product FROM instances "
            "WHERE status IN ('active','stopped') ORDER BY instance_name, public_id"
        ).fetchall()]
        previous = metadata_store.get_setting(egress.PUBLISHED, conn=conn)
        reported = metadata_store.get_setting(egress.REPORT, conn=conn)
        try:
            published = egress.validate_policy(json.loads(previous)) if previous is not None else None
            report = egress.validate_report(json.loads(reported)) if reported is not None else None
        except (ValueError, TypeError, KeyError, AttributeError):
            return jsonify({"error": "发布记录或节点回报无效"}), 409
        result = dict(draft=data, instances=instances, published=published,
                      enforcement=egress.status(published, report))
        try:
            result["candidate"] = egress.snapshot(data)
        except ValueError as exc:
            result["blocked"] = str(exc)
        if request.method == "GET":
            return jsonify(result)
        form = request.get_json(silent=True)
        if not isinstance(form, dict) or not isinstance(form.get("action"), str):
            return jsonify({"error": "草稿请求无效"}), 400
        if form.get("revision") != str(data["revision"]):
            return jsonify({"error": "草稿版本已变更，请刷新后重试"}), 409
        action = form["action"]
        if action in ("preview", "bind") and not any(
            i["public_id"] == form.get("instance") for i in instances
        ):
            return jsonify({"error": "请选择有效实例"}), 400
        try:
            if action == "preview":
                result["decision"] = egress.preview(data, form)
                return jsonify(result)
            if action == "publish":
                if form.get("confirm") != "yes" or "blocked" in result:
                    raise ValueError(result.get("blocked", "请确认发布范围"))
                if published and published["revision"] >= data["revision"]:
                    return jsonify({"error": "该版本已发布，请刷新"}), 409
                if not metadata_store.compare_and_set_setting(
                        egress.PUBLISHED, previous, json.dumps(result["candidate"]), conn=conn):
                    return jsonify({"error": "发布冲突，请刷新"}), 409
                metadata_store.record_operation(
                    action="egress.publish", status="success", actor_user_id=actor["id"],
                    source_service=g.source_service, message=f"revision={data['revision']}", conn=conn)
                return jsonify({"published": result["candidate"]})
            egress.update(data, action, form)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except (TypeError, KeyError, AttributeError):
            return jsonify({"error": "请检查字段和资源选择"}), 400
        if not metadata_store.compare_and_set_setting(egress.KEY, raw, json.dumps(data), conn=conn):
            return jsonify({"error": "草稿版本已变更，请刷新后重试"}), 409
        metadata_store.record_operation(
            action="egress.draft." + action, status="success", actor_user_id=actor["id"],
            source_service=g.source_service, message=f"revision={data['revision']}", conn=conn,
        )
        return jsonify(result)


@app.get("/internal/v1/admin/default-versions")
@require_services("manager-admin-web")
def get_default_versions():
    with metadata_store.connect(DB_FILE) as conn:
        return jsonify({"versions": {product: default_version(product, conn=conn) for product in DEFAULT_VERSION_KEYS}})


@app.put("/internal/v1/admin/default-versions")
@require_services("manager-admin-web")
def update_default_versions():
    payload = request.get_json(silent=True) or {}
    if set(payload) - {*DEFAULT_VERSION_KEYS, "confirm_latest"}:
        return jsonify({"error": "unsupported default version fields"}), 400
    if not isinstance(payload.get("confirm_latest", False), bool):
        return jsonify({"error": "confirm_latest must be a boolean"}), 400
    for product, value in payload.items():
        if product not in DEFAULT_VERSION_KEYS:
            continue
        if not isinstance(value, str) or not VERSION_RE.fullmatch(value.strip()):
            return jsonify({"error": f"invalid {product} default version"}), 400
        if error := product_version_error(
            product, value.strip(), payload.get("confirm_latest", False)
        ):
            return jsonify({"error": error}), 400
    with metadata_store.connect(DB_FILE) as conn:
        for product, value in payload.items():
            if product not in DEFAULT_VERSION_KEYS:
                continue
            metadata_store.set_setting(DEFAULT_VERSION_KEYS[product], value.strip(), conn=conn)
        metadata_store.record_operation(
            action="settings.default_versions.update", status="success",
            source_service="manager-admin-web", message="default agent versions updated", conn=conn,
        )
        versions = {
            product: default_version(product, conn=conn)
            for product in DEFAULT_VERSION_KEYS
        }
    return jsonify({"versions": versions})


@app.post("/internal/v1/admin/device-batches")
@require_services("manager-admin-web")
def create_device_batch():
    payload = request.get_json(silent=True) or {}
    allowed = {"request_id", "actor_user_public_id", "action", "instance_public_ids"}
    if set(payload) - allowed:
        return jsonify({"error": "unsupported batch fields"}), 400
    request_id = payload.get("request_id")
    actor_public_id = payload.get("actor_user_public_id")
    batch_action = payload.get("action")
    instance_public_ids = payload.get("instance_public_ids")
    if (
        not isinstance(request_id, str)
        or not REQUEST_ID_RE.fullmatch(request_id)
        or len(request_id) > 120
    ):
        return jsonify({"error": "invalid request_id"}), 400
    if batch_action not in {"preview", "approve"}:
        return jsonify({"error": "invalid batch action"}), 400
    if (
        not isinstance(instance_public_ids, list)
        or not 1 <= len(instance_public_ids) <= 100
        or any(not isinstance(value, str) or not value for value in instance_public_ids)
        or len(set(instance_public_ids)) != len(instance_public_ids)
    ):
        return jsonify({"error": "instance_public_ids must contain 1-100 unique IDs"}), 400
    actor = metadata_store.get_user_by_public_id(actor_public_id, db_file=DB_FILE)
    if actor is None or actor["status"] != "active" or actor["role"] != "admin":
        return jsonify({"error": "active admin actor is required"}), 403

    child_action = (
        "instance.refresh_devices"
        if batch_action == "preview"
        else "instance.approve_latest_device"
    )
    parent_action = f"batch.device_{batch_action}"
    params = {"instance_public_ids": instance_public_ids}
    try:
        with metadata_store.connect(DB_FILE) as conn:
            metadata_store.begin_write(conn)
            existing = metadata_store.get_execution_job(request_id, conn=conn)
            if existing is not None:
                parent = metadata_store.create_execution_job(
                    request_id=request_id, actor_user_id=actor["id"],
                    action=parent_action, params=params, conn=conn,
                )
                children = metadata_store.list_execution_jobs(
                    parent_request_id=request_id, limit=100, conn=conn
                )
            else:
                instances = []
                for instance_public_id in instance_public_ids:
                    instance = metadata_store.get_instance_by_public_id(
                        instance_public_id, conn=conn
                    )
                    if instance is None:
                        raise ValueError(f"instance not found: {instance_public_id}")
                    if instance["status"] == "deleted" or not product_supports(
                        instance["product"], "device_pairing"
                    ):
                        raise ValueError(
                            f"device pairing is not available: {instance_public_id}"
                        )
                    active_jobs = metadata_store.list_execution_jobs(
                        statuses=("queued", "running"), limit=1,
                        instance_public_id=instance_public_id,
                        action=child_action, conn=conn,
                    )
                    if active_jobs:
                        raise ValueError(
                            f"device task is already active: {instance_public_id}"
                        )
                    for retention_action in ("instance.delete", "instance.restore"):
                        if metadata_store.list_execution_jobs(
                            statuses=("queued", "running"), limit=1,
                            instance_public_id=instance_public_id,
                            action=retention_action, conn=conn,
                        ):
                            raise ValueError(
                                f"retention task is already active: {instance_public_id}"
                            )
                    instances.append(instance)
                parent = metadata_store.create_execution_job(
                    request_id=request_id, actor_user_id=actor["id"],
                    action=parent_action, params=params, conn=conn,
                )
                metadata_store.update_execution_job(
                    request_id, "running", current_step="creating child jobs", conn=conn
                )
                children = []
                for index, instance in enumerate(instances, 1):
                    children.append(
                        metadata_store.create_execution_job(
                            request_id=f"{request_id}:{index}",
                            parent_request_id=request_id,
                            actor_user_id=actor["id"],
                            instance_public_id=instance["public_id"],
                            action=child_action, params={}, conn=conn,
                        )
                    )
                parent = metadata_store.update_execution_job(
                    request_id, "succeeded", output=f"queued {len(children)} child jobs",
                    conn=conn,
                )
                metadata_store.record_operation(
                    request_id=request_id, actor_user_id=actor["id"],
                    source_service="manager-control", action=parent_action,
                    status="success", message=f"queued {len(children)} child jobs",
                    conn=conn,
                )
                children = metadata_store.list_execution_jobs(
                    parent_request_id=request_id, limit=100, conn=conn
                )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    except metadata_store.INTEGRITY_ERROR:
        return jsonify({"error": "could not create device batch"}), 409
    return jsonify(
        {
            "parent": execution_job_payload(parent, actor_public_id),
            "children": [device_batch_child_payload(job) for job in children],
        }
    )


@app.get("/internal/v1/admin/device-batches/<request_id>")
@require_services("manager-admin-web")
def get_device_batch(request_id):
    parent = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if parent is None or not parent["action"].startswith("batch.device_"):
        return jsonify({"error": "device batch not found"}), 404
    children = metadata_store.list_execution_jobs(
        parent_request_id=request_id, limit=100, db_file=DB_FILE
    )
    return jsonify(
        {
            "parent": execution_job_payload(parent),
            "children": [device_batch_child_payload(job) for job in children],
        }
    )


@app.post("/internal/v1/admin/action-batches")
@require_services("manager-admin-web")
def create_action_batch():
    payload = request.get_json(silent=True) or {}
    allowed = {
        "request_id", "actor_user_public_id", "action",
        "instance_public_ids", "skill_id",
    }
    if set(payload) - allowed:
        return jsonify({"error": "unsupported batch fields"}), 400
    request_id = payload.get("request_id")
    actor_public_id = payload.get("actor_user_public_id")
    batch_action = payload.get("action")
    instance_public_ids = payload.get("instance_public_ids")
    actions = {
        "start": ("instance.start", {}),
        "stop": ("instance.stop", {}),
        "restart": ("instance.restart", {}),
        "install_skill": (
            "instance.install_skill", {"skill_id": payload.get("skill_id")}
        ),
    }
    if (
        not isinstance(request_id, str)
        or not REQUEST_ID_RE.fullmatch(request_id)
        or len(request_id) > 120
    ):
        return jsonify({"error": "invalid request_id"}), 400
    if batch_action not in actions:
        return jsonify({"error": "invalid batch action"}), 400
    if (
        not isinstance(instance_public_ids, list)
        or not 1 <= len(instance_public_ids) <= 100
        or any(not isinstance(value, str) or not value for value in instance_public_ids)
        or len(set(instance_public_ids)) != len(instance_public_ids)
    ):
        return jsonify({"error": "instance_public_ids must contain 1-100 unique IDs"}), 400
    child_action, child_params = actions[batch_action]
    if batch_action == "install_skill":
        presets = {
            value.strip()
            for value in re.split(r"[,\n]", os.environ.get("MANAGER_SKILL_PRESETS", ""))
            if value.strip() and SKILL_ID_RE.fullmatch(value.strip())
        }
        if child_params["skill_id"] not in presets:
            return jsonify({"error": "invalid or unconfigured skill preset"}), 400
    elif "skill_id" in payload:
        return jsonify({"error": "skill_id is only valid for install_skill"}), 400
    actor = metadata_store.get_user_by_public_id(actor_public_id, db_file=DB_FILE)
    if actor is None or actor["status"] != "active" or actor["role"] != "admin":
        return jsonify({"error": "active admin actor is required"}), 403

    parent_action = f"batch.{batch_action}"
    params = {"instance_public_ids": instance_public_ids, **child_params}
    try:
        with metadata_store.connect(DB_FILE) as conn:
            metadata_store.begin_write(conn)
            existing = metadata_store.get_execution_job(request_id, conn=conn)
            if existing is None:
                instances = []
                capability = execution_action_capability(child_action)
                for instance_public_id in instance_public_ids:
                    instance = metadata_store.get_instance_by_public_id(
                        instance_public_id, conn=conn
                    )
                    if instance is None:
                        raise ValueError(f"instance not found: {instance_public_id}")
                    if instance["status"] == "deleted" or not product_supports(
                        instance["product"], capability
                    ):
                        raise ValueError(
                            f"action is not available: {instance_public_id}"
                        )
                    active_jobs = metadata_store.list_execution_jobs(
                        statuses=("queued", "running"), limit=1,
                        instance_public_id=instance_public_id,
                        action=child_action, conn=conn,
                    )
                    retention_jobs = any(
                        metadata_store.list_execution_jobs(
                            statuses=("queued", "running"), limit=1,
                            instance_public_id=instance_public_id,
                            action=action, conn=conn,
                        )
                        for action in ("instance.delete", "instance.restore")
                    )
                    if active_jobs or retention_jobs:
                        raise ValueError(f"instance task is already active: {instance_public_id}")
                    instances.append(instance)
                metadata_store.create_execution_job(
                    request_id=request_id, actor_user_id=actor["id"],
                    action=parent_action, params=params, conn=conn,
                )
                metadata_store.update_execution_job(
                    request_id, "running", current_step="creating child jobs", conn=conn
                )
                for index, instance in enumerate(instances, 1):
                    metadata_store.create_execution_job(
                        request_id=f"{request_id}:{index}", parent_request_id=request_id,
                        actor_user_id=actor["id"], instance_public_id=instance["public_id"],
                        action=child_action, params=child_params, conn=conn,
                    )
                metadata_store.update_execution_job(
                    request_id, "succeeded", output=f"queued {len(instances)} child jobs",
                    conn=conn,
                )
                metadata_store.record_operation(
                    request_id=request_id, actor_user_id=actor["id"],
                    source_service="manager-control", action=parent_action,
                    status="success", message=f"queued {len(instances)} child jobs",
                    conn=conn,
                )
            parent = metadata_store.create_execution_job(
                request_id=request_id, actor_user_id=actor["id"],
                action=parent_action, params=params, conn=conn,
            )
            parent = metadata_store.get_execution_job(request_id, conn=conn)
            children = metadata_store.list_execution_jobs(
                parent_request_id=request_id, limit=100, conn=conn
            )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    except metadata_store.INTEGRITY_ERROR:
        return jsonify({"error": "could not create action batch"}), 409
    return jsonify({
        "parent": execution_job_payload(parent),
        "children": [action_batch_child_payload(job) for job in children],
    })


@app.get("/internal/v1/admin/action-batches/<request_id>")
@require_services("manager-admin-web")
def get_action_batch(request_id):
    parent = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if parent is None or parent["action"] not in {
        "batch.start", "batch.stop", "batch.restart", "batch.install_skill",
    }:
        return jsonify({"error": "action batch not found"}), 404
    children = metadata_store.list_execution_jobs(
        parent_request_id=request_id, limit=100, db_file=DB_FILE
    )
    return jsonify({
        "parent": execution_job_payload(parent),
        "children": [action_batch_child_payload(job) for job in children],
    })


@app.post("/internal/v1/admin/model-provider-batches")
@require_services("manager-admin-web")
def create_model_provider_batch():
    payload = request.get_json(silent=True) or {}
    if set(payload) - {"request_id", "actor_user_public_id", "instances"}:
        return jsonify({"error": "unsupported batch fields"}), 400
    request_id = payload.get("request_id")
    actor_public_id = payload.get("actor_user_public_id")
    rows = payload.get("instances")
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        return jsonify({"error": "invalid request_id"}), 400
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        return jsonify({"error": "instances must contain 1-100 rows"}), 400
    instance_ids = []
    normalized_rows = []
    required = {
        "instance_public_id", "model_provider_id", "model_id",
        "model_base_url", "model_alias",
    }
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) != required:
            return jsonify({"error": f"invalid fields in row {index}"}), 400
        instance_public_id = row.get("instance_public_id")
        if not isinstance(instance_public_id, str) or not instance_public_id:
            return jsonify({"error": f"invalid instance_public_id in row {index}"}), 400
        params = {key: row[key] for key in required - {"instance_public_id"}}
        error = validate_model_provider_params(params)
        if error:
            return jsonify({"error": f"{error} in row {index}"}), 400
        instance_ids.append(instance_public_id)
        normalized_rows.append({"instance_public_id": instance_public_id, **params})
    if len(set(instance_ids)) != len(instance_ids):
        return jsonify({"error": "instance_public_id values must be unique"}), 400
    actor = metadata_store.get_user_by_public_id(actor_public_id, db_file=DB_FILE)
    if actor is None or actor["status"] != "active" or actor["role"] != "admin":
        return jsonify({"error": "active admin actor is required"}), 403

    parent_action = "batch.set_model_provider"
    parent_params = {"instances": normalized_rows}
    try:
        with metadata_store.connect(DB_FILE) as conn:
            metadata_store.begin_write(conn)
            existing = metadata_store.get_execution_job(request_id, conn=conn)
            if existing is None:
                instances = []
                for row in normalized_rows:
                    instance = metadata_store.get_instance_by_public_id(
                        row["instance_public_id"], conn=conn
                    )
                    if instance is None:
                        raise ValueError(
                            f"instance not found: {row['instance_public_id']}"
                        )
                    if instance["status"] != "active" or not product_supports(
                        instance["product"], "batch_set_model_provider"
                    ):
                        raise ValueError(
                            f"model provider update is not available: {row['instance_public_id']}"
                        )
                    if metadata_store.list_execution_jobs(
                        statuses=("queued", "running"), limit=1,
                        instance_public_id=row["instance_public_id"], conn=conn,
                    ):
                        raise ValueError(
                            f"instance task is already active: {row['instance_public_id']}"
                        )
                    instances.append(instance)
                metadata_store.create_execution_job(
                    request_id=request_id, actor_user_id=actor["id"],
                    action=parent_action, params=parent_params, conn=conn,
                )
                metadata_store.update_execution_job(
                    request_id, "running", current_step="creating child jobs", conn=conn
                )
                for index, (instance, row) in enumerate(zip(instances, normalized_rows), 1):
                    metadata_store.create_execution_job(
                        request_id=f"{request_id}:{index}", parent_request_id=request_id,
                        actor_user_id=actor["id"], instance_public_id=instance["public_id"],
                        action="instance.set_model_provider",
                        params={key: row[key] for key in required - {"instance_public_id"}},
                        conn=conn,
                    )
                metadata_store.update_execution_job(
                    request_id, "succeeded", output=f"queued {len(instances)} child jobs",
                    conn=conn,
                )
                metadata_store.record_operation(
                    request_id=request_id, actor_user_id=actor["id"],
                    source_service="manager-control", action=parent_action,
                    status="success", message=f"queued {len(instances)} child jobs",
                    conn=conn,
                )
            parent = metadata_store.create_execution_job(
                request_id=request_id, actor_user_id=actor["id"],
                action=parent_action, params=parent_params, conn=conn,
            )
            children = metadata_store.list_execution_jobs(
                parent_request_id=request_id, limit=100, conn=conn
            )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    except metadata_store.INTEGRITY_ERROR:
        return jsonify({"error": "could not create model provider batch"}), 409
    return jsonify({
        "parent": execution_job_payload(parent, actor_public_id),
        "children": [action_batch_child_payload(job) for job in children],
    })


@app.get("/internal/v1/admin/model-provider-batches/<request_id>")
@require_services("manager-admin-web")
def get_model_provider_batch(request_id):
    parent = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if parent is None or parent["action"] != "batch.set_model_provider":
        return jsonify({"error": "model provider batch not found"}), 404
    children = metadata_store.list_execution_jobs(
        parent_request_id=request_id, limit=100, db_file=DB_FILE
    )
    return jsonify({
        "parent": execution_job_payload(parent),
        "children": [action_batch_child_payload(job) for job in children],
    })


@app.get("/internal/v1/instances/<instance_public_id>")
@require_services("manager-user-web")
def get_instance(instance_public_id):
    actor_id = actor_public_id()
    if not actor_id:
        return jsonify({"error": "actor user public ID is required"}), 400
    instance = metadata_store.get_instance_for_user(
        instance_public_id,
        actor_id,
        db_file=DB_FILE,
    )
    if instance is None:
        return jsonify({"error": "instance not found"}), 404
    return jsonify({"instance": portal_instance(instance)})


@app.get("/internal/v1/executor/instances/<instance_public_id>")
@require_services("manager-executor")
def executor_instance(instance_public_id):
    actor_user_public_id = request.args.get("actor_user_public_id", "")
    if not actor_user_public_id:
        return jsonify({"error": "actor_user_public_id is required"}), 400
    admin = request.args.get("admin") == "true"
    actor = metadata_store.get_user_by_public_id(actor_user_public_id, db_file=DB_FILE)
    if admin:
        instance = (
            metadata_store.get_instance_by_public_id(instance_public_id, db_file=DB_FILE)
            if actor and actor["status"] == "active" and actor["role"] == "admin"
            else None
        )
        if instance is not None:
            instance["access_role"] = "admin"
    else:
        instance = metadata_store.get_instance_for_user(
            instance_public_id, actor_user_public_id, db_file=DB_FILE
        )
    if instance is None:
        return jsonify({"error": "instance not found"}), 404
    return jsonify({"instance": executor_instance_payload(instance)})


def manageable_instance(instance_public_id, conn):
    actor_id = actor_public_id()
    if not actor_id:
        return None, (jsonify({"error": "actor user public ID is required"}), 400)
    instance = metadata_store.get_instance_for_user(
        instance_public_id,
        actor_id,
        conn=conn,
    )
    if instance is None:
        return None, (jsonify({"error": "instance not found"}), 404)
    if instance["access_role"] not in {"owner", "manager"}:
        return None, (jsonify({"error": "member management is not allowed"}), 403)
    return instance, None


@app.get("/internal/v1/instances/<instance_public_id>/members")
@require_services("manager-user-web")
def instance_members(instance_public_id):
    with metadata_store.connect(DB_FILE) as conn:
        _, error = manageable_instance(instance_public_id, conn)
        if error:
            return error
        members = metadata_store.list_instance_members(
            instance_public_id,
            conn=conn,
        )
    return jsonify({"members": [member_payload(member) for member in members]})


@app.put(
    "/internal/v1/instances/<instance_public_id>/members/<member_public_id>"
)
@require_services("manager-user-web")
def set_instance_member(instance_public_id, member_public_id):
    payload = request.get_json(silent=True) or {}
    return set_member(instance_public_id, member_public_id, payload.get("role"))


@app.post("/internal/v1/instances/<instance_public_id>/members")
@require_services("manager-user-web")
def add_instance_member_by_username(instance_public_id):
    payload = request.get_json(silent=True) or {}
    username = payload.get("username")
    if not isinstance(username, str) or not username.strip() or len(username) > 128:
        return jsonify({"error": "valid username is required"}), 400
    user = metadata_store.get_user_by_username(
        username,
        db_file=DB_FILE,
    )
    if user is None or user["status"] != "active":
        return jsonify({"error": "active platform user not found"}), 404
    return set_member(instance_public_id, user["public_id"], payload.get("role"))


def set_member(instance_public_id, member_public_id, role):
    with metadata_store.connect(DB_FILE) as conn:
        instance, error = manageable_instance(instance_public_id, conn)
        if error:
            return error
        existing = next(
            (
                member
                for member in metadata_store.list_instance_members(
                    instance_public_id,
                    conn=conn,
                )
                if member["user_public_id"] == member_public_id
            ),
            None,
        )
        if instance["access_role"] == "manager" and (
            role == "manager" or (existing and existing["role"] == "manager")
        ):
            return jsonify({"error": "manager cannot manage manager members"}), 403
        try:
            metadata_store.add_instance_member(
                instance_public_id,
                member_public_id,
                role,
                created_by_user_id=instance["current_user_id"],
                conn=conn,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        metadata_store.record_operation(
            action="instance_member.set",
            status="success",
            actor_user_id=instance["current_user_id"],
            instance_id=instance["id"],
            source_service=g.source_service,
            message=f"member={member_public_id} role={role}",
            conn=conn,
        )
        member = next(
            item
            for item in metadata_store.list_instance_members(
                instance_public_id,
                conn=conn,
            )
            if item["user_public_id"] == member_public_id
        )
    return jsonify({"member": member_payload(member)})


@app.delete(
    "/internal/v1/instances/<instance_public_id>/members/<member_public_id>"
)
@require_services("manager-user-web")
def remove_instance_member(instance_public_id, member_public_id):
    with metadata_store.connect(DB_FILE) as conn:
        instance, error = manageable_instance(instance_public_id, conn)
        if error:
            return error
        member = next(
            (
                item
                for item in metadata_store.list_instance_members(
                    instance_public_id,
                    conn=conn,
                )
                if item["user_public_id"] == member_public_id
            ),
            None,
        )
        if member is None:
            return jsonify({"error": "instance member not found"}), 404
        if instance["access_role"] == "manager" and member["role"] == "manager":
            return jsonify({"error": "manager cannot manage manager members"}), 403
        metadata_store.remove_instance_member(
            instance_public_id,
            member_public_id,
            conn=conn,
        )
        metadata_store.record_operation(
            action="instance_member.remove",
            status="success",
            actor_user_id=instance["current_user_id"],
            instance_id=instance["id"],
            source_service=g.source_service,
            message=f"member={member_public_id} role={member['role']}",
            conn=conn,
        )
    return "", 204


@app.get("/internal/v1/operations")
@require_services("manager-admin-web")
def operation_events():
    try:
        limit = min(max(int(request.args.get("limit", "100")), 1), 1000)
    except (TypeError, ValueError):
        return jsonify({"error": "limit must be an integer"}), 400
    return jsonify(
        {
            "operations": metadata_store.list_operation_events(
                limit,
                db_file=DB_FILE,
            )
        }
    )


@app.post("/internal/v1/execution-jobs")
@require_services("manager-admin-web", "manager-user-web")
def create_execution_job():
    payload = request.get_json(silent=True) or {}
    request_id = payload.get("request_id")
    parent_request_id = payload.get("parent_request_id")
    action = payload.get("action")
    actor_user_public_id = payload.get("actor_user_public_id")
    instance_public_id = payload.get("instance_public_id")
    params = payload.get("params", {})
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        return jsonify({"error": "invalid request_id"}), 400
    if parent_request_id is not None and (
        not isinstance(parent_request_id, str)
        or not REQUEST_ID_RE.fullmatch(parent_request_id)
    ):
        return jsonify({"error": "invalid parent_request_id"}), 400
    if not isinstance(action, str) or not ACTION_RE.fullmatch(action):
        return jsonify({"error": "invalid action"}), 400
    if not isinstance(params, dict):
        return jsonify({"error": "params must be an object"}), 400
    allowed_params = JOB_ACTION_PARAMS.get(action)
    if allowed_params is None:
        return jsonify({"error": "unsupported execution action"}), 400
    if set(params) - allowed_params:
        return jsonify({"error": f"unsupported params for {action}"}), 400
    if action == "instance.refresh_ingress" and "hermes_upload_max_body_size" in params and (
        not isinstance(params["hermes_upload_max_body_size"], str)
        or not re.fullmatch(r"[1-9][0-9]*(?:[kKmMgG])?", params["hermes_upload_max_body_size"])
    ):
        return jsonify({"error": "invalid Hermes upload size"}), 400
    if "reason" in params and (
        not isinstance(params["reason"], str) or len(params["reason"]) > 500
    ):
        return jsonify({"error": "reason must be a string of at most 500 characters"}), 400
    if action == "instance.set_basic_auth" and not isinstance(
        params.get("enabled"), bool
    ):
        return jsonify({"error": "enabled must be a boolean"}), 400
    if action == "instance.update_version" and (
        not isinstance(params.get("version"), str)
        or not VERSION_RE.fullmatch(params["version"])
    ):
        return jsonify({"error": "invalid version"}), 400
    if action == "instance.update_version" and not isinstance(
        params.get("restore_model_provider"), bool
    ):
        return jsonify({"error": "restore_model_provider must be a boolean"}), 400
    if action == "instance.install_skill":
        skill_id = params.get("skill_id")
        presets = {
            value.strip()
            for value in re.split(r"[,\n]", os.environ.get("MANAGER_SKILL_PRESETS", ""))
            if value.strip() and SKILL_ID_RE.fullmatch(value.strip())
        }
        if not isinstance(skill_id, str) or skill_id not in presets:
            return jsonify({"error": "invalid or unconfigured skill preset"}), 400
    if action == "instance.set_model_provider":
        error = validate_model_provider_params(params)
        if error:
            return jsonify({"error": error}), 400
    if not isinstance(instance_public_id, str) or not instance_public_id:
        return jsonify({"error": "instance_public_id is required"}), 400
    actor = metadata_store.get_user_by_public_id(
        actor_user_public_id,
        db_file=DB_FILE,
    )
    if actor is None or actor["status"] != "active":
        return jsonify({"error": "active actor is required"}), 403
    if (
        g.source_service == "manager-user-web"
        and actor_public_id() != actor_user_public_id
    ):
        return jsonify({"error": "user service cannot impersonate another user"}), 403
    if g.source_service == "manager-user-web" and action != "instance.wechat_bind":
        return jsonify({"error": "user web action is not allowed"}), 403
    if g.source_service == "manager-admin-web" and actor["role"] != "admin":
        return jsonify({"error": "active admin actor is required"}), 403
    if action == "instance.wechat_bind":
        if g.source_service != "manager-user-web":
            return jsonify({"error": "wechat bind is only available to user web"}), 403
        instance = metadata_store.get_instance_for_user(
            instance_public_id, actor_user_public_id, db_file=DB_FILE
        )
        if instance is None or instance.get("access_role") not in {"owner", "manager"}:
            return jsonify({"error": "device pairing is not allowed"}), 403
    else:
        instance = metadata_store.get_instance_by_public_id(
            instance_public_id,
            db_file=DB_FILE,
        )
        if instance is None:
            return jsonify({"error": "instance not found"}), 404
    capability = execution_action_capability(action)
    if capability is None or not product_supports(instance.get("product"), capability):
        return jsonify(
            {"error": f"instance product does not support {capability or action}"}
        ), 400
    existing_job = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if existing_job is not None:
        try:
            job = metadata_store.create_execution_job(
                request_id=request_id,
                parent_request_id=parent_request_id,
                actor_user_id=actor["id"],
                instance_public_id=instance_public_id,
                action=action,
                params=params,
                db_file=DB_FILE,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify(
            {"job": execution_job_payload(job, actor_user_public_id, instance_public_id)}
        )
    if action == "instance.refresh_ingress" and instance.get("product") not in {"hermes", "deepseek-harness"}:
        return jsonify({"error": "instance product does not support ingress refresh"}), 400
    if action == "instance.delete" and instance["status"] == "deleted":
        return jsonify({"error": "instance is already deleted"}), 409
    if action == "instance.cleanup_failed" and (
        instance["status"] != "failed" or not product_supports(instance.get("product"), "cleanup_failed")
    ):
        return jsonify({"error": "only failed instances supporting cleanup can be cleaned up"}), 409
    if action == "instance.purge_deleted" and (
        instance["status"] != "deleted" or instance.get("restore_state") != "restorable"
    ):
        return jsonify({"error": "only restorable deleted instances can be permanently deleted"}), 409
    if instance["status"] == "deleted" and action not in {"instance.restore", "instance.purge_deleted"}:
        return jsonify({"error": "deleted instance only supports restore or permanent deletion"}), 409
    if action == "instance.restore" and (
        instance["status"] != "deleted"
        or instance.get("restore_state") != "restorable"
    ):
        return jsonify({"error": "instance is not restorable"}), 409
    try:
        with metadata_store.connect(DB_FILE) as conn:
            metadata_store.begin_write(conn)
            exclusive_actions = {"instance.delete", "instance.restore", "instance.purge_deleted", "instance.cleanup_failed"}
            active_jobs = metadata_store.list_execution_jobs(
                limit=1,
                statuses=("queued", "running"),
                instance_public_id=instance_public_id,
                action=None if action in exclusive_actions else action,
                conn=conn,
            )
            active_retention_jobs = []
            if action not in exclusive_actions:
                for retention_action in exclusive_actions:
                    active_retention_jobs.extend(
                        metadata_store.list_execution_jobs(
                            limit=1,
                            statuses=("queued", "running"),
                            instance_public_id=instance_public_id,
                            action=retention_action,
                            conn=conn,
                        )
                    )
            if active_retention_jobs or (
                active_jobs
                and action in {
                    "instance.wechat_bind",
                    "instance.approve_latest_device",
                    *exclusive_actions,
                }
            ):
                message = (
                    "wechat bind is already running"
                    if action == "instance.wechat_bind" and not active_retention_jobs
                    else (
                        "approve_latest_device is already running"
                        if action == "instance.approve_latest_device" and not active_retention_jobs
                        else f"{action.removeprefix('instance.')} cannot run while another instance task is active"
                    )
                )
                return jsonify({"error": message}), 409
            job = metadata_store.create_execution_job(
                request_id=request_id,
                parent_request_id=parent_request_id,
                actor_user_id=actor["id"],
                instance_public_id=instance_public_id,
                action=action,
                params=params,
                conn=conn,
            )
    except ValueError as exc:
        status = 409 if "request_id already used" in str(exc) else 400
        return jsonify({"error": str(exc)}), status
    except metadata_store.INTEGRITY_ERROR:
        return jsonify({"error": "parent execution job not found"}), 400
    return jsonify(
        {
            "job": execution_job_payload(
                job,
                actor_user_public_id,
                instance_public_id,
            )
        }
    )


@app.get("/internal/v1/execution-jobs")
@require_services("manager-admin-web", "manager-executor")
def list_execution_jobs():
    status = request.args.get("status")
    if status is not None and status not in JOB_STATUSES:
        return jsonify({"error": "invalid execution job status"}), 400
    if g.source_service == "manager-executor":
        if status not in {None, "queued"}:
            return jsonify({"error": "executor may list only queued jobs"}), 403
        status = "queued"
    try:
        limit = min(max(int(request.args.get("limit", "100")), 1), 1000)
    except (TypeError, ValueError):
        return jsonify({"error": "limit must be an integer"}), 400
    jobs = metadata_store.list_execution_jobs(
        status=status,
        limit=limit,
        db_file=DB_FILE,
    )
    return jsonify({"jobs": [execution_job_payload(job) for job in jobs]})


@app.post("/internal/v1/execution-jobs/claim")
@require_services("manager-executor")
def claim_execution_job():
    job, instance = metadata_store.claim_next_execution_job(
        stale_seconds=EXECUTOR_STALE_SECONDS,
        db_file=DB_FILE,
    )
    if job is None:
        return "", 204
    return jsonify(
        {
            "job": execution_job_payload(job),
            "instance": executor_instance_payload(instance),
        }
    )


@app.get("/internal/v1/execution-jobs/<request_id>")
@require_services("manager-admin-web", "manager-user-web", "manager-executor")
def get_execution_job(request_id):
    job = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if job is None:
        return jsonify({"error": "execution job not found"}), 404
    if g.source_service == "manager-user-web" and (
        job.get("actor_user_public_id") != actor_public_id()
        or job.get("action") != "instance.wechat_bind"
    ):
        return jsonify({"error": "execution job is not available"}), 403
    return jsonify({"job": execution_job_payload(job)})


@app.get("/internal/v1/instances/<instance_public_id>/wechat-bind-job")
@require_services("manager-user-web")
def current_wechat_bind_job(instance_public_id):
    actor_id = actor_public_id()
    if not actor_id:
        return jsonify({"error": "actor user public ID is required"}), 400
    jobs = metadata_store.list_execution_jobs(
        limit=1,
        actor_user_public_id=actor_id,
        instance_public_id=instance_public_id,
        action="instance.wechat_bind",
        newest_first=True,
        db_file=DB_FILE,
    )
    return jsonify({"job": execution_job_payload(jobs[0]) if jobs else None})


@app.post("/internal/v1/execution-jobs/<request_id>/cancel")
@require_services("manager-user-web")
def cancel_execution_job(request_id):
    job = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if job is None:
        return jsonify({"error": "execution job not found"}), 404
    if (
        job.get("actor_user_public_id") != actor_public_id()
        or job.get("action") != "instance.wechat_bind"
    ):
        return jsonify({"error": "execution job is not available"}), 403
    try:
        job = metadata_store.update_execution_job(
            request_id, "cancelled", db_file=DB_FILE
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"job": execution_job_payload(job)})


@app.patch("/internal/v1/execution-jobs/<request_id>")
@require_services("manager-executor")
def update_execution_job(request_id):
    payload = request.get_json(silent=True) or {}
    allowed = {"status", "current_step", "error_summary", "output", "result"}
    if set(payload) - allowed:
        return jsonify({"error": "unsupported execution job fields"}), 400
    status = payload.get("status")
    if not isinstance(status, str):
        return jsonify({"error": "status is required"}), 400
    for field in ("current_step", "error_summary", "output"):
        value = payload.get(field)
        if value is not None and not isinstance(value, str):
            return jsonify({"error": f"{field} must be a string"}), 400
    result = payload.get("result")
    if result is not None and not isinstance(result, dict):
        return jsonify({"error": "result must be an object"}), 400
    job = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    if job is None:
        return jsonify({"error": "execution job not found"}), 404
    if job["action"] == "instance.create" and status == "succeeded":
        created_instance = metadata_store.get_instance_by_public_id(
            job["instance_public_id"], db_file=DB_FILE
        )
        product = created_instance["product"]
        required = {
            "port", "version", "access_url", "admin_url",
            "basic_auth_password_ref", "openclaw_token", "auth_mode",
        }
        if not isinstance(result, dict) or set(result) != required:
            return jsonify({"error": "invalid instance creation result"}), 400
        if product == "deepseek-harness":
            expected = dict.fromkeys(required)
            expected.update(version=HARNESS_VERSION, openclaw_token="", auth_mode="session",
                            access_url=harness_access_path(created_instance["legacy_user_id"]),
                            admin_url=harness_access_path(created_instance["legacy_user_id"]))
            if result["port"] is not None:
                port = result["port"]
                host = os.environ.get("PUBLIC_HOST", "").strip()
                if type(port) is not int or not 1 <= port <= 65535 or port == 30015 or not host:
                    return jsonify({"error": "invalid Harness HTTPS endpoint"}), 400
                url = f"https://{host}:{port}/"
                expected.update(port=port, access_url=url, admin_url=url)
            if result != expected:
                return jsonify({"error": "invalid private Harness creation result"}), 400
        elif (
            not isinstance(result["port"], int)
            or not 1 <= result["port"] <= 65535
            or any(
                not isinstance(result[field], str)
                or (field != "openclaw_token" and not result[field])
                or (
                    field == "openclaw_token" and product == "openclaw"
                    and result.get("auth_mode") == "token" and not result[field]
                )
                for field in required - {"port", "openclaw_token", "basic_auth_password_ref"}
            )
            or (
                product == "hermes" and result["basic_auth_password_ref"] is not None
            )
            or (
                product != "hermes" and (
                    not isinstance(result["basic_auth_password_ref"], str)
                    or not result["basic_auth_password_ref"]
                )
            )
            or not isinstance(result["openclaw_token"], str)
            or result["auth_mode"] not in {
                "openclaw": {"token", "trusted-proxy"},
                "hermes": {"session"},
                "evoscientist": {"none"},
            }[product]
        ):
            return jsonify({"error": "invalid instance creation result"}), 400
    try:
        with metadata_store.connect(DB_FILE) as conn:
            job = metadata_store.get_execution_job(request_id, conn=conn)
            metadata_store.update_execution_job(
                request_id,
                status,
                current_step=payload.get("current_step"),
                error_summary=payload.get("error_summary"),
                output=payload.get("output"),
                conn=conn,
            )
            if job["action"] == "instance.create" and status in {"succeeded", "failed"}:
                if status == "succeeded":
                    metadata_store.finish_instance_provisioning(
                        job["instance_public_id"], "active",
                        port=result["port"], openclaw_version=result["version"],
                        access_url=result["access_url"], admin_url=result["admin_url"],
                        basic_auth_password_ref=result["basic_auth_password_ref"],
                        openclaw_token=result["openclaw_token"], conn=conn,
                    )
                else:
                    metadata_store.finish_instance_provisioning(
                        job["instance_public_id"], "failed", conn=conn
                    )
                metadata_store.record_operation(
                    request_id=request_id, actor_user_id=job["actor_user_id"],
                    instance_id=job["instance_id"], source_service="manager-executor",
                    action="instance.create",
                    status="success" if status == "succeeded" else "failed",
                    message="instance created" if status == "succeeded" else "instance creation failed",
                    conn=conn,
                )
            if status == "succeeded" and job["action"] in {
                "instance.refresh_ingress", "instance.start", "instance.restart",
            }:
                refreshed = metadata_store.get_instance_by_public_id(job["instance_public_id"], conn=conn)
                if refreshed["product"] == "deepseek-harness" and refreshed["port"] is None:
                    path = harness_access_path(refreshed["legacy_user_id"])
                    conn.execute("UPDATE instances SET access_url = ?, admin_url = ? WHERE public_id = ?",
                                 (path, path, refreshed["public_id"]))
            if status == "succeeded" and job["action"] == "instance.set_basic_auth":
                enabled = json.loads(job["params_json"])["enabled"]
                metadata_store.set_instance_basic_auth(
                    job["instance_public_id"],
                    enabled,
                    conn=conn,
                )
            if status == "succeeded" and job["action"] == "instance.update_version":
                metadata_store.set_instance_version(
                    job["instance_public_id"],
                    json.loads(job["params_json"])["version"],
                    conn=conn,
                )
            if status == "succeeded" and job["action"] in {
                "instance.start", "instance.restart", "instance.stop",
            }:
                metadata_store.set_instance_runtime_status(
                    job["instance_public_id"],
                    "stopped" if job["action"] == "instance.stop" else "active",
                    conn=conn,
                )
            if status == "succeeded" and job["action"] in {
                "instance.delete", "instance.restore",
            }:
                metadata_store.set_instance_retention_state(
                    job["instance_public_id"],
                    job["action"].removeprefix("instance."),
                    conn=conn,
                )
            if status == "succeeded" and job["action"] == "instance.cleanup_failed":
                metadata_store.purge_failed_instance(job["instance_public_id"], conn=conn)
            if status == "succeeded" and job["action"] == "instance.purge_deleted":
                metadata_store.purge_deleted_instance(job["instance_public_id"], conn=conn)
            if (
                status in {"succeeded", "failed"}
                and job["action"]
                in {
                    "instance.set_basic_auth",
                    "instance.update_version",
                    "instance.install_skill",
                    "instance.set_model_provider",
                    "instance.refresh_devices",
                    "instance.approve_latest_device",
                    "instance.delete",
                    "instance.restore",
                    "instance.cleanup_failed",
                    "instance.purge_deleted",
                }
            ):
                params = json.loads(job["params_json"])
                if job["action"] == "instance.set_basic_auth":
                    message = f"Basic Auth {'enabled' if params['enabled'] else 'disabled'}"
                elif job["action"] == "instance.update_version":
                    message = f"version={params['version']}"
                elif job["action"] == "instance.install_skill":
                    message = f"skill={params['skill_id']}"
                elif job["action"] == "instance.set_model_provider":
                    message = (
                        f"provider={params['model_provider_id']} "
                        f"model={params['model_id']}"
                    )
                elif job["action"] in {"instance.delete", "instance.restore", "instance.cleanup_failed", "instance.purge_deleted"}:
                    message = f"instance {job['action'].removeprefix('instance.')}d"
                else:
                    message = "device cache refreshed" if job["action"] == "instance.refresh_devices" else "latest device request approved"
                operation_status = "success" if status == "succeeded" else "failed"
                if (
                    job["action"] == "instance.approve_latest_device"
                    and "No pending device request found" in (payload.get("output") or "")
                ):
                    operation_status = "skipped"
                    message = "No pending device request found."
                metadata_store.record_operation(
                    request_id=request_id,
                    actor_user_id=job["actor_user_id"],
                    instance_id=None if job["action"] in {"instance.cleanup_failed", "instance.purge_deleted"} else job["instance_id"],
                    source_service="manager-executor",
                    action=job["action"],
                    status=operation_status,
                    message=message,
                    conn=conn,
                )
    except ValueError as exc:
        status_code = 404 if "not found" in str(exc) else 409
        return jsonify({"error": str(exc)}), status_code
    job = metadata_store.get_execution_job(request_id, db_file=DB_FILE)
    return jsonify({"job": execution_job_payload(job)})


if __name__ == "__main__":
    app.run(
        host=os.environ.get("FLASK_HOST", "0.0.0.0"),
        port=int(os.environ.get("FLASK_PORT", "8082")),
    )
