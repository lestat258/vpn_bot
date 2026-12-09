"""Identity-preserving parameter edits, restricted to confirmed 3x-ui 3.12.0.

A pending journal entry is durable before POST. Never replay a possibly
applied operation. Only exact, verified VPN4US-owned active clients qualify.
"""
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from urllib.parse import quote

from admin_key_removal import removal_target, removal_pending, verify_memberships
from subscription_renewal import renewal_lock, client_state
from manual_key_terms import parse_term, require_schema
from vpn_creation_guard import gb_to_bytes
from subscription_expiry_evidence import matches,compatible,record


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS admin_key_edits(
        id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
        telegram_id INTEGER NOT NULL, server_id INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, requested_end TEXT NOT NULL,
        requested_expiry_ms INTEGER NOT NULL, requested_traffic_gb REAL NOT NULL,
        requested_ip_limit INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('applying','done','review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_admin_key_edits_pending
        ON admin_key_edits(subscription_id) WHERE state IN ('applying','review')""")


def blocked(db, sid):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_key_edits'").fetchone()
        and db.execute("SELECT 1 FROM admin_key_edits WHERE subscription_id=? AND state IN ('applying','review')",
                       (sid,)).fetchone())


@contextmanager
def tx(path):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db


def eligible(db, sid, owner):
    require_schema(db)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_key_edits'").fetchone():
        raise ValueError("Edit schema missing")
    key, ids = removal_target(db, sid, owner)
    if not ids or not db.execute(
        "SELECT 1 FROM users WHERE telegram_id=?", (owner,)).fetchone():
        raise ValueError("Owner or membership missing")
    from expired_key_restore import state
    if state(db,sid)=="archived":
        raise ValueError("Archived key must be restored before editing")
    from refund_access import blocks_renewal
    if blocks_renewal(db,sid):
        raise ValueError("Key operation requires reconciliation")
    removal_pending(db, key)
    return key, ids


def assert_supported(api):
    reply = api._request("GET", "/panel/api/server/status", retries=1)
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise ValueError("Panel version unconfirmed")
    obj = reply.get("obj")
    if not isinstance(obj, dict) or obj.get("panelVersion") not in ("3.12.0", "v3.12.0"):
        raise ValueError("Panel version does not support verified partial update")


def local_expiry(key):
    from subscription_expiry_evidence import candidates
    values=candidates(key["end_date"])
    if len(values)!=1:
        raise ValueError("Expiry timezone requires evidence")
    return values[0]


def verified_state(api, key, ids, *, allow_disabled=False):
    client, actual, used = client_state(api, key["xui_email"], key["xui_client_uid"], key["xui_subid"])
    if actual != ids or (client["enable"] is not True and not allow_disabled):
        raise ValueError("Client unavailable or membership mismatch")
    if type(client.get("limitIp")) is not int or client["limitIp"] < 0:
        raise ValueError("IP limit unconfirmed")
    if type(used) is not int or used < 0:
        raise ValueError("Traffic usage unconfirmed")
    rows = api.get_inbounds(use_cache=False)
    verify_memberships(rows, key, ids)
    # Verify the exact fields on every selected inbound, not only the global record.
    from expired_key_restore import options_match
    for row in rows:
        if row["id"] not in ids:
            continue
        settings = row["settings"]
        if isinstance(settings, str):
            settings = json.loads(settings)
        item = next(c for c in settings["clients"] if c.get("email") == key["xui_email"])
        for field in ("expiryTime", "totalGB", "limitIp", "enable"):
            if type(item.get(field)) is not type(client[field]) or item[field] != client[field]:
                raise ValueError("Inbound terms disagree with client record")
        if not options_match(item,client,inbound=True):
            raise ValueError("Inbound client options disagree with client record")
    return client, used


def fingerprint(key, ids, client):
    return hashlib.sha256(json.dumps([key, ids, client], sort_keys=True,
                                     separators=(",", ":"), default=str).encode()).hexdigest()


def read(path, sid, owner, api_factory):
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        key, ids = eligible(db, sid, owner)
    api = api_factory(url=key["url"], api_token=key["api_token"])
    try:
        assert_supported(api)
        client, used = verified_state(api, key, ids, allow_disabled=True)
        with closing(sqlite3.connect(path,timeout=15)) as db:
            if not matches(db,sid,key["end_date"],client["expiryTime"],allow_legacy=True):
                raise ValueError("Local expiry differs from panel")
        return {"subscription_id": sid, "owner": owner, "email": key["xui_email"],
                "fingerprint": fingerprint(key, ids, client),
                "end": key["end_date"], "expiry_ms":client["expiryTime"],
                "traffic_gb": client["totalGB"]/(1024**3),
                "ip_limit": client["limitIp"], "used_bytes": used}
    finally:
        api.session.close()


def prepare(snapshot, days, traffic, ip, *, now=None):
    """/skip keeps actual current value, including exact expiry timestamp."""
    now = now or datetime.now()
    expiry = snapshot["end"]
    issued_days = None
    if days != "/skip":
        issued_days = parse_term(days, None, "days")
        expiry = "" if issued_days == 0 else (now + timedelta(days=issued_days)).isoformat()
    end_ms = snapshot["expiry_ms"] if days=="/skip" else (0 if expiry=="" else int(datetime.fromisoformat(expiry).timestamp()*1000))
    if not compatible(expiry,end_ms):
        raise ValueError("Expiry timezone unsupported")
    traffic = parse_term(traffic, snapshot["traffic_gb"], "traffic")
    ip = parse_term(ip, snapshot["ip_limit"], "ip")
    total_bytes = gb_to_bytes(traffic)
    if total_bytes and total_bytes <= snapshot["used_bytes"]:
        raise ValueError("Traffic cap must exceed consumed traffic")
    return {"snapshot": snapshot, "end": expiry, "expiry_ms": end_ms,
            "traffic_gb": traffic, "ip_limit": ip, "issued_days": issued_days}


def apply(path, plan, api_factory):
    snap = plan["snapshot"]
    sid, owner = snap["subscription_id"], snap["owner"]
    with renewal_lock(path, sid):
        with closing(sqlite3.connect(path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            key, ids = eligible(db, sid, owner)
        api = api_factory(url=key["url"], api_token=key["api_token"])
        try:
            assert_supported(api)
            before, used = verified_state(api, key, ids, allow_disabled=True)
            with closing(sqlite3.connect(path,timeout=15)) as db:
                if (fingerprint(key,ids,before)!=snap["fingerprint"]
                    or before["expiryTime"]!=snap["expiry_ms"]
                    or not matches(db,sid,key["end_date"],before["expiryTime"],allow_legacy=True)):
                    raise ValueError("Preview stale; no panel changes")
            if not compatible(plan["end"],plan["expiry_ms"]):
                raise ValueError("Requested expiry inconsistent")
            total = gb_to_bytes(plan["traffic_gb"])
            if total and total <= used:
                raise ValueError("Traffic cap no longer exceeds usage")
            changes = {"expiryTime": plan["expiry_ms"], "totalGB": total, "limitIp": plan["ip_limit"]}
            if all(before[field] == value for field, value in changes.items()):
                return "unchanged"
            # Capture before write; pending marker blocks renewal, removal and repeat edits.
            with tx(path) as db:
                if eligible(db, sid, owner) != (key, ids):
                    raise ValueError("Key changed before write")
                operation = db.execute("""INSERT INTO admin_key_edits
                    (subscription_id,telegram_id,server_id,fingerprint,requested_end,
                    requested_expiry_ms,requested_traffic_gb,requested_ip_limit,state)
                    VALUES(?,?,?,?,?,?,?,?,'applying')""",
                    (sid, owner, key["server_id"], snap["fingerprint"], plan["end"],
                     plan["expiry_ms"], plan["traffic_gb"], plan["ip_limit"])).lastrowid
            try:
                endpoint = ("/panel/api/clients/update/"+quote(key["xui_email"],safe="")
                            +"?inboundIds="+",".join(map(str,ids)))
                reply = api._request("POST", endpoint, changes, retries=1)
                if not isinstance(reply,dict) or reply.get("success") is not True:
                    raise ValueError("Panel write not confirmed")
                after, after_used = verified_state(api, key, ids, allow_disabled=True)
                if any(after.get(field) != value for field,value in changes.items()) or after_used < used:
                    raise ValueError("Updated terms or traffic not confirmed")
                # Other client fields must remain unchanged, except panel-generated timestamps.
                ignored = set(changes) | {"updatedAt","updated_at"}
                if ({k:v for k,v in before.items() if k not in ignored}
                    != {k:v for k,v in after.items() if k not in ignored}):
                    raise ValueError("Unexpected change to client identity or settings")
                with tx(path) as db:
                    if removal_target(db,sid,owner)!=(key,ids):
                        raise ValueError("Local key changed during update")
                    if not db.execute("SELECT 1 FROM users WHERE telegram_id=?",(owner,)).fetchone():
                        raise ValueError("Recipient changed during update")
                    if db.execute("""UPDATE subscriptions SET end_date=?, auto_renew=CASE
                        WHEN ?='' THEN 0 ELSE auto_renew END WHERE id=? AND telegram_id=?""",
                        (plan["end"],plan["end"],sid,owner)).rowcount != 1:
                        raise ValueError("Local update not confirmed")
                    record(db,sid,plan["end"],plan["expiry_ms"],"admin_edit")
                    db.execute("""INSERT INTO manual_subscription_terms
                        (subscription_id,traffic_gb,ip_limit,issued_days) VALUES(?,?,?,?)
                        ON CONFLICT(subscription_id) DO UPDATE SET traffic_gb=excluded.traffic_gb,
                        ip_limit=excluded.ip_limit""",
                        (sid,plan["traffic_gb"],plan["ip_limit"],plan["issued_days"] or 0))
                    if db.execute("""UPDATE admin_key_edits SET state='done',updated_at=CURRENT_TIMESTAMP
                        WHERE id=? AND state='applying'""",(operation,)).rowcount!=1:
                        raise ValueError("Edit journal changed")
                return "done"
            except Exception:
                with tx(path) as db:
                    db.execute("""UPDATE admin_key_edits SET state='review',updated_at=CURRENT_TIMESTAMP
                        WHERE id=? AND state='applying'""",(operation,))
                return "review"
        finally:
            api.session.close()
