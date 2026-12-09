"""Operator-only recovery of an active, previously verified client.

Store supported settings while the client exists. Never invent credentials,
infer an old time zone, or recreate a deliberately removed/archived key.
"""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing

from admin_key_removal import target,configured_servers,absent_on_panel
from admin_key_edit import assert_supported
from expired_key_archive import read_snapshot
from expired_key_restore import snapshot_payload,verify_restored
from inbound_policy import select_for_restore, dynamic_enabled, select_for_server
from subscription_expiry_evidence import require_reference
from subscription_renewal import renewal_lock


def table(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS active_key_snapshots(
        subscription_id INTEGER PRIMARY KEY, digest TEXT NOT NULL,
        client_json TEXT NOT NULL, inbound_ids_json TEXT NOT NULL,
        used_bytes INTEGER NOT NULL CHECK(used_bytes>=0),
        captured_ms INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS missing_key_restores(
        id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('applying','done','review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_missing_key_restore_pending
        ON missing_key_restores(subscription_id) WHERE state IN ('applying','review')""")


def blocked(db,sid):
    return table(db,"missing_key_restores") and bool(db.execute(
        "SELECT 1 FROM missing_key_restores WHERE subscription_id=? AND state IN ('applying','review')",(sid,)).fetchone())


def activated():
    return os.environ.get("VPN4US_MISSING_RESTORE_ACTIVATED")=="1"


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str).encode()).hexdigest()


def binding(db,key,ids,limits,expiry):
    # Include the original subscription URL, but never expose it in previews.
    link=db.execute("SELECT sub_url FROM subscriptions WHERE id=?",(key["id"],)).fetchone()[0]
    if not isinstance(link,str) or not link.startswith("https://"):
        raise ValueError("Original subscription URL unavailable")
    return digest([key,ids,limits,expiry,link])


def invalidate(db,sid):
    if table(db,"active_key_snapshots"):
        db.execute("DELETE FROM active_key_snapshots WHERE subscription_id=?",(sid,))


def read_backup(path,api,key,ids,limits,previous,expiry,now):
    """Perform remote reads outside the SQLite write transaction."""
    if expiry is None or (expiry!=0 and expiry<=now):
        return None
    try:
        assert_supported(api)
        def validate_catalog(rows):
            if tuple(sorted(select_for_restore(path,key["server_id"],rows,ids)))!=ids:
                raise ValueError("Inbound policy changed")
        # Use the same fresh, validated inbound catalog for the backup's
        # policy check. No remote write is authorized by this snapshot.
        return read_snapshot(api,key,ids,limits,previous,expiry,enabled=True,
                             validate_catalog=validate_catalog)
    except Exception:
        return None


def store_backup(db,key,ids,limits,expiry,now,saved):
    if not table(db,"active_key_snapshots"):
        return False
    if saved is None:
        invalidate(db,key["id"])
        return False
    try:
        bound=binding(db,key,ids,limits,expiry)
    except ValueError:
        invalidate(db,key["id"])
        return False
    db.execute("""INSERT INTO active_key_snapshots(subscription_id,digest,client_json,inbound_ids_json,used_bytes,captured_ms)
        VALUES(?,?,?,?,?,?) ON CONFLICT(subscription_id) DO UPDATE SET digest=excluded.digest,
        client_json=excluded.client_json,inbound_ids_json=excluded.inbound_ids_json,
        used_bytes=excluded.used_bytes,captured_ms=excluded.captured_ms""",
        (key["id"],bound,saved["client_json"],saved["inbound_ids_json"],saved["used_bytes"],now))
    return True


def capture(db,path,api,key,ids,limits,previous,expiry,now):
    return store_backup(db,key,ids,limits,expiry,now,read_backup(path,api,key,ids,limits,previous,expiry,now))


def facts(db,sid,owner,now):
    from lifecycle_sync import eligible
    key,ids,limits,previous=eligible(db,sid,owner,historical=True)
    expiry=require_reference(db,sid,key["end_date"])
    if expiry and expiry<=now:
        raise ValueError("Expired client must be renewed, not recovered")
    saved=db.execute("SELECT * FROM active_key_snapshots WHERE subscription_id=?",(sid,)).fetchone() if table(db,"active_key_snapshots") else None
    if not saved or saved["digest"]!=binding(db,key,ids,limits,expiry):
        raise ValueError("No current verified backup")
    if previous is None or not isinstance(previous,(int,float)) or previous<0 or saved["used_bytes"]+1<round(previous*1024**3):
        raise ValueError("Traffic history incomplete")
    client=snapshot_payload(key,saved,ids,expiry,enabled=True)
    if (client["totalGB"],client["limitIp"])!=limits:
        raise ValueError("Backup limits differ")
    return key,ids,limits,previous,expiry,dict(saved),client,configured_servers(db)


def absent_everywhere(api,key,ids,servers,api_factory):
    for server_id,url,token,_ in servers:
        if not url or not token:
            raise ValueError("Panel unavailable")
        if server_id==key["server_id"]:
            absent_on_panel(api,key,ids)
        else:
            other=api_factory(url=url,api_token=token)
            try:
                absent_on_panel(other,key,())
            finally:
                other.session.close()


def recover(path,sid,owner,api_factory,*,preview=False,expected_preview=None,clock=None):
    from lifecycle_sync import tx
    now=(clock or (lambda:time.time_ns()//1000000))()
    with renewal_lock(path,sid):
        with closing(sqlite3.connect(path,timeout=15)) as db:
            db.row_factory=sqlite3.Row
            original=facts(db,sid,owner,now)
        key,ids,limits,previous,expiry,saved,client,servers=original
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            assert_supported(api)
            dynamic=dynamic_enabled()
            if dynamic:
                # A verified native issue journal is required before relocating
                # a lost client. Historical attestation still binds original IDs.
                from admin_key_removal import target as native_target
                with closing(sqlite3.connect(path,timeout=10)) as db:
                    db.row_factory=sqlite3.Row
                    if native_target(db,sid,owner)!=(key,ids):
                        raise ValueError("Native identity not confirmed")
                destination=tuple(sorted(select_for_server(path,key["server_id"],api.get_inbounds(use_cache=False))))
            else:
                destination=ids
                if tuple(sorted(select_for_restore(path,key["server_id"],api.get_inbounds(use_cache=False),ids)))!=ids:
                    raise ValueError("Inbound policy changed")
            absent_everywhere(api,key,destination,servers,api_factory)
            receipt={"subscription_id":sid,"expiry_ms":expiry,"server_id":key["server_id"],
                     "inbounds":list(destination),"captured_ms":saved["captured_ms"],"used_bytes":saved["used_bytes"],
                     "fingerprint":digest([original,destination]) if dynamic else digest(original)}
            with tx(path) as db:
                if facts(db,sid,owner,now)!=original:
                    raise ValueError("Local state changed")
                if preview:
                    return receipt
                if expected_preview!=receipt:
                    raise ValueError("Confirmation stale")
                if not activated():
                    return "MISSING_RESTORE_DISABLED"
                op=db.execute("INSERT INTO missing_key_restores(subscription_id,state) VALUES(?,'applying')",(sid,)).lastrowid
            try:
                # The durable journal prevents concurrent renewal, removal,
                # archive or repair. Never issue another add after uncertainty.
                absent_everywhere(api,key,destination,servers,api_factory)
                if expiry and expiry<=(clock or (lambda:time.time_ns()//1000000))():
                    raise ValueError("Expiry crossed")
                current_routes=tuple(sorted(select_for_server(path,key["server_id"],api.get_inbounds(use_cache=False)))) if dynamic else tuple(sorted(select_for_restore(path,key["server_id"],api.get_inbounds(use_cache=False),ids)))
                if current_routes!=destination:
                    raise ValueError("Inbound policy changed")
                with tx(path) as db:
                    from refund_access import access_refund_hold
                    from auto_renewal import open_payment,pending
                    from referral_redemption import pending as bonus_pending
                    from admin_key_removal import blocked as removal_blocked
                    from historical_key_attestation import confirmed_target
                    if (confirmed_target(db,sid,owner)!=(key,ids) or configured_servers(db)!=servers
                        or not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone()
                        or removal_blocked(db,sid) or open_payment(db,owner) or pending(db,sid) or bonus_pending(db,sid)
                        or access_refund_hold(db,sid)
                        or require_reference(db,sid,key["end_date"])!=expiry
                        or binding(db,key,ids,limits,expiry)!=saved["digest"]
                        or not activated()):
                        raise ValueError("Entitlement changed")
                    # Re-read limits and usage, not the values from the preview.
                    from vpn_creation_guard import gb_to_bytes
                    current=db.execute("""SELECT t.traffic_gb,t.ip_limit,s.traffic_used_gb
                        FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id WHERE s.id=?""",(sid,)).fetchone()
                    individual=db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms WHERE subscription_id=?",(sid,)).fetchone() if table(db,"manual_subscription_terms") else None
                    if not current:
                        raise ValueError("Tariff unavailable")
                    traffic,ip=tuple(individual) if individual else tuple(current[:2])
                    if (gb_to_bytes(traffic),ip)!=limits or current[2]!=previous:
                        raise ValueError("Limits or traffic changed")
                    # Reject changed backup even if the primary key still matches.
                    row=db.execute("SELECT * FROM active_key_snapshots WHERE subscription_id=?",(sid,)).fetchone()
                    if not row or dict(row)!=saved:
                        raise ValueError("Backup changed")
                    reply=api._request("POST","/panel/api/clients/add",{"client":client,"inboundIds":list(destination)},retries=1)
                    if not isinstance(reply,dict) or reply.get("success") is not True:
                        raise ValueError("Recovery not confirmed")
                    verify_restored(api,key,destination,client,saved["used_bytes"])
                    if dynamic and tuple(sorted(select_for_server(path,key["server_id"],api.get_inbounds(use_cache=False))))!=destination:
                        raise ValueError("Live catalog changed during recovery")
                    if destination!=ids:
                        db.execute("DELETE FROM subscription_inbound_memberships WHERE subscription_id=? AND server_id=?",
                                   (sid,key["server_id"]))
                        db.executemany("INSERT INTO subscription_inbound_memberships(subscription_id,server_id,inbound_id) VALUES(?,?,?)",
                                       [(sid,key["server_id"],i) for i in destination])
                        invalidate(db,sid)
                    if db.execute("UPDATE missing_key_restores SET state='done',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,)).rowcount!=1:
                        raise ValueError("Journal changed")
                return "MISSING_RESTORED"
            except Exception:
                with tx(path) as db:
                    db.execute("UPDATE missing_key_restores SET state='review',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,))
                return "MISSING_RESTORE_REVIEW"
        finally:
            api.session.close()
