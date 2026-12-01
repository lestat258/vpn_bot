"""Operator-only removal of a verified VPN4US-owned key. Never delete ledger history."""
import json
import logging
import sqlite3
from contextlib import closing,contextmanager
from urllib.parse import quote
from subscription_renewal import renewal_lock,client_state

LOG=logging.getLogger(__name__)

def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_key_removals'").fetchone())

def blocked(db,sid):
    return exists(db) and bool(db.execute("SELECT 1 FROM admin_key_removals WHERE subscription_id=?",(sid,)).fetchone())

def status(path,sid):
    with closing(sqlite3.connect(path,timeout=10)) as db:
        if not exists(db):return None
        row=db.execute("SELECT state FROM admin_key_removals WHERE subscription_id=?",(sid,)).fetchone()
        return row[0] if row else None

@contextmanager
def tx(path):
    with closing(sqlite3.connect(path,timeout=15)) as db,db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db

def target(db,sid,owner):
    row=db.execute("""SELECT s.id,s.telegram_id,s.server_id,s.xui_email,s.xui_client_uid,s.xui_subid,
            s.end_date,s.tariff_id,s.is_active,s.auto_renew,v.url,v.api_token
        FROM subscriptions s JOIN servers v ON v.id=s.server_id
        JOIN vpn4us_issue_journal j ON j.subscription_id=s.id AND j.state='verified'
            AND j.telegram_id=s.telegram_id AND j.server_id=s.server_id AND j.email=s.xui_email
            AND j.client_uuid=s.xui_client_uid AND j.subid=s.xui_subid
        WHERE s.id=? AND s.telegram_id=? AND s.managed_by_vpn4us=1 AND v.is_active=1""",(sid,owner)).fetchone()
    if not row or not all(row[k] for k in ("xui_email","xui_client_uid","xui_subid","url","api_token")):
        raise ValueError("Ownership not verified")
    memberships=tuple((r[0],r[1]) for r in db.execute(
        "SELECT server_id,inbound_id FROM subscription_inbound_memberships WHERE subscription_id=? ORDER BY server_id,inbound_id",(sid,)))
    if not memberships or any(server!=row["server_id"] or type(i) is not int or i<=0 for server,i in memberships):
        raise ValueError("Invalid memberships")
    ids=tuple(i for _,i in memberships)
    if len(set(ids))!=len(ids):
        raise ValueError("Duplicate memberships")
    return dict(row),ids

def pending(db,key):
    from auto_renewal import open_payment,pending as auto_pending
    from referral_redemption import pending as bonus_pending
    from refund_access import blocks_renewal
    if (open_payment(db,key["telegram_id"]) or auto_pending(db,key["id"]) or bonus_pending(db,key["id"])
            or blocks_renewal(db,key["id"])):
        raise ValueError("Pending payment or entitlement")

def preview(path,sid,owner):
    with closing(sqlite3.connect(path,timeout=10)) as db:
        db.row_factory=sqlite3.Row
        key,ids=target(db,sid,owner)
        pending(db,key)
        return key,ids

def verify_memberships(rows,key,ids,*,absent=False):
    """Check all clients across the exact panel; reject reuse of any identity."""
    if not isinstance(rows,list) or not rows:
        raise ValueError("Panel inventory unavailable")
    seen=set()
    found=[]
    for row in rows:
        if not isinstance(row,dict):raise ValueError("Invalid inbound inventory")
        iid=row["id"]
        if type(iid) is not int or iid<=0 or iid in seen:
            raise ValueError("Invalid inbound inventory")
        seen.add(iid)
        if iid in ids and row.get("protocol")!="vless":raise ValueError("Unexpected inbound protocol")
        settings=row["settings"]
        if isinstance(settings,str):settings=json.loads(settings)
        if not isinstance(settings,dict):raise ValueError("Invalid settings")
        clients=settings["clients"]
        if not isinstance(clients,list):raise ValueError("Invalid clients")
        for c in clients:
            if not isinstance(c,dict):raise ValueError("Invalid client")
            match=(c.get("email")==key["xui_email"],key["xui_client_uid"] in (c.get("id"),c.get("uuid")),c.get("subId")==key["xui_subid"])
            if any(match):
                if absent or not all(match) or iid not in ids or row.get("protocol")!="vless" or any(c.get(field) not in (None,"",key["xui_client_uid"]) for field in ("id","uuid")):
                    raise ValueError("Unexpected client identity or membership")
                found.append(iid)
    if not set(ids)<=seen or (not absent and tuple(sorted(found))!=ids):
        raise ValueError("Membership not confirmed")

def ensure_removal_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS admin_key_removals(
        subscription_id INTEGER PRIMARY KEY,telegram_id INTEGER NOT NULL,server_id INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('applying','done','review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    if "method" not in {r[1] for r in db.execute("PRAGMA table_info(admin_key_removals)")}:
        db.execute("ALTER TABLE admin_key_removals ADD COLUMN method TEXT NOT NULL DEFAULT 'remote' CHECK(method IN ('remote','local_absent'))")


def configured_servers(db):
    return tuple(tuple(r) for r in db.execute("SELECT id,url,api_token,is_active FROM servers ORDER BY id"))


def absent_on_panel(api,key,ids):
    # A transport error or unparseable response is NOT a missing client.
    reply=api._request("GET","/panel/api/clients/get/"+quote(key["xui_email"],safe=""))
    if not isinstance(reply,dict) or reply.get("success") is not False or reply.get("obj") is not None:
        raise ValueError("Client absence not confirmed")
    rows=api.get_inbounds(use_cache=False)
    verify_memberships(rows,key,ids,absent=True)
    for iid in ids:
        row=api.get_inbound(iid)
        verify_memberships([row],key,(iid,),absent=True)
    # A fresh full snapshot must agree; a disappearing inbound is ambiguous.
    after=api.get_inbounds(use_cache=False)
    verify_memberships(after,key,ids,absent=True)
    if {r["id"] for r in rows}!={r["id"] for r in after}:
        raise ValueError("Panel inventory changed")


def close_absent(path,sid,owner,expected,api,api_factory):
    key,ids=expected
    with tx(path) as db:
        if blocked(db,sid):return "held"
        if target(db,sid,owner)!=expected:raise ValueError("Confirmation stale")
        pending(db,key)
        servers=configured_servers(db)
    # All configured panels, even inactive ones, must be readable before
    # closing a missing key. Never send a POST on this path.
    if not any((i,url,token,active)==(key["server_id"],key["url"],key["api_token"],1) for i,url,token,active in servers):
        raise ValueError("Server configuration changed")
    for server_id,url,token,_ in servers:
        if not url or not token:raise ValueError("Panel inventory unavailable")
        if server_id==key["server_id"]:
            absent_on_panel(api,key,ids)
        else:
            other=api_factory(url=url,api_token=token)
            try:
                absent_on_panel(other,key,())
            finally:
                other.session.close()
    with tx(path) as db:
        if blocked(db,sid):return "held"
        if target(db,sid,owner)!=expected or configured_servers(db)!=servers:
            raise ValueError("Confirmation stale")
        pending(db,key)
        ensure_removal_schema(db)
        db.execute("""INSERT INTO admin_key_removals(subscription_id,telegram_id,server_id,state,method)
            VALUES(?,?,?,'done','local_absent')""",(sid,owner,key["server_id"]))
        changed=db.execute("UPDATE subscriptions SET is_active=0,auto_renew=0 WHERE id=? AND telegram_id=?",(sid,owner))
        if changed.rowcount!=1:raise ValueError("Local key changed during removal")
    LOG.info("Subscription %s closed locally: client absent from configured panels",sid)
    return "absent"


def remove(path,sid,owner,expected,api_factory):
    with renewal_lock(path,sid):
        with tx(path) as db:
            if blocked(db,sid):return "held"
            key,ids=target(db,sid,owner)
            if (key,ids)!=expected:raise ValueError("Confirmation stale")
            pending(db,key)
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            _,actual,_=client_state(api,key["xui_email"],key["xui_client_uid"],key["xui_subid"])
        except ValueError as exc:
            if str(exc)!="Cannot read client":raise
            return close_absent(path,sid,owner,expected,api,api_factory)
        if actual!=ids:raise ValueError("Panel client memberships differ")
        verify_memberships(api.get_inbounds(use_cache=False),key,ids)
        with tx(path) as db:
            if target(db,sid,owner)!=(key,ids):raise ValueError("Key changed before removal")
            pending(db,key)
            ensure_removal_schema(db)
            db.execute("INSERT INTO admin_key_removals(subscription_id,telegram_id,server_id,state) VALUES(?,?,?,'applying')",(sid,owner,key["server_id"]))
            db.execute("UPDATE subscriptions SET is_active=0,auto_renew=0 WHERE id=? AND telegram_id=?",(sid,owner))
        try:
            # One request only. No fallback that rewrites an entire inbound.
            try:
                api._request("POST","/panel/api/clients/del/"+quote(key["xui_email"],safe=""),retries=1)
            except Exception:
                LOG.warning("Removal response unavailable; verifying panel inventory")
            verify_memberships(api.get_inbounds(use_cache=False),key,ids,absent=True)
            with tx(path) as db:
                current,actual=target(db,sid,owner)
                if (current,actual)!=({**key,"is_active":0,"auto_renew":0},ids):
                    raise ValueError("Local key changed during removal")
                changed=db.execute("UPDATE admin_key_removals SET state='done',updated_at=CURRENT_TIMESTAMP WHERE subscription_id=? AND state='applying'",(sid,))
                if changed.rowcount!=1:raise ValueError("Removal state changed")
            return "done"
        except Exception as exc:
            with tx(path) as db:
                db.execute("UPDATE admin_key_removals SET state='review',updated_at=CURRENT_TIMESTAMP WHERE subscription_id=? AND state='applying'",(sid,))
            LOG.warning("Key removal requires reconciliation: %s",type(exc).__name__)
            return "review"
