"""Single-host P0 reconciliation. Run from a trusted checkout with the manager environment."""
import argparse
import fcntl
import ipaddress
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "services" / name) for name in ("manager-control", "manager-web")]
import egress_preview as egress
import metadata_store as store

TABLE = "ocm_egress_p0"


def run(*args, source=None):
    return subprocess.run(args, input=source, text=True, capture_output=True,
                          timeout=15, check=True).stdout


def check_networks(pool):
    ids = run("docker", "network", "ls", "-q").split()
    if not ids:
        raise ValueError("Docker network inventory unavailable")
    networks = json.loads(run("docker", "network", "inspect", *ids))
    tenants = 0
    for item in networks:
        label = (item.get("Labels") or {}).get("com.openclaw.tenant-network")
        subnets = [ipaddress.ip_network(row["Subnet"]) for row in item["IPAM"].get("Config") or []
                   if row.get("Subnet")]
        if label is None:
            if any(pool.overlaps(net) for net in subnets):
                raise ValueError("non-tenant network overlaps pool")
            continue
        if (label != item["Name"] or item["Driver"] != "bridge" or item["EnableIPv6"]
                or len(subnets) != 1 or subnets[0].version != 4 or not subnets[0].subnet_of(pool)):
            raise ValueError("unsupported tenant network")
        tenants += 1
    if not tenants:
        raise ValueError("no managed tenant networks")


def rules(policy):
    # Match both the requested address and Docker's translated destination.
    lines = [f"table ip {TABLE} {{"]
    for name, priority in (("before_nat", -149), ("after_nat", -91)):
        lines.extend([f"chain {name} {{",
                      f"type filter hook prerouting priority {priority}; policy accept;"])
        for net in ipaddress.collapse_addresses(map(ipaddress.ip_network, policy["deny"])):
            dest = str(net.network_address) if net.prefixlen == 32 else str(net)
            lines.append(f"ip saddr {policy['pool']} ip daddr {dest} ct direction original drop")
        lines.append("}")
    return "\n".join(lines + ["}", ""])


def reconcile(policy, apply):
    if egress.scope() != (policy["pool"], policy["required"]):
        raise ValueError("local scope differs from publication")
    check_networks(ipaddress.ip_network(policy["pool"]))
    expected = rules(policy)

    def matches():
        actual = run("nft", "-n", "-y", "list", "table", "ip", TABLE)
        if not all(f"chain {name} {{" in actual for name in ("before_nat", "after_nat")):
            raise ValueError("unexpected table layout; refusing to replace it")
        return actual.split() == expected.split()

    exists = f"table ip {TABLE}" in run("nft", "list", "tables").splitlines()
    if exists and matches():
        return True
    batch = (f"delete table ip {TABLE}\n" if exists else "") + expected
    run("nft", "-c", "-f", "-", source=batch)
    if not apply:
        return False
    run("nft", "-f", "-", source=batch)
    return matches()


def main(apply):
    with store.connect(readonly=True) as conn:
        raw = store.get_setting(egress.PUBLISHED, conn=conn)
    if raw is None:
        print("No published P0 policy")
        return 0
    policy = egress.validate_policy(json.loads(raw))
    try:
        ok = reconcile(policy, apply)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Node check failed: {exc}", file=sys.stderr)
        ok = False
    if apply:
        report = dict(revision=policy["revision"], checked=int(time.time()), ok=ok)
        with store.connect() as conn:
            store.begin_write(conn)
            if store.get_setting(egress.PUBLISHED, conn=conn) != raw:
                print("Publication changed during reconciliation; retry")
                return 1
            store.set_setting(egress.REPORT, json.dumps(report), conn=conn)
    print(f"P0 v{policy['revision']}: {'verified' if ok else 'not verified'}")
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="replace dedicated nft table and report")
    args = parser.parse_args()
    if args.apply:
        lock = open("/run/ocm-egress-p0.lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    sys.exit(main(args.apply))
