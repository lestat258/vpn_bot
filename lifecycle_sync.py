"""Scheduled reconciliation: DB owns expiry; panel owns measured traffic.

Only verified native subscriptions may be written. Missing clients, unlimited
entitlements, disabled clients, quotas and membership conflicts are NOT repaired
automatically. Panel mutations require two explicit activation gates.
"""
import asyncio
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote

from admin_key_removal import target, pending, configured_servers
from admin_key_edit import assert_supported, verified_state
from subscription_expiry_evidence import reference,compatible
from expired_key_restore import blocks_membership_sync as archive_blocked
from key_inventory import classify,index_snapshot
from subscription_renewal import renewal_lock
from vpn_creation_guard import gb_to_bytes

LOG=logging.getLogger(__name__)
TRAFFIC_INTERVAL=300
REPAIR_INTERVAL=1800


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_sync_reports(
        id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        report_json TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_sync_edits(
        id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
        server_id INTEGER NOT NULL, before_ms INTEGER NOT NULL,
        desired_ms INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('applying','done','review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    if "operation" not in {r[1] for r in db.execute("PRAGMA table_info(lifecycle_sync_edits)")}:
        db.execute("ALTER TABLE lifecycle_sync_edits ADD COLUMN operation TEXT NOT NULL DEFAULT 'terms'")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_lifecycle_sync_pending
        ON lifecycle_sync_edits(subscription_id) WHERE state IN ('applying','review')""")


def table_exists(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def blocked(db,sid):
    from missing_key_restore import blocked as recovery_blocked
    return recovery_blocked(db,sid) or (table_exists(db,"lifecycle_sync_edits") and bool(db.execute(
        "SELECT 1 FROM lifecycle_sync_edits WHERE subscription_id=? AND state IN ('applying','review')",
        (sid,)).fetchone()))


def membership_held(db,sid):
    return archive_blocked(db,sid) or blocked(db,sid) or (
        table_exists(db,"vpn4us_sync_journal") and bool(db.execute(
        """SELECT 1 FROM vpn4us_sync_journal WHERE subscription_id=? AND state IN ('prepared','review')""",
        (sid,)).fetchone()))


def setting(db,name):
    if not table_exists(db,"settings"):
        return None
    row=db.execute("SELECT value FROM settings WHERE key=?",(name,)).fetchone()
    return row[0] if row else None


def repairs_enabled(db):
    return os.environ.get("VPN4US_LIFECYCLE_REPAIR_ACTIVATED")=="1" and setting(db,"lifecycle_repair_enabled")=="true"


@contextmanager
def tx(path):
    with closing(sqlite3.connect(path,timeout=10)) as db,db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db


def eligible(db,sid,owner,*,historical=False,allow_traffic_only=False):
    if historical:
        from historical_key_attestation import confirmed_target
        key,ids=confirmed_target(db,sid,owner,allow_traffic_only=allow_traffic_only)
    else:
        key,ids=target(db,sid,owner)
    return eligible_terms(db,key,ids,owner)


def eligible_terms(db,key,ids,owner):
    sid=key["id"]
    if key["is_active"]!=1 or membership_held(db,sid):
        raise ValueError("Held key")
    if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone():
        raise ValueError("Blocked owner")
    pending(db,key)
    if db.execute("""SELECT 1 FROM subscriptions WHERE id<>? AND
        (xui_email=? OR xui_client_uid=? OR xui_subid=?) LIMIT 1""",
        (sid,key["xui_email"],key["xui_client_uid"],key["xui_subid"])).fetchone():
        raise ValueError("Duplicate local identity")
    limits=db.execute("""SELECT t.traffic_gb,t.ip_limit,s.traffic_used_gb
        FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id WHERE s.id=?""",(sid,)).fetchone()
    if not limits:
        raise ValueError("Missing tariff")
    individual=db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms WHERE subscription_id=?",(sid,)).fetchone() if table_exists(db,"manual_subscription_terms") else None
    traffic,ip=tuple(individual) if individual else tuple(limits[:2])
    if type(ip) is not int or ip<0 or traffic is None:
        raise ValueError("Unknown limits")
    return key,ids,(gb_to_bytes(traffic),ip),limits[2]


def inspect(client,key,limits,now,desired):
    actual=client["expiryTime"]
    if actual<0 or (desired is not None and desired<0):
        return "EXPIRY_UNSUPPORTED"
    if (client["totalGB"],client["limitIp"])!=limits:
        return "LIMITS_DIFFER"
    if desired is None:
        return "LEGACY_EXPIRY_MATCH" if compatible(key["end_date"],actual) else "EXPIRY_TIME_UNVERIFIED"
    if desired==0:
        return "UNLIMITED_OK" if actual==0 else "UNLIMITED_CONFLICT"
    if actual==0:
        return "UNLIMITED_CONFLICT"
    if desired<=now:
        return "EXPIRED" if abs(actual-desired)<=1 else "EXPIRED_CONFLICT"
    if actual<=now:
        return "EXPIRED_CONFLICT"
    return "MATCH" if abs(actual-desired)<=1 else "EXPIRY_DIFFERS"


def save_traffic(db,sid,used,previous):
    if previous is not None and (not isinstance(previous,(int,float)) or previous<0
        or used+1<round(previous*1024**3)):
        return False
    db.execute("UPDATE subscriptions SET traffic_used_gb=? WHERE id=?",(used/1024**3,sid))
    return True


def reconcile_one(path,sid,owner,api_factory,*,allow_repair=False,clock=None,expected_servers=None,preview=False,expected_preview=None):
    now=(clock or (lambda:time.time_ns()//1000000))()
    with renewal_lock(path,sid):
        with closing(sqlite3.connect(path,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            from historical_key_attestation import traffic_only
            key,ids,limits,previous=eligible(db,sid,owner,historical=True,allow_traffic_only=True)
            restricted=traffic_only(db,sid)
            try:
                target(db,sid,owner)
                native=True
            except ValueError:
                native=False
            servers=configured_servers(db)
            desired=reference(db,sid,key["end_date"])
            individual=table_exists(db,"manual_subscription_terms") and db.execute(
                "SELECT 1 FROM manual_subscription_terms WHERE subscription_id=?",(sid,)).fetchone() is not None
        if expected_servers is not None and servers!=expected_servers:
            raise ValueError("Server configuration changed")
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            before,used=verified_state(api,key,ids)
            status=inspect(before,key,limits,now,desired)
            changes={}
            # A confirmed DB expiry and recorded per-key limits are authoritative.
            # Do not infer historic paid limits from a subsequently edited tariff.
            if native and not restricted and desired is not None and (desired==0 or desired>now) and before["expiryTime"]>=0:
                if status=="EXPIRY_DIFFERS":
                    changes={"expiryTime":desired}
                elif status in ("UNLIMITED_CONFLICT","EXPIRED_CONFLICT","LIMITS_DIFFER"):
                    if (before["totalGB"],before["limitIp"])==limits or individual:
                        if not limits[0] or used<limits[0]:
                            changes={field:value for field,value in
                                     {"expiryTime":desired,"totalGB":limits[0],"limitIp":limits[1]}.items()
                                     if before[field]!=value}
                            if changes:
                                status="TERMS_DIFFER"
            if (preview or expected_preview is not None) and not changes:
                raise ValueError("No eligible term difference")
            if status in ("MATCH","UNLIMITED_OK","LEGACY_EXPIRY_MATCH"):
                from missing_key_restore import read_backup,store_backup,invalidate
                with closing(sqlite3.connect(path)) as db:
                    backup_installed=table_exists(db,"active_key_snapshots")
                saved=read_backup(path,api,key,ids,limits,used/1024**3,desired,now) if not restricted and backup_installed and status in ("MATCH","UNLIMITED_OK") else None
                with tx(path) as db:
                    if (eligible(db,sid,owner,historical=True,allow_traffic_only=True)!=(key,ids,limits,previous)
                        or traffic_only(db,sid)!=restricted or reference(db,sid,key["end_date"])!=desired):
                        raise ValueError("Subscription changed")
                    if not save_traffic(db,sid,used,previous):
                        invalidate(db,sid)
                        return "TRAFFIC_COUNTER_DECREASED"
                    if not restricted and status in ("MATCH","UNLIMITED_OK"):
                        store_backup(db,key,ids,limits,desired,now,saved)
                    else:
                        invalidate(db,sid)
                return "MATCH_HISTORICAL_TRAFFIC_ONLY" if restricted else status
            if not preview and expected_preview is None:
                from missing_key_restore import invalidate
                with tx(path) as db:
                    invalidate(db,sid)
            if status=="EXPIRY_DIFFERS" and not native:
                if preview or expected_preview is not None:
                    raise ValueError("Historical expiry adjustment requires separate review")
                return "HISTORICAL_EXPIRY_REVIEW"
            if not changes or not (allow_repair or preview):
                return status
            # A narrow partial update; never changes identity or enables a disabled client.
            assert_supported(api)
            # Check every configured panel freshly before a mutation, including disabled ones.
            from key_inventory import identity,overlaps
            expected=identity(key["xui_email"],key["xui_client_uid"],key["xui_subid"])
            if not all(expected):
                raise ValueError("Incomplete identity")
            for server_id,url,token,_ in servers:
                if not url or not token:
                    raise ValueError("Server unavailable")
                if server_id==key["server_id"]:
                    continue
                other=api_factory(url=url,api_token=token)
                try:
                    if any(overlaps(expected,item) for item in index_snapshot(other.get_inbounds(use_cache=False))):
                        raise ValueError("Identity present on another panel")
                finally:
                    other.session.close()
            after_check,used=verified_state(api,key,ids)
            if after_check!=before:
                raise ValueError("Panel state changed before repair")
            if desired is None:
                raise ValueError("Expiry timezone not established")
            if desired and desired<=time.time_ns()//1000000 and clock is None:
                raise ValueError("Expiry crossed during verification")
            digest=hashlib.sha256(json.dumps([key,ids,limits,servers,before],sort_keys=True,default=str).encode()).hexdigest()
            receipt={"fingerprint":digest,"subscription_id":sid,"before_ms":before["expiryTime"],"desired_ms":desired}
            if status=="TERMS_DIFFER":
                receipt["changes"]={field:[before[field],value] for field,value in changes.items()}
            with tx(path) as db:
                if (eligible(db,sid,owner,historical=True)!=(key,ids,limits,previous) or configured_servers(db)!=servers
                    or reference(db,sid,key["end_date"])!=desired):
                    raise ValueError("Local state changed")
                if preview:
                    return receipt
                if expected_preview is not None and receipt!=expected_preview:
                    raise ValueError("Preview changed")
                if not (repairs_enabled(db) or (expected_preview is not None and os.environ.get("VPN4US_LIFECYCLE_REPAIR_ACTIVATED")=="1")):
                    return status
                if eligible(db,sid,owner,historical=True)!=(key,ids,limits,previous) or configured_servers(db)!=servers:
                    raise ValueError("Local state changed")
                op=db.execute("""INSERT INTO lifecycle_sync_edits(subscription_id,server_id,before_ms,desired_ms,state)
                    VALUES(?,?,?,?,'applying')""",(sid,key["server_id"],before["expiryTime"],desired)).lastrowid
            try:
                endpoint="/panel/api/clients/update/"+quote(key["xui_email"],safe="")+"?inboundIds="+",".join(map(str,ids))
                reply=api._request("POST",endpoint,changes,retries=1)
                if not isinstance(reply,dict) or reply.get("success") is not True:
                    raise ValueError("Repair not confirmed")
                after,new_used=verified_state(api,key,ids)
                ignored=set(changes)|{"updatedAt","updated_at"}
                if (any(after[field]!=value for field,value in changes.items()) or new_used<used or
                    {k:v for k,v in after.items() if k not in ignored}!={k:v for k,v in before.items() if k not in ignored}):
                    raise ValueError("Unexpected panel change")
                with tx(path) as db:
                    if target(db,sid,owner)!=(key,ids) or configured_servers(db)!=servers:
                        raise ValueError("Local state changed after repair")
                    if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone():
                        raise ValueError("Owner changed")
                    # Do not overwrite a newer traffic sample.
                    current=db.execute("SELECT traffic_used_gb FROM subscriptions WHERE id=?",(sid,)).fetchone()[0]
                    save_traffic(db,sid,new_used,current)
                    if db.execute("UPDATE lifecycle_sync_edits SET state='done',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,)).rowcount!=1:
                        raise ValueError("Repair journal changed")
                return "TERMS_REPAIRED" if status=="TERMS_DIFFER" else "EXPIRY_REPAIRED"
            except Exception:
                with tx(path) as db:
                    db.execute("UPDATE lifecycle_sync_edits SET state='review',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,))
                return "REPAIR_REVIEW"
        finally:
            api.session.close()


def sync_historical_traffic(path,sid,owner,api_factory,expected_servers):
    """Imported DB keys may contribute verified counters, never panel writes."""
    from subscription_traffic import identity_row, verified_usage
    with renewal_lock(path,sid):
        with closing(sqlite3.connect(path,timeout=10)) as db:
            row=identity_row(db,sid,owner)
            if row is None or configured_servers(db)!=expected_servers:
                return "TRAFFIC_UNAVAILABLE"
        email,uid,subid,url,token=row
        api=api_factory(url=url,api_token=token)
        try:
            reply=api._request("GET","/panel/api/clients/get/"+quote(email,safe=""),retries=1)
            used=verified_usage(reply,email,uid,subid)
        finally:
            api.session.close()
        if used is None:
            return "TRAFFIC_UNAVAILABLE"
        with tx(path) as db:
            if identity_row(db,sid,owner)!=row or configured_servers(db)!=expected_servers:
                return "TRAFFIC_UNAVAILABLE"
            current=db.execute("SELECT traffic_used_gb FROM subscriptions WHERE id=? AND telegram_id=?",(sid,owner)).fetchone()
            if current is None:
                return "TRAFFIC_UNAVAILABLE"
            if not save_traffic(db,sid,used,current[0]):
                return "TRAFFIC_COUNTER_DECREASED"
        return "MATCH_HISTORICAL"


def _refresh_memberships(path,api_factory,selected,inventory,local,removed,servers,visible,complete):
    """Reuse the lifecycle lock and guarded attach, without general repairs."""
    server_id,inbound_id=selected
    result=dict(status="OK",added=0,already=0,skipped=0,review=0)
    if not complete:
        result["status"]="UNVERIFIED"
        return result
    if inbound_id not in visible.get(server_id,set()):
        result["status"]="NOT_VISIBLE"
        return result
    from historical_key_attestation import confirmed_target
    from dynamic_memberships import reconcile_locked
    from refund_access import access_refund_hold
    for item in inventory:
        sid=item["subscription_id"]
        row=local[sid]
        if row["server_id"]!=server_id:
            continue
        if sid in removed or row["is_active"]!=1 or item["status"]!="MATCH_MANAGED":
            result["skipped"]+=1
            continue
        if inbound_id in item["inbounds"]:
            result["already"]+=1
            continue
        with renewal_lock(path,sid):
            with closing(sqlite3.connect(path,timeout=10)) as db:
                db.row_factory=sqlite3.Row
                try:
                    if configured_servers(db)!=servers or setting(db,"lifecycle_sync_enabled")=="false":
                        result["status"]="UNVERIFIED"
                        return result
                    key,_=confirmed_target(db,sid,row["telegram_id"],allow_traffic_only=True)
                    expiry=reference(db,sid,key["end_date"])
                    if (expiry is None or (expiry and expiry<=time.time_ns()//1000000)
                            or membership_held(db,sid) or access_refund_hold(db,sid)):
                        raise ValueError("Held or expired")
                except ValueError:
                    result["skipped"]+=1
                    continue
            api=api_factory(url=key["url"],api_token=key["api_token"])
            try:
                # The guarded attach rechecks live visibility, identity and terms.
                ids=reconcile_locked(path,sid,row["telegram_id"],api,api_factory,
                                     time.time_ns()//1000000,only_inbound=inbound_id)
                if inbound_id not in ids:
                    raise ValueError("Membership unconfirmed")
                result["added"]+=1
            except Exception:
                result["review"]+=1
            finally:
                api.session.close()
    if result["review"]:
        result["status"]="PARTIAL"
    return result


def run_cycle(path,api_factory=None,*,repair_cycle=False,manual=False,membership_target=None):
    if membership_target is not None and (manual or repair_cycle or
            not isinstance(membership_target,tuple) or len(membership_target)!=2 or
            any(type(i) is not int or i<=0 for i in membership_target)):
        raise ValueError("Invalid targeted membership refresh")
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    # Prevent overlapping scheduler/manual cycles on this DB.
    lock_path=Path(path).with_name(".lifecycle-sync.lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status":"BUSY"}
        with closing(sqlite3.connect(path,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN")
            if not manual and setting(db,"lifecycle_sync_enabled")=="false":
                return {"status":"DISABLED"}
            servers=configured_servers(db)
            rows=[dict(r) for r in db.execute("""SELECT id,telegram_id,server_id,xui_email,xui_client_uid,
                xui_subid,managed_by_vpn4us,is_active,end_date FROM subscriptions ORDER BY id""")]
            from admin_key_removal import exists as removal_exists
            removed={r[0] for r in db.execute("SELECT subscription_id FROM admin_key_removals")} if removal_exists(db) else set()
            enabled=repair_cycle and repairs_enabled(db)
        from inbound_policy import dynamic_enabled,dynamic_routes
        # Membership attachment is a separate, explicitly activated capability.
        # Ordinary scheduled sync may attach verified clients, but manual scans
        # remain read-only and expiry/restore repairs keep their own gate.
        dynamic=dynamic_enabled() and not manual
        visible_by_server={}
        snapshots={}
        unavailable=[]
        for server_id,url,token,active in servers:
            if not active:
                unavailable.append(server_id)
                continue
            try:
                api=api_factory(url=url,api_token=token)
                try:
                    raw=api.get_inbounds(use_cache=False)
                    if dynamic:
                        visible_by_server[server_id]=set(dynamic_routes(raw))
                    snapshots[server_id]=index_snapshot(raw)
                finally:
                    api.session.close()
            except Exception:
                unavailable.append(server_id)
        # A subscription can reference a server no longer in the local
        # configuration. Do not mark the overall report complete or authorize
        # scheduled repair simply because all *configured* servers answered.
        configured_ids={server_id for server_id,_,_,_ in servers}
        missing_rows=[r for r in rows if r["id"] not in removed and r["server_id"] not in configured_ids]
        missing_ids=sorted({r["server_id"] for r in missing_rows},key=lambda x:(x is None,str(x)))
        complete=bool(snapshots and not unavailable and not missing_ids)
        # Unassigned, explicitly unmanaged historical rows are still included in
        # inventory/duplicate checks and keep the report PARTIAL. They cannot
        # authorize a write, but do not prevent attaching a verified managed key
        # when every configured panel has been checked. Keep terms repair and
        # missing-client creation on the original, stricter completeness gate.
        unassigned_legacy=[r for r in missing_rows if r["server_id"] is None and r["managed_by_vpn4us"]==0]
        membership_complete=bool(dynamic and snapshots and not unavailable
                                 and len(missing_rows)==len(unassigned_legacy))
        inventory,unlinked=classify(rows,snapshots)
        local={r["id"]:r for r in rows}
        if membership_target is not None:
            if not dynamic:
                return {"status":"DISABLED"}
            return _refresh_memberships(path,api_factory,membership_target,inventory,local,removed,servers,visible_by_server,membership_complete)
        details=[]
        recovered=0
        membership_synced=0
        for item in inventory:
            sid=item["subscription_id"]
            if sid in removed:
                continue
            row=local[sid]
            status=item["status"]
            from expired_key_restore import state_for
            from refund_access import access_refund_hold
            with closing(sqlite3.connect(path)) as db:
                refund_held=access_refund_hold(db,sid)
            archived=state_for(path,sid)
            if refund_held:
                status="REFUND_HELD"
            elif archived in ("archived","archiving","restoring","review"):
                status={"archived":"EXPIRED_ARCHIVED","archiving":"ARCHIVE_IN_PROGRESS",
                        "restoring":"RESTORE_IN_PROGRESS","review":"ARCHIVE_REVIEW"}[archived]
            if status=="ABSENT_ON_CHECKED_PANELS" and membership_complete and row["is_active"]==1:
                # The last inbound may have been deleted while the global
                # client record (identity and counters) still exists.
                # Prefer reattachment over creating any new client.
                from subscription_renewal import client_state
                from dynamic_memberships import reconcile_locked, MembershipReview
                with renewal_lock(path,sid):
                    with closing(sqlite3.connect(path,timeout=10)) as db:
                        db.row_factory=sqlite3.Row
                        try:
                            from historical_key_attestation import confirmed_target
                            native_key,_=confirmed_target(db,sid,row["telegram_id"])
                            expiry=reference(db,sid,native_key["end_date"])
                        except ValueError:
                            native_key=None
                    if native_key and expiry is not None and (expiry==0 or expiry>time.time_ns()//1000000):
                        api=api_factory(url=native_key["url"],api_token=native_key["api_token"])
                        try:
                            try:
                                _,actual,_=client_state(api,native_key["xui_email"],native_key["xui_client_uid"],
                                                       native_key["xui_subid"],allow_unattached=True)
                            except Exception:
                                # Existing verified-missing recovery performs
                                # its independent absence checks before add.
                                pass
                            else:
                                if actual:
                                    status="MEMBERSHIP_REVIEW"
                                else:
                                    try:
                                        ids=reconcile_locked(path,sid,row["telegram_id"],api,api_factory,
                                                             time.time_ns()//1000000)
                                        item["inbounds"]=list(ids)
                                        membership_synced+=1
                                        status="MATCH_MANAGED"
                                    except Exception:
                                        status="MEMBERSHIP_REVIEW"
                        finally:
                            api.session.close()
            if status=="MATCH_HISTORICAL" and row["is_active"]==1:
                try:
                    status=sync_historical_traffic(path,sid,row["telegram_id"],api_factory,servers)
                except Exception:
                    status="TRAFFIC_UNAVAILABLE"
            if status=="MATCH_MANAGED" and row["is_active"]==1:
                try:
                    if membership_complete:
                        from dynamic_memberships import reconcile_locked, MembershipReview
                        with renewal_lock(path,sid):
                            with closing(sqlite3.connect(path,timeout=10)) as db:
                                db.row_factory=sqlite3.Row
                                try:
                                    from historical_key_attestation import confirmed_target
                                    native_key,tracked=confirmed_target(db,sid,row["telegram_id"],allow_traffic_only=True)
                                    expiry=reference(db,sid,native_key["end_date"])
                                except ValueError:
                                    native_key=None
                            actual=set(item["inbounds"])
                            needs_sync=(native_key is not None and expiry is not None
                                        and (expiry==0 or expiry>time.time_ns()//1000000)
                                        and (set(tracked)!=actual or not visible_by_server[native_key["server_id"]] <= actual))
                            if needs_sync:
                                api=api_factory(url=native_key["url"],api_token=native_key["api_token"])
                                try:
                                    # Existing lifecycle cycle and per-key lock own attachment.
                                    ids=reconcile_locked(path,sid,row["telegram_id"],api,api_factory,
                                                         time.time_ns()//1000000)
                                    item["inbounds"]=list(ids)
                                    membership_synced+=1
                                except MembershipReview:
                                    status="MEMBERSHIP_REVIEW"
                                finally:
                                    api.session.close()
                    if status=="MEMBERSHIP_REVIEW":
                        details.append({"subscription_id":sid,"server_id":item["server_id"],"status":status})
                        continue
                    status=reconcile_one(path,sid,row["telegram_id"],api_factory,
                        allow_repair=bool(enabled and complete),expected_servers=servers)
                except Exception:
                    status="HELD_OR_UNVERIFIED"
                    from missing_key_restore import invalidate
                    with tx(path) as db:
                        invalidate(db,sid)
            if status=="ABSENT_ON_CHECKED_PANELS" and enabled and complete and row["is_active"]==1 and recovered<10:
                # Restore only with a verified current snapshot, never by
                # reconstructing missing credentials or unknown client options.
                from missing_key_restore import activated, facts, recover
                if activated():
                    try:
                        with closing(sqlite3.connect(path,timeout=10)) as db:
                            db.row_factory=sqlite3.Row
                            original=facts(db,sid,row["telegram_id"],time.time_ns()//1000000)
                        # A finite, already-consumed quota must never be reset by
                        # unattended restoration. Leave it for explicit review.
                        if original[2][0] and original[5]["used_bytes"]>0:
                            status="RESTORE_QUOTA_REVIEW"
                        else:
                            receipt=recover(path,sid,row["telegram_id"],api_factory,preview=True)
                            recovered+=1
                            status=recover(path,sid,row["telegram_id"],api_factory,expected_preview=receipt)
                    except (ValueError,TypeError):
                        status="ABSENT_ON_CHECKED_PANELS"
                    except Exception:
                        status="HELD_OR_UNVERIFIED"
            details.append({"subscription_id":sid,"server_id":item["server_id"],"status":status})
        report={"status":"OK" if complete else "PARTIAL",
                "repair_enabled":bool(enabled and complete),
                "membership_repair_enabled":membership_complete,
                "membership_synced":membership_synced,
                "unassigned_legacy_count":len(unassigned_legacy),
                "checked_servers":sorted(snapshots),"unverified_servers":unavailable,
                "unconfigured_server_ids":missing_ids,
                "counts":dict(Counter(r["status"] for r in details)),
                "unlinked_counts":dict(Counter(r["status"] for r in unlinked)),
                "subscriptions":details,"unlinked_panel_clients":unlinked}
        with tx(path) as db:
            ensure_schema(db)
            db.execute("INSERT INTO lifecycle_sync_reports(report_json) VALUES(?)",(json.dumps(report),))
            db.execute("DELETE FROM lifecycle_sync_reports WHERE id NOT IN (SELECT id FROM lifecycle_sync_reports ORDER BY id DESC LIMIT 288)")
        return report


async def worker(path,*,interval=None):
    next_repair=0.0
    while True:
        try:
            now=time.monotonic()
            repair=now>=next_repair
            report=await asyncio.to_thread(run_cycle,path,repair_cycle=repair)
            if repair and report["status"]!="BUSY":
                from sync_admin import intervals
                next_repair=now+intervals(path)[1]*60
            LOG.info("Lifecycle sync: status=%s counts=%s",report["status"],report.get("counts",{}))
        except Exception as exc:
            LOG.warning("Lifecycle sync unavailable: %s",type(exc).__name__)
        from sync_admin import intervals
        await asyncio.sleep(interval if interval is not None else intervals(path)[0]*60)
