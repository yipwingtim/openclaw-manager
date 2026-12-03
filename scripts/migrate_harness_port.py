"""Migrate one existing Harness instance inside manager-executor."""
import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "services/manager-web"), str(REPO / "services/manager-executor")]
import metadata_store as store
from executor import get_adapter
from product_capabilities import harness_access_path


def checked(result):
    code, output = result
    if code:
        raise RuntimeError(output)
    return output


def inspect(adapter, name):
    code, output = adapter.run_command(["docker", "container", "inspect", name])
    if code and "no such" in output.lower():
        return None
    return json.loads(checked((code, output)))[0]


def docker(adapter, *args, timeout=120):
    return checked(adapter.run_command(["docker", *args], timeout=timeout))


def preflight(adapter, instance, root):
    app = adapter.get_runtime_target(instance)
    gateway = adapter.gateway_target(instance)
    path = harness_access_path(instance["legacy_user_id"])
    if (instance["status"] != "active" or instance["port"] is not None
            or instance["access_url"] != path or app != "deepseek-harness_" + instance["legacy_user_id"]):
        raise ValueError("expected an active managed path instance")
    conf = adapter.ingress_conf(instance)
    if not conf.is_file() or conf.is_symlink() or f"location ^~ {path}" not in conf.read_text():
        raise ValueError("legacy route missing or unexpected")
    if (root / ".managed-defaults").read_bytes() != adapter.PROFILE_REVISION:
        raise ValueError("managed profile revision differs; refresh the path instance first")
    for entry in ("workspace", "state", "gateway-auth"):
        directory = root / entry
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError(f"unexpected instance directory: {directory}")
    mounts = {"/workspace": "workspace", "/state": "state", "/run/harness-auth": "gateway-auth"}
    old = {}
    for name, expected in ((app, mounts), (gateway, {"/run/harness-auth": "gateway-auth"})):
        info = inspect(adapter, name)
        if not info or not info["State"]["Running"]:
            raise ValueError(f"{name} must be running")
        actual = {m["Destination"]: m["Source"] for m in info["Mounts"] if m["Type"] == "bind"}
        if len(info["Mounts"]) != len(expected) or actual != {k: str(root / v) for k, v in expected.items()}:
            raise ValueError(f"unexpected mounts for {name}")
        old[name] = info["Id"]
    for name in (app + "-path-backup", gateway + "-path-backup", gateway + "-https"):
        if inspect(adapter, name):
            raise ValueError(f"container already exists: {name}")
    for file in (root / "node-home", root / "https.conf", conf.with_suffix(".port-backup")):
        if os.path.lexists(file):
            raise ValueError(f"migration destination already exists: {file}")
    for image in (f"openclaw-manager/deepseek-harness:{adapter.VERSION}", "nginx:alpine"):
        docker(adapter, "image", "inspect", "--format", "{{.Id}}", image)
    docker(adapter, "exec", app, "sh", "-ec", "test -d /home/node && test ! -L /home/node")
    return old


def recover(adapter, instance, root, old):
    # Original container IDs make recovery repeatable across partial stops and renames.
    app = adapter.get_runtime_target(instance)
    gateway = adapter.gateway_target(instance)
    for name in (gateway + "-https", gateway, app):
        info = inspect(adapter, name)
        if info and info["Id"] != old.get(name):
            docker(adapter, "rm", "-f", info["Id"])
    for name in (app, gateway):
        info = inspect(adapter, old[name])
        if info["Name"] != "/" + name:
            docker(adapter, "rename", old[name], name)
        if not info["State"]["Running"]:
            docker(adapter, "start", old[name])
    conf = adapter.ingress_conf(instance)
    backup = conf.with_suffix(".port-backup")
    if backup.exists():
        backup.replace(conf)
    checked(adapter.reload_nginx())
    (root / "https.conf").unlink(missing_ok=True)
    home = root / "node-home"
    if home.exists():
        home.rename(root / ("node-home-recovered-" + uuid.uuid4().hex))



def migrate(adapter, conn, instance, apply, rollback):
    if not instance or instance["product"] != "deepseek-harness":
        raise ValueError("expected an existing DeepSeek Harness UUID")
    root = adapter.public_dir / "instances/deepseek-harness" / instance["public_id"]
    if root.resolve() != root or adapter.data_dir(instance) != root:
        raise ValueError("unexpected instance data path")
    journal = root / ".port-migration.json"
    if conn.execute("SELECT 1 FROM execution_jobs WHERE instance_id=? AND status IN ('queued','running')",
                    (instance["id"],)).fetchone():
        raise ValueError("instance has a pending lifecycle job")
    if rollback:
        if instance["status"] != "active":
            raise ValueError("recovery requires the original active instance")
        saved = json.loads(journal.read_text())
        if instance["port"] not in (None, saved["port"]):
            raise ValueError("instance port differs from migration record")
        # Verify both originals before removing any replacement.
        for name, ident in saved["old"].items():
            original = inspect(adapter, ident)
            if not original or original["Name"] not in ("/" + name, "/" + name + "-path-backup"):
                raise ValueError("original path container missing or renamed")
        recover(adapter, instance, root, saved["old"])
        if instance["port"] is not None:
            now = store.utc_now()
            conn.execute("UPDATE instances SET port=NULL,access_url=?,admin_url=?,updated_at=? WHERE id=?",
                         (saved["access_url"], saved["admin_url"], now, instance["id"]))
            conn.execute("DELETE FROM instance_endpoints WHERE instance_id=? AND endpoint_type='legacy_port' AND external_port=?",
                         (instance["id"], saved["port"]))
            conn.execute("UPDATE ports SET status='released',released_at=? WHERE instance_id=? AND port=?",
                         (now, instance["id"], saved["port"]))
        conn.commit()
        journal.unlink()
        return "path runtime recovered"
    if instance["port"] is not None:
        return f"already on dedicated port {instance['port']}"
    if journal.exists():
        raise ValueError("interrupted migration; run --recover first")
    old = preflight(adapter, instance, root)
    if not apply:
        return f"ready: {instance['access_url']}  data={root}  containers={', '.join(old)}"
    port = adapter._allocate_port()
    candidate = dict(instance, port=port)
    url = adapter.access_url(candidate)
    now = store.utc_now()
    # Reserve only a free/released port. The transaction also covers endpoint publication.
    if conn.execute("""INSERT INTO ports(port,instance_id,status,created_at)
            VALUES (?,?,'allocated',?) ON CONFLICT(port) DO UPDATE SET
            instance_id=excluded.instance_id,status='allocated',created_at=excluded.created_at,
            released_at=NULL WHERE ports.status='released'""", (port, instance["id"], now)).rowcount != 1:
        raise ValueError("port already reserved")
    app, gateway = adapter.get_runtime_target(instance), adapter.gateway_target(instance)
    conf = adapter.ingress_conf(instance)
    if conn.execute("SELECT 1 FROM instance_endpoints WHERE instance_id=? AND endpoint_type='legacy_port'",
                    (instance["id"],)).fetchone():
        raise ValueError("path instance already has a port endpoint")
    saved = dict(old=old, port=port, access_url=instance["access_url"], admin_url=instance["admin_url"])
    adapter._write_private_file(journal, json.dumps(saved).encode())
    try:
        for name in (gateway, app):
            docker(adapter, "stop", old[name])
            docker(adapter, "rename", old[name], name + "-path-backup")
        # Docker copies the stopped container's current home, including dotfiles and ownership.
        docker(adapter, "cp", "-a", old[app] + ":/home/node", str(root / "node-home"), timeout=1800)
        checked(adapter._launch_containers(candidate, root, root / "gateway-auth", app,
                                          adapter.tenant_network(candidate)))
        checked(adapter.configure_ingress(candidate))
        # Probe the new TLS listener without a session; UIS must receive the exact instance UUID.
        probe = """const https = require('node:https');
const [listener, authority, login] = process.argv.slice(1);
const req = https.get({hostname: listener, port: 443, path: '/', rejectUnauthorized: false,
    headers: {host: authority}}, res => {
    res.resume();
    process.exitCode = res.statusCode === 302 && res.headers.location === login ? 0 : 1;
});
req.on('error', () => process.exit(1));
req.setTimeout(5000, () => req.destroy());"""
        public = urlsplit(url)
        login = f"https://{public.hostname}:30015/login?instance={instance['public_id']}"
        docker(adapter, "exec", gateway, "node", "-e", probe, gateway + "-https", public.netloc, login)
        conf.rename(conf.with_suffix(".port-backup"))
        checked(adapter.reload_nginx())
        conn.execute("UPDATE instances SET port=?,access_url=?,admin_url=?,updated_at=? WHERE id=?",
                     (port, url, url, now, instance["id"]))
        conn.execute("""INSERT INTO instance_endpoints(instance_id,endpoint_type,external_port,access_url,
                     status,created_at,updated_at) VALUES (?,'legacy_port',?,?,'active',?,?)
                     ON CONFLICT(instance_id,endpoint_type) DO UPDATE SET external_port=excluded.external_port,
                     access_url=excluded.access_url,status='active',updated_at=excluded.updated_at""",
                     (instance["id"], port, url, now, now))
    except Exception:
        recover(adapter, instance, root, old)
        journal.unlink()
        raise
    return f"migrated: {url} (original containers retained as *-path-backup)"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("public_id", type=uuid.UUID)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--recover", action="store_true", help="restore the original path containers and endpoint")
    args = parser.parse_args()
    with store.connect(readonly=not (args.apply or args.recover)) as conn:
        if args.apply or args.recover:
            store.begin_write(conn)
        instance = store.get_instance_by_public_id(str(args.public_id), conn=conn)
        result = migrate(get_adapter("deepseek-harness"), conn, instance, args.apply, args.recover)
    print(result)


if __name__ == "__main__":
    main()
