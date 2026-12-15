"""Restore only an explicitly archived, verified expired VPN4US entitlement.

The automatic expiry archive producer is deliberately separate. A missing
panel client, an admin deletion, or an imported row never authorizes creation.
"""
import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from urllib.parse import quote

from admin_key_removal import target, configured_servers, absent_on_panel, verify_memberships
from subscription_renewal import renewal_lock, DAY_MS, client_state
from admin_key_edit import assert_supported
from archive_hwid_policy import restored_limit
from inbound_policy import select_for_restore, dynamic_enabled, select_for_server, NoVisibleRoutes, RenewalDeferred


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS expired_key_archives(
        subscription_id INTEGER PRIMARY KEY,
        telegram_id INTEGER NOT NULL, server_id INTEGER NOT NULL,
        original_end TEXT NOT NULL, client_json TEXT NOT NULL,
        inbound_ids_json TEXT NOT NULL, used_bytes INTEGER NOT NULL CHECK(used_bytes>=0),
        state TEXT NOT NULL CHECK(state IN ('archiving','archived','restoring','restored','review')),
        payment_id TEXT, target_end TEXT,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_expired_restore_payment
        ON expired_key_archives(payment_id) WHERE payment_id IS NOT NULL""")


def state(db, sid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='expired_key_archives'").fetchone():
        return None
    row=db.execute("SELECT state FROM expired_key_archives WHERE subscription_id=?",(sid,)).fetchone()
    return row[0] if row else None


def state_for(path,sid):
    with closing(sqlite3.connect(path)) as db:
        return state(db,sid)


def blocks_renewal(db,sid):
    return state(db,sid) in ("archiving","restoring","review")


def blocks_membership_sync(db,sid):
    return state(db,sid) in ("archiving","archived","restoring","review")


@contextmanager
def tx(path):
    with closing(sqlite3.connect(path,timeout=15)) as db,db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db


def paid_claim(db,payment_id,owner,tariff_id,days):
    row=db.execute("""SELECT p.telegram_id,p.tariff_id,p.amount_rub,p.status,p.origin,
            j.payment_state,j.vpn_state,j.refund_state,j.is_legacy,
            t.duration_days,lower(trim(t.name))
        FROM payments p JOIN payment_processing j USING(payment_id)
        JOIN checkout_terms t ON t.payment_id=p.payment_id AND t.tariff_id=p.tariff_id
            AND t.telegram_id=p.telegram_id WHERE p.payment_id=?""",(payment_id,)).fetchone()
    if (not row or tuple(row[:2])!=(owner,tariff_id) or row[2]<=0
        or tuple(row[3:9])!=("pending","native","verified","processing","none",0)
        or row[9]!=days or row[10]=="admin tariff"):
        raise ValueError("Verified paid renewal claim required")


# Supported archive snapshots carry a deliberately small, explicit set of
# client fields. Future archive producer must reject unsupported custom features.
FIELDS=("email","id","subId","enable","expiryTime","totalGB","limitIp",
        "flow","security","tgId","comment","group","reset","limitHwid")
OPTIONAL_FIELDS=("auth","password")


def client_options(raw):
    """Shared client options, independent of subscription provenance."""
    options={}
    for field in ("group",*OPTIONAL_FIELDS):
        value=raw.get(field)
        if value is None or value=="":
            continue
        if not isinstance(value,str):
            raise ValueError("Invalid client option")
        options[field]=value
    return options


def options_match(item,expected,*,inbound=False):
    """Older inbound records can omit the shared group; no conflicting value."""
    actual=client_options(item)
    wanted=client_options(expected)
    if inbound and "group" not in actual:
        wanted.pop("group",None)
    return actual==wanted


def snapshot_payload(key,archive,ids,expiry,*,enabled=False):
    client=json.loads(archive["client_json"])
    if not isinstance(client,dict) or set(client)-set(FIELDS)-set(OPTIONAL_FIELDS):
        raise ValueError("Unsupported archived client settings")
    required={"email","id","subId","enable","expiryTime","totalGB","limitIp",
              "flow","security","tgId","comment","group","reset","limitHwid"}
    if not required<=set(client):
        raise ValueError("Incomplete archived client settings")
    uid=str(uuid.UUID(key["xui_client_uid"]))
    if (client["email"]!=key["xui_email"] or str(uuid.UUID(client["id"]))!=uid
            or not key["xui_subid"] or client["subId"]!=key["xui_subid"]
            or client["enable"] is not enabled
            or tuple(json.loads(archive["inbound_ids_json"]))!=ids):
        raise ValueError("Archived identity or membership mismatch")
    old_ms=expiry
    if type(client["expiryTime"]) is not int or old_ms<0 or (not enabled and old_ms==0) or abs(client["expiryTime"]-old_ms)>1:
        raise ValueError("Archived expiry mismatch")
    for field in ("totalGB","limitIp","reset","limitHwid"):
        if type(client[field]) is not int or client[field]<0:
            raise ValueError("Archived limits invalid")
    if client["reset"]!=0 or (enabled and client["limitHwid"]!=0):
        raise ValueError("Custom quota or active HWID recovery requires review")
    client_options(client)
    for field in ("flow","security","comment"):
        if not isinstance(client[field],str):
            raise ValueError("Archived settings invalid")
    if client["totalGB"] and archive["used_bytes"]>=client["totalGB"]:
        raise ValueError("Archived traffic quota depleted")
    return client


def archive_facts(db,sid,owner,now):
    from refund_access import blocks_renewal as refund_blocks
    from auto_renewal import pending
    key,ids=target(db,sid,owner)
    archive=db.execute("SELECT * FROM expired_key_archives WHERE subscription_id=?",(sid,)).fetchone()
    if (not archive or archive["state"]!="archived" or archive["payment_id"] is not None
            or archive["telegram_id"]!=owner or archive["server_id"]!=key["server_id"]
            or archive["original_end"]!=key["end_date"] or not key["end_date"]
            or key["is_active"]!=1 or refund_blocks(db,sid) or pending(db,sid)
            or not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone()):
        raise ValueError("Archived entitlement unavailable")
    from subscription_expiry_evidence import require_reference
    expiry=require_reference(db,sid,key["end_date"])
    if expiry>now:
        raise ValueError("Subscription has not expired")
    # No duplicate local identity anywhere, even inactive historical rows.
    if db.execute("""SELECT 1 FROM subscriptions WHERE id<>? AND
            (xui_email=? OR xui_client_uid=? OR xui_subid=?) LIMIT 1""",
            (sid,key["xui_email"],key["xui_client_uid"],key["xui_subid"])).fetchone():
        raise ValueError("Duplicate local identity")
    client=snapshot_payload(key,archive,ids,expiry)
    return key,ids,dict(archive),client,configured_servers(db)


def load(db,sid,owner,payment_id,tariff_id,days,now):
    facts=archive_facts(db,sid,owner,now)
    paid_claim(db,payment_id,owner,tariff_id,days)
    return facts


def verify_restored(api,key,ids,expected,used_bytes):
    client,actual,used=client_state(api,key["xui_email"],key["xui_client_uid"],key["xui_subid"])
    if actual!=ids or type(used) is not int or used<used_bytes:
        raise ValueError("Restored memberships or retained traffic unconfirmed")
    if expected["totalGB"] and used>=expected["totalGB"]:
        raise ValueError("Restored traffic quota depleted")
    for field in ("expiryTime","totalGB","limitIp","enable","subId","flow","security","tgId","comment","group","reset","limitHwid"):
        if client.get(field)!=expected[field] or type(client.get(field)) is not type(expected[field]):
            raise ValueError("Restored settings differ")
    if not options_match(client,expected):
        raise ValueError("Restored client options differ")
    rows=api.get_inbounds(use_cache=False)
    verify_memberships(rows,key,ids)
    for row in rows:
        if row["id"] not in ids:
            continue
        settings=row["settings"]
        if isinstance(settings,str):
            settings=json.loads(settings)
        item=next(c for c in settings["clients"] if c.get("email")==key["xui_email"])
        for field in ("expiryTime","totalGB","limitIp","enable","flow"):
            actual=item.get(field,"") if field=="flow" else item.get(field)
            if actual!=expected[field] or type(actual) is not type(expected[field]):
                raise ValueError("Restored inbound settings differ")
        if not options_match(item,expected,inbound=True):
            raise ValueError("Restored inbound options differ")


def restore(path,sid,owner,payment_id,tariff_id,days,api_factory,*,clock=None):
    if type(days) is not int or not 1<=days<=36500 or not isinstance(payment_id,str) or not payment_id:
        raise ValueError("Invalid renewal request")
    now=(clock or (lambda:time.time_ns()//1000000))()
    with renewal_lock(path,sid):
        from subscription_renewal import paid_limits,store_paid_limits
        with tx(path) as db:
            key,ids,archive,client,servers=load(db,sid,owner,payment_id,tariff_id,days,now)
            from marketing_checkout import verify_renewal_target
            verify_renewal_target(db,payment_id,owner,sid)
            paid=paid_limits(db,payment_id,owner,tariff_id,days)
            hwid=restored_limit(db,key,tariff_id,client['limitHwid'],payment_id=payment_id)
            if paid[2] and archive["used_bytes"]>=paid[2]:
                raise ValueError("Purchased traffic cap depleted")
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            assert_supported(api)
            # Archived identity and saved limits are still validated against the
            # original membership. The destination comes from the live catalog.
            dynamic=dynamic_enabled()
            try:
                if dynamic:
                    from panel_transport import inbound_snapshot
                    rows=inbound_snapshot(api._request("GET","/panel/api/inbounds/list",retries=1),require_success=True)
                    if rows is None:
                        raise ValueError("Panel inventory unverified")
                    destination=tuple(sorted(select_for_server(path,key["server_id"],rows)))
                else:
                    destination=ids
            except NoVisibleRoutes as exc:
                raise RenewalDeferred("No visible routes before archive renewal") from exc
            # All configured panels must be readable, including inactive ones.
            if not any((i,u,t,a)==(key["server_id"],key["url"],key["api_token"],1) for i,u,t,a in servers):
                raise ValueError("Server configuration changed")
            for server_id,url,token,_ in servers:
                if not url or not token:
                    raise ValueError("Panel unavailable")
                if server_id==key["server_id"]:
                    absent_on_panel(api,key,destination)
                else:
                    other=api_factory(url=url,api_token=token)
                    try:
                        absent_on_panel(other,key,())
                    finally:
                        other.session.close()
            if dynamic:
                if tuple(sorted(select_for_server(path,key["server_id"],api.get_inbounds(use_cache=False))))!=destination:
                    raise ValueError("Live inbound catalog changed")
            elif tuple(sorted(select_for_restore(path,key["server_id"],api.get_inbounds(use_cache=False),ids)))!=ids:
                raise ValueError("Inbound policy changed; restore requires review")
            expiry_ms=now+days*DAY_MS
            from subscription_expiry_evidence import next_end,record
            end=next_end(key["end_date"],client["expiryTime"],expiry_ms)
            client.update(expiryTime=expiry_ms,enable=True,totalGB=paid[2],limitIp=paid[1],limitHwid=hwid)
            with tx(path) as db:
                current=load(db,sid,owner,payment_id,tariff_id,days,now)
                if (current[:3]!=(key,ids,archive) or current[4]!=servers
                        or paid_limits(db,payment_id,owner,tariff_id,days)!=paid
                        or restored_limit(db,key,tariff_id,current[3]['limitHwid'],payment_id=payment_id)!=hwid):
                    raise ValueError("Archive or server changed")
                from missing_key_restore import invalidate
                invalidate(db,sid)
                changed=db.execute("""UPDATE expired_key_archives SET state='restoring',payment_id=?,target_end=?,
                    updated_at=CURRENT_TIMESTAMP WHERE subscription_id=? AND state='archived' AND payment_id IS NULL""",
                    (payment_id,end.isoformat(),sid))
                if changed.rowcount!=1:
                    raise ValueError("Restore already claimed")
            try:
                if dynamic:
                    absent_on_panel(api,key,destination)
                    if tuple(sorted(select_for_server(path,key["server_id"],api.get_inbounds(use_cache=False))))!=destination:
                        raise ValueError("Live inbound catalog changed before write")
                reply=api._request("POST","/panel/api/clients/add",{"client":client,"inboundIds":list(destination)},retries=1)
                if not isinstance(reply,dict) or reply.get("success") is not True:
                    raise ValueError("Restore outcome unconfirmed")
                verify_restored(api,key,destination,client,archive["used_bytes"])
                if dynamic and tuple(sorted(select_for_server(path,key["server_id"],api.get_inbounds(use_cache=False))))!=destination:
                    raise ValueError("Live inbound catalog changed during restore")
                with tx(path) as db:
                    from admin_key_removal import blocked as removed
                    from admin_key_edit import blocked as edited
                    from refund_access import access_refund_hold
                    if (target(db,sid,owner)!=(key,ids) or configured_servers(db)!=servers
                        or removed(db,sid) or edited(db,sid)
                        or not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone()
                        or access_refund_hold(db,sid)):
                        raise ValueError("Entitlement changed during restore")
                    if paid_limits(db,payment_id,owner,tariff_id,days)!=paid:
                        raise ValueError("Paid terms changed during restore")
                    if db.execute("""UPDATE subscriptions SET end_date=?,tariff_id=?
                        WHERE id=? AND telegram_id=? AND end_date=? AND is_active=1""",
                        (end.isoformat(),tariff_id,sid,owner,key["end_date"])).rowcount!=1:
                        raise ValueError("Subscription update not confirmed")
                    if destination!=ids:
                        db.execute("DELETE FROM subscription_inbound_memberships WHERE subscription_id=? AND server_id=?",
                                   (sid,key["server_id"]))
                        db.executemany("INSERT INTO subscription_inbound_memberships(subscription_id,server_id,inbound_id) VALUES(?,?,?)",
                                       [(sid,key["server_id"],i) for i in destination])
                    from tariff_visibility import disable_special_auto_renew
                    disable_special_auto_renew(db,sid,tariff_id)
                    store_paid_limits(db,sid,paid,days)
                    record(db,sid,end.isoformat(),expiry_ms,"restore")
                    if db.execute("""UPDATE expired_key_archives SET state='restored',updated_at=CURRENT_TIMESTAMP
                        WHERE subscription_id=? AND state='restoring' AND payment_id=?""",(sid,payment_id)).rowcount!=1:
                        raise ValueError("Restore journal changed")
                return end
            except Exception:
                with tx(path) as db:
                    db.execute("""UPDATE expired_key_archives SET state='review',updated_at=CURRENT_TIMESTAMP
                        WHERE subscription_id=? AND state='restoring' AND payment_id=?""",(sid,payment_id))
                raise
        finally:
            api.session.close()
