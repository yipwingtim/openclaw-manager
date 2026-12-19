"""Offline administrator drafts. Never resolve a name or contact a target."""
import csv
import io
import ipaddress
import re

KEY = "egress.preview.v1"
HEADER = ["name", "level", "kind", "value"]
EMPTY = {"revision": 0, "zones": [], "resources": [], "bindings": {}}


def label(value):
    value = value.strip()
    if not re.fullmatch(r"[\w\u4e00-\u9fff][\w .()（）-]{0,63}", value):
        raise ValueError("名称须为 1–64 个字，以文字或数字开头")
    return value


def domain(value):
    try:
        host = value.strip().encode("idna").decode().lower().removesuffix(".")
    except UnicodeError:
        raise ValueError("域名编码无效") from None
    parts = host.split(".")
    if (len(host) > 253 or len(parts) < 2 or not re.search("[a-z]", parts[-1])
            or all(re.fullmatch(r"(0x[0-9a-f]+|[0-9]+)", p) for p in parts)
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in parts)):
        raise ValueError("请输入完整域名，不含协议、通配符、端口或路径")
    return host


def network(value):
    if "%" in value:
        raise ValueError("不能指定接口")
    try:
        net = ipaddress.ip_network(value.strip(), strict=True)
    except ValueError:
        raise ValueError("请输入有效 IP 或对齐的 CIDR 网段") from None
    if net.version == 6 and net.subnet_of(ipaddress.ip_network("::ffff:0:0/96")):
        return ipaddress.ip_network((net.network_address.ipv4_mapped, net.prefixlen - 96))
    return net


def address(value):
    if "/" in value or "%" in value:
        raise ValueError("解析结果须为单个 IP")
    return network(value).network_address


def zone(name, level, kind, value):
    if level not in ("P0", "P1", "P2") or kind not in ("cidr", "domain", "suffix"):
        raise ValueError("区域级别或类型无效")
    return dict(name=label(name), level=level, kind=kind,
                value=str(network(value)) if kind == "cidr" else domain(value))


def matches(z, host, ip):
    if z["kind"] == "cidr":
        return ip in network(z["value"])
    return host == z["value"] or (z["kind"] == "suffix" and host.endswith("." + z["value"]))


def reserved(ip):
    return (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified
            or ip.is_reserved or (ip.version == 6 and ip.is_site_local))


def resource(name, host, port, cidr):
    net = network(cidr)
    if not port.isascii() or not port.isdigit() or len(port) > 5 or int(port) not in (80, 443):
        raise ValueError("首期只支持 Web 端口 80 和 443")
    if not net.prefixlen or reserved(net.network_address):
        raise ValueError("请指定具体服务的地址范围，不支持保留地址")
    return dict(name=label(name), host=domain(host), port=str(int(port)), cidr=str(net))


def validate(data):
    if (not isinstance(data, dict) or set(data) != set(EMPTY)
            or type(data["revision"]) is not int or data["revision"] < 0
            or not isinstance(data["bindings"], dict)):
        raise ValueError("草稿结构无效")
    for key, convert in (("zones", zone), ("resources", resource)):
        rows = data[key]
        if not isinstance(rows, list) or len(rows) > 1000:
            raise ValueError("每个目录最多 1000 条")
        names, values = set(), set()
        for row in rows:
            if not isinstance(row, dict) or not all(isinstance(v, str) for v in row.values()) or convert(**row) != row:
                raise ValueError("草稿条目无效")
            ident = (row["kind"], row["value"]) if key == "zones" else (row["host"], row["port"], row["cidr"])
            if row["name"] in names or ident in values:
                raise ValueError("名称或目标重复：" + row["name"])
            names.add(row["name"])
            values.add(ident)
    for binding in data["bindings"].values():
        if (not isinstance(binding, dict) or set(binding) != {"mode", "grants"}
                or binding["mode"] not in ("standard", "strict")
                or not isinstance(binding["grants"], list)
                or not all(isinstance(g, str) for g in binding["grants"])
                or not set(binding["grants"]) <= names):
            raise ValueError("实例策略或资源引用无效")
    return data


def import_zones(text):
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")), strict=True)
    try:
        if next(reader, None) != HEADER:
            raise ValueError("CSV 表头须为 name,level,kind,value")
        rows = []
        for fields in reader:
            if not fields:
                continue
            if len(fields) != 4 or len(rows) >= 200:
                raise ValueError("每行须有四列，每批最多 200 条")
            rows.append(zone(*(v.strip() for v in fields)))
    except (csv.Error, ValueError) as exc:
        raise ValueError(f"CSV 第 {reader.line_num} 行：{exc}") from None
    if not rows:
        raise ValueError("CSV 没有区域记录")
    return rows


def update(data, action, form):
    if action == "import":
        data["zones"].extend(import_zones(form["csv"]))
    elif action == "unbind":
        if form["instance"] not in data["bindings"]:
            raise ValueError("不存在该实例草稿")
        del data["bindings"][form["instance"]]
    elif action == "bind":
        data["bindings"][form["instance"]] = dict(mode=form["mode"], grants=form["grants"])
    elif action in ("zone", "resource", "remove_zone", "remove_resource"):
        kind = action.removeprefix("remove_")
        rows = data[kind + "s"]
        old = form.get("old", "")
        if old:
            if kind == "resource" and any(old in b["grants"] for b in data["bindings"].values()):
                raise ValueError("该资源已绑定，请先解除授权")
            found = next((r for r in rows if r["name"] == old), None)
            if not found:
                raise ValueError("条目不存在")
            rows.remove(found)
        if action == "zone":
            rows.append(zone(form["name"], form["level"], form["kind"], form["value"]))
        elif action == "resource":
            rows.append(resource(form["name"], form["host"], form["port"], form["cidr"]))
        elif not old:
            raise ValueError("请选择要移除的条目")
    else:
        raise ValueError("未知草稿操作")
    data["revision"] += 1
    return validate(data)


def preview(data, form):
    binding = data["bindings"].get(form["instance"])
    host = domain(form["host"])
    port = form["port"]
    ips = [address(v.strip()) for v in form["addresses"].split(",")]
    if not 1 <= len(ips) <= 16 or port not in ("80", "443"):
        raise ValueError("仅支持 1–16 个地址及 Web 端口 80、443")
    hits = sorted({(z["level"], z["name"]) for z in data["zones"]
                   if any(matches(z, host, ip) for ip in ips)})
    def result(allowed, reason):
        return dict(allowed=allowed, reason=reason, zones=[" ".join(v) for v in hits],
                    host=host, port=port, addresses=", ".join(map(str, ips)))
    if any(map(reserved, ips)) or any(level == "P0" for level, _ in hits):
        return result(False, "命中保留地址或 P0 强制保护区")
    if not binding:
        return result(False, "实例未配置草稿策略，仅保留平台基础依赖")
    protected = hits or any(not ip.is_global for ip in ips)
    for r in data["resources"]:
        if (r["name"] in binding["grants"] and host == r["host"] and port == r["port"]
                and all(ip in network(r["cidr"]) for ip in ips)):
            return result(True, "匹配授权服务：" + r["name"] + ("（校内入口）" if protected else "（公网代理）"))
    if any(r["host"] == host for r in data["resources"]):
        return result(False, "目录域名未匹配授权、端口或地址范围")
    if protected:
        return result(False, "校内或非公网目标未匹配完整授权")
    if binding["mode"] == "strict":
        return result(False, "严格白名单模式未授权")
    return result(True, "重点保护模式：未命中已登记区域，按公网 Web 处理")
