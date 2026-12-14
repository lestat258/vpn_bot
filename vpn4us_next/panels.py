"""Panel observation and one-shot writes. The default simulator has no network."""
from dataclasses import asdict
from http.client import HTTPSConnection
import json
import ssl
from urllib.parse import urlsplit, quote
from collections import defaultdict
import hashlib

from vpn4us_next.registry import rights
from vpn4us_next.setup_profile import preview_new_setup, https_url
from vpn4us_next.vault import canonical, now, require, read, write

FLOW = "xtls-rprx-vision"


def https(url, path, token, payload=None, headers=None):
    target = urlsplit(url)
    require(target.scheme == "https" and target.hostname and not target.username)
    options = {}
    if target.hostname in ("api.telegram.org", "api.yookassa.ru"):
        # Never use the lab panel certificate as a trust anchor for third parties.
        options["context"] = ssl.create_default_context(cafile=ssl.get_default_verify_paths().openssl_cafile)
    conn = HTTPSConnection(target.hostname, target.port, timeout=8, **options)
    try:
        conn.request("GET" if payload is None else "POST", target.path.rstrip("/") + path,
                     None if payload is None else canonical(payload),
                     {"Content-Type": "application/json", "Authorization": token, **(headers or {})})
        response = conn.getresponse()
        require(response.status in (200, 201), "REMOTE_REJECTED")
        body = response.read(8_000_001)
        require(len(body) <= 8_000_000)
        return json.loads(body)
    finally:
        conn.close()


def check_tls(host, port):
    connection = HTTPSConnection(host, port, timeout=5)
    try:
        connection.connect()
    finally:
        connection.close()


class Lab:
    """Separate synthetic panel state. Deliberately excluded from service backups."""
    def __init__(self, path, pid, placements):
        self.path = path / ("lab-" + pid + ".json")
        self.pid = pid
        self.placements = placements

    def inventory(self):
        return json.loads(read(self.path)) if self.path.exists() else []

    def change(self, action, client, ids):
        rows = self.inventory()
        if action == "add":
            rows.append(dict(client=client, inboundIds=ids, usedTraffic=0))
        else:
            row = next(r for r in rows if r["client"]["email"] == client["email"])
            row["inboundIds"] = ids
        write(self.path, canonical(rows), replace=True)

    def uri(self, placement, uid):
        return f"vless://{uid}@{placement.route_id}.example.invalid:443?security=tls#{placement.route_id}"


def panel_object(value):
    """3x-ui can return a nested object or a JSON-encoded object."""
    if isinstance(value, str):
        value = json.loads(value)
    require(isinstance(value, dict), "INVALID_PANEL_OBJECT")
    return value


class XUI:
    """Restricted 3x-ui test profile: dedicated TCP/TLS inbounds, direct DNS/port."""
    def __init__(self, url, token, pid, placements, *, local=False):
        self.local = local
        if local:
            require(urlsplit(url).hostname == "127.0.0.1", "LOOPBACK_REQUIRED")
        self.url, self.token, self.pid, self.placements = url, token, pid, placements
        self.targets = {}

    def request(self, path, payload=None):
        obj = https(self.url, "/panel/api/" + path, "Bearer " + self.token, payload)
        require(obj["success"] is True)
        return obj.get("obj")

    def inventory(self):
        rows = self.request("inbounds/list")
        require(isinstance(rows, list) and rows)
        inbounds = {r["id"]: r for r in rows}
        require(len(inbounds) == len(rows))
        linked = None
        for p in self.placements:
            r = inbounds[p.inbound_id]
            # Dedicated test installation marker, provisioned out of band.
            marker = f"vpn4us:{self.pid}:{p.node_instance_id or '-'}:{p.route_id}"
            require(r["remark"] == marker and r["enable"] is True and r["protocol"] == "vless")
            if p.node_instance_id is None:
                require(r.get("nodeId") in (None, 0), "WRONG_NODE")
            else:
                if linked is None:
                    linked = self.request("nodes/list")
                    require(isinstance(linked, list))
                nodes = [node for node in linked if node["id"] == r["nodeId"]]
                require(len(nodes) == 1 and type(r["nodeId"]) is int and r["nodeId"] > 0)
                node = nodes[0]
                require(node["name"] == p.node_instance_id and node["enable"] is True
                        and node["status"] == "online" and type(node["lastHeartbeat"]) is int
                        and 0 <= now() // 1000 - node["lastHeartbeat"] <= 150, "NODE_UNVERIFIED")
            stream = panel_object(r["streamSettings"])
            require(stream["network"] == "tcp" and stream["security"] == "tls"
                    and r["disableFlow"] is False and 1 <= r["port"] <= 65535)
            host = stream["tlsSettings"]["serverName"]
            require(https_url("https://" + host, origin=True) == "https://" + host and ":" not in host)
            if self.local:
                require(host == "127.0.0.1" and r["listen"] == host and r["port"] >= 1024,
                        "LOCAL_ROUTE_REQUIRED")
            if self.targets.get(p.route_id) != (host, r["port"]):
                check_tls(host, r["port"])
            self.targets[p.route_id] = (host, r["port"])
        if self.local:
            require(set(inbounds) == {p.inbound_id for p in self.placements}, "DEDICATED_PANEL_REQUIRED")
        clients = {}
        for r in rows:
            members = panel_object(r["settings"])["clients"]
            require(isinstance(members, list), "INVALID_CLIENT_LIST")
            for c in members:
                email = c["email"]
                entry = clients.setdefault(email, dict(client=c, inboundIds=[]))
                require(entry["client"] == c and r["id"] not in entry["inboundIds"])
                entry["inboundIds"].append(r["id"])
        return list(clients.values())

    def detail(self, row):
        info = self.request("clients/get/" + quote(row["client"]["email"], safe=""))
        require(sorted(info["inboundIds"]) == sorted(row["inboundIds"]))
        return info

    def change(self, action, client, ids):
        if action == "add":
            self.request("clients/add", dict(client=client, inboundIds=ids))
        else:
            self.request("clients/update/" + quote(client["email"], safe="") +
                         "?inboundIds=" + ",".join(map(str, ids)), client)

    def uri(self, placement, uid):
        host, port = self.targets[placement.route_id]
        return (f"vless://{uid}@{host}:{port}?security=tls&type=tcp&encryption=none"
                f"&flow={FLOW}&sni={host}#{placement.route_id}")


def adapters(d, home):
    profile = preview_new_setup(d["profile"])
    items = {}
    for p in profile.panels:
        pid = p.instance_id
        placements = [r for r in profile.topology.placements if r.panel_instance_id == pid]
        if d["backend"] == "lab":
            items[pid] = Lab(home, pid, placements)
        else:
            items[pid] = XUI(p.api_url, d["credentials"][f"panel.{pid}.api_token"], pid, placements,
                             local=d["backend"] == "xui-local")
    return items


def discover(d, home):
    for api in adapters(d, home).values():
        api.inventory()


def verify_client(c, expected):
    for field, value in expected.items():
        actual = c.get(field)
        # Global client records have a positive numeric row ID and a separate VLESS UUID.
        if field == "id" and (field not in c or (type(actual) is int and actual > 0)):
            actual = c.get("uuid")
        require(type(actual) is type(value) and actual == value, "CLIENT_MISMATCH")
    require(c.get("uuid", expected["id"]) == expected["id"] and not c.get("reset", 0))


def observe(api, expected):
    matches = []
    for row in api.inventory():
        c = row["client"]
        if (c["email"] == expected["email"] or c.get("subId") == expected["subId"]
                or expected["id"] in (c.get("id"), c.get("uuid"))):
            verify_client(c, expected)
            matches.append(row)
    require(len(matches) <= 1, "CONFLICT")
    if not matches:
        return None
    row = matches[0]
    if isinstance(api, XUI):
        row = api.detail(row)
        verify_client(row["client"], expected)
    require(all(type(i) is int and i > 0 for i in row["inboundIds"]))
    return row


def project(v, sid, row, api, placements):
    pid = api.pid
    ids = sorted(p.inbound_id for p in placements)
    base = row["bases"].get(pid, row["used"])
    client = dict(email="v2_" + sid, id=row["uid"], subId=row["subid"], enable=True,
                  expiryTime=row["end"], totalGB=row["limit"] - base, limitIp=row["ips"], flow=FLOW)
    journal = v.data["operations"]
    key = hashlib.sha256(canonical([sid, pid, row["rev"], ids,
                                   [asdict(p) for p in placements]])).hexdigest()
    pending = [op for op in journal.values() if op["sid"] == sid and op["pid"] == pid
               and op["state"] != "verified"]
    actual = observe(api, client)
    if actual is not None and row["limit"]:
        counter = actual["usedTraffic"]
        require(type(counter) is int and counter >= 0 and base + counter >= row["used"], "COUNTER_RESET")
        row["used"] = min(row["limit"], base + counter)
        require(row["used"] < row["limit"], "EXHAUSTED")
    if actual is None or sorted(actual["inboundIds"]) != ids:
        require(not pending and key not in journal, "NO_REPLAY")
        if actual is None:
            require(pid not in row["bases"], "MISSING_KNOWN_CLIENT")
            action = "add"
        else:
            require(pid in row["bases"] and row["observed"][pid] == sorted(actual["inboundIds"]),
                    "UNKNOWN_MEMBERSHIP")
            action = "move"
        require(rights(sid, row).effective(now()))
        journal[key] = dict(sid=sid, pid=pid, action=action, state="pending", at=now(), ids=ids)
        row["bases"][pid] = base
        v.commit()
        api.change(action, client if action == "add" else actual["client"], ids)
        actual = observe(api, client)
    require(actual is not None and sorted(actual["inboundIds"]) == ids)
    require(pid in row["bases"], "UNTRACKED_CLIENT")
    if row["limit"]:
        usage = actual["usedTraffic"]
        require(type(usage) is int and usage >= 0 and base + usage >= row["used"], "COUNTER_RESET")
        row["used"] = min(row["limit"], base + usage)
    row["observed"][pid] = ids
    if key in journal:
        journal[key]["state"] = "verified"
    require(not pending or all(op["state"] == "verified" for op in pending))
    require(not row["limit"] or row["used"] < row["limit"], "EXHAUSTED")
    require(rights(sid, row).effective(now()))
    for p in placements:
        row["proof"][p.route_id] = dict(rev=row["rev"], placement=asdict(p),
                                        until=now() + 300000, uri=api.uri(p, row["uid"]))


def sync(v, apis=None, *, recovery_verified=False):
    d = v.data
    require(d["phase"] == "active" or (d["phase"] == "recovery" and recovery_verified))
    apis = adapters(d, v.home) if apis is None else apis
    topology = preview_new_setup(d["profile"]).topology.index()
    held = []
    for sid, row in d["rows"].items():
        row["proof"] = {}
        if not rights(sid, row).effective(now()) or (row["limit"] and row["used"] >= row["limit"]):
            continue
        if not row["quota_known"]:
            held.append(sid)
            continue
        groups = defaultdict(list)
        for rid in sorted(row["routes"]):
            groups[topology[rid].panel_instance_id].append(topology[rid])
        for pid, placements in groups.items():
            try:
                project(v, sid, row, apis[pid], placements)
            except Exception:
                for p in placements:
                    row["proof"].pop(p.route_id, None)
                held.append(sid)
            v.commit()
    v.commit()
    return sorted(set(held))
