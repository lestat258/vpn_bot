"""Ledger, stable address registry, recovery gates and immutable replacement plans."""
from copy import deepcopy
from hashlib import sha256
import secrets
from uuid import uuid4, UUID
from urllib.parse import urlsplit

from vpn4us_next.entitlements import (Entitlement, Status, PlacementEvidence, _token_digest,
                                       issue_address, preview_subscription)
from vpn4us_next.setup_profile import preview_new_setup, identifier, integer
from vpn4us_next.topology import preview_replacement, Placement
from vpn4us_next.vault import canonical, now, require, unpack, read


def rights(sid, row):
    return Entitlement(sid, row["owner"], row["rev"], row["end"], row["limit"],
                       row["ips"], Status(row["status"]), frozenset(row["routes"]))


def policy(profile, mapping):
    require(set(mapping) == {t.tariff_id for t in profile.tariffs}, "TARIFF_MAPPING")
    for t in profile.tariffs:
        routes = mapping[t.tariff_id]
        require(isinstance(routes, list) and routes and len(set(routes)) == len(routes))
        panels = {profile.topology.index()[r].panel_instance_id for r in routes}
        require(len(panels) == 1 or not (t.ip_limit or t.traffic_gb), "GLOBAL_LIMIT")


def fresh(raw, mapping, secrets_by_slot, backend="lab"):
    p = preview_new_setup(raw)
    policy(p, mapping)
    require(p.backup_destination == "external_encrypted", "EXTERNAL_BACKUP_REQUIRED")
    require(backend in ("lab", "xui", "xui-local") and p.environment == "test", "TEST_ONLY")
    slots = set(p.secret_slots) - {"backup.encryption_key"}
    if backend == "xui-local":
        require(p.payment_provider == "disabled" and p.tax_provider == "disabled", "LOCAL_ONLY")
        slots.remove("telegram.bot_token")
        for url in [p.admin_origin, p.subscription_origin, *(panel.api_url for panel in p.panels)]:
            parts = urlsplit(url)
            require(parts.hostname == "127.0.0.1" and parts.port and parts.port >= 1024, "LOOPBACK_REQUIRED")
        require(all(r.node_instance_id is None for r in p.topology.placements), "LOCAL_ONLY")
    require(set(secrets_by_slot) == slots)
    require(all(isinstance(v, str) and v.strip() for v in secrets_by_slot.values()))
    return dict(schema=1, instance=uuid4().hex, revision=1, profile=raw, mapping=mapping,
                backend=backend, credentials=secrets_by_slot, phase="setup", rows={}, ledger={},
                operations={}, history=[], retired=[], snapshot=None, last_backup=0, orders={},
                offset=0)


def validate(d):
    require(d["schema"] == 1 and d["phase"] in ("setup", "recovery", "active"))
    profile = preview_new_setup(d["profile"])
    tariffs = {t.tariff_id: t for t in profile.tariffs}
    credentials = d["credentials"].copy()
    if "local_bot" in d:
        require(d["backend"] == "xui-local" and d["local_bot"] and credentials.pop("telegram.bot_token"))
    fresh(d["profile"], d["mapping"], credentials, d["backend"])
    require(len(d["rows"]) == len(d["ledger"]))
    payments = [o["payment"] for o in d["orders"].values() if "payment" in o]
    require(len(payments) == len(set(payments)))
    require(0 < d["revision"] and len(d["instance"]) == 32)
    require(set(d["retired"]).isdisjoint(p.instance_id for p in profile.panels))
    for field in ("uid", "digest", "subid"):
        require(len({x[field] for x in d["rows"].values()}) == len(d["rows"]))
    for sid, row in d["rows"].items():
        e = rights(sid, row)
        require(str(UUID(row["uid"])) == row["uid"] and len(row["digest"]) == 64)
        require(row["routes"] == d["mapping"][row["tariff"]])
        require(0 <= row["used"] <= e.traffic_limit_bytes)
        event = d["ledger"][row["event"]]
        tariff = tariffs[row["tariff"]]
        require(event == dict(sid=sid, owner=e.owner_id, tariff=row["tariff"],
                              amount=tariff.price_kopecks, at=e.expires_ms - tariff.duration_days * 86400000))
        require(e.traffic_limit_bytes == tariff.traffic_gb * 2**30 and e.ip_limit == tariff.ip_limit)
    for order in d["orders"].values():
        require(order["state"] in ("creating", "waiting", "paid", "canceled"))
        require(order["amount"] == tariffs[order["tariff"]].price_kopecks)
        if order["state"] == "paid":
            event = d["ledger"]["pay-" + identifier(order["payment"])]
            require(event["sid"] == order["sid"] and event["owner"] == order["owner"]
                    and event["tariff"] == order["tariff"])
    for op in d["operations"].values():
        require(op["sid"] in d["rows"] and op["state"] in ("pending", "verified", "held"))


def restore(vault, source, keyfile):
    obj = unpack(source, keyfile, validate)
    d = obj["data"]
    d.update(phase="recovery", snapshot=obj["taken"], last_backup=0)
    d["archive_key_id"] = sha256(read(keyfile)).hexdigest()
    for row in d["rows"].values():
        row["proof"] = {}
        row["quota_known"] = not row["limit"]
    for op in d["operations"].values():
        if op["state"] == "pending":
            op["state"] = "held"
    vault.initialize(d)


def grant(v, event, owner, tariff, amount, *, recovery=False):
    d = v.data
    require(d["phase"] == "active" or (recovery and d["phase"] == "recovery"
            and event.startswith("pay-") and d["backend"] == "xui"), "LOCKED")
    identifier(event)
    integer(owner, 1, 2**52 - 1)
    integer(amount, 0, 10**12)
    if event in d["ledger"]:
        prior = d["ledger"][event]
        require((owner, tariff, amount) == (prior["owner"], prior["tariff"], prior["amount"]),
                "EVENT_CONFLICT")
        return prior["sid"], None
    t = next(t for t in preview_new_setup(d["profile"]).tariffs if t.tariff_id == tariff)
    require(amount == t.price_kopecks, "AMOUNT_MISMATCH")
    sid = uuid4().hex
    address = issue_address(sid)
    at = now()
    d["ledger"][event] = dict(sid=sid, owner=owner, tariff=tariff, amount=amount, at=at)
    d["rows"][sid] = dict(owner=owner, event=event, tariff=tariff, rev=1, status="active",
                          end=at + t.duration_days * 86400000, limit=t.traffic_gb * 2**30,
                          ips=t.ip_limit, routes=d["mapping"][tariff], used=0, quota_known=True,
                          uid=str(uuid4()), subid=secrets.token_hex(8), digest=address.binding.token_digest,
                          proof={}, bases={}, observed={})
    d["revision"] += 1
    v.commit()
    return sid, address.url(d["profile"]["service"]["subscription_origin"])


def rotate(v, sid, owner):
    row = v.data["rows"][sid]
    require(v.data["phase"] == "active" and rights(sid, row).effective(now()) and row["owner"] == owner)
    address = issue_address(sid)
    row["digest"] = address.binding.token_digest
    v.commit()
    return address.url(v.data["profile"]["service"]["subscription_origin"])


def resolve(d, token):
    require(d["phase"] == "active")
    digest = _token_digest(token)
    sid, row = next((k, x) for k, x in d["rows"].items() if secrets.compare_digest(x["digest"], digest))
    require(row["quota_known"] and (not row["limit"] or row["used"] < row["limit"]))
    evidence = tuple(PlacementEvidence(sid, x["rev"], Placement(**x["placement"]), x["until"])
                     for x in row["proof"].values())
    ready = preview_subscription(rights(sid, row), preview_new_setup(d["profile"]).topology,
                                 evidence, now_ms=now())
    require(ready.placements)
    return [row["proof"][p.route_id]["uri"] for p in ready.placements]


def plan(d, infra, scope):
    before = preview_new_setup(d["profile"])
    after = preview_new_setup(dict(d["profile"], infrastructure=infra))
    preview_replacement(before.topology, after.topology, affected_routes=frozenset(scope))
    policy(after, d["mapping"])
    old = {p.instance_id: p.api_url for p in before.panels}
    for panel in after.panels:
        pid = panel.instance_id
        require(pid not in d["retired"] and old.get(pid, panel.api_url) == panel.api_url)
    affected = sorted(s for s, r in d["rows"].items() if set(scope).intersection(r["routes"]))
    body = dict(instance=d["instance"], revision=d["revision"], scope=sorted(scope),
                affected=affected, infrastructure=infra)
    return dict(body, hash=sha256(canonical(body)).hexdigest())


def apply(v, proposal, isolated, tokens, discover):
    d = deepcopy(v.data)
    require(d["phase"] in ("active", "recovery"))
    infra, scope = proposal["infrastructure"], proposal["scope"]
    require(proposal == plan(d, infra, scope), "STALE_PLAN")
    require(isolated == proposal["hash"], "ISOLATION_CONFIRMATION_REQUIRED")
    require(all(x["state"] == "verified" or x["sid"] not in proposal["affected"]
                for x in d["operations"].values()), "UNCERTAIN_WRITE")
    prev = preview_new_setup(d["profile"])
    d["profile"]["infrastructure"] = infra
    new = preview_new_setup(d["profile"])
    retired = {p.instance_id for p in prev.panels} - {p.instance_id for p in new.panels}
    d["retired"].extend(sorted(retired))
    for pid in retired:
        del d["credentials"][f"panel.{pid}.api_token"]
    missing = set(new.secret_slots) - {"backup.encryption_key"} - d["credentials"].keys()
    if d["backend"] == "xui-local":
        missing.discard("telegram.bot_token")
    require(set(tokens) == missing)
    d["credentials"].update(tokens)
    for sid in proposal["affected"]:
        row = d["rows"][sid]
        for r in scope:
            row["proof"].pop(r, None)
        if row["limit"]:
            row.update(quota_known=False, proof={})
    d["revision"] += 1
    d["history"].append(dict(plan=proposal, at=now(), previous=v.data["profile"]["infrastructure"]))
    validate(d)
    discover(d)
    v.data = d
    v.commit()


def confirm_usage(v, sid, used, reference):
    row = v.data["rows"][sid]
    require(row["limit"] and not row["quota_known"])
    integer(used, row["used"], row["limit"])
    v.data["history"].append(dict(sid=sid, usage=used, evidence=identifier(reference), at=now()))
    row.update(used=used, quota_known=True)
    v.commit()
