"""Renewal through the identity-preserving 3x-ui v3.11 bulkAdjust API.
Never force enable. Direct panel-only blocks after expiry cannot be
distinguished from quota enforcement by this API version.
"""
import fcntl
import logging
import hashlib
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

DAY_MS = 86400000
LOG = logging.getLogger(__name__)


def renewal_days(old_ms, now_ms, paid_days):
    if type(paid_days) is not int or paid_days <= 0 or type(old_ms) is not int or old_ms <= 0:
        raise ValueError("Invalid renewal duration or expiry")
    return paid_days + (max(0, now_ms-old_ms)+DAY_MS-1)//DAY_MS


def client_state(api, email, uid, subid, *, allow_unattached=False):
    reply=api._request("GET","/panel/api/clients/get/"+quote(email,safe=""))
    if not reply or reply.get("success") is not True:
        raise ValueError("Cannot read client")
    payload=reply["obj"]
    client=payload["client"]
    ids=payload.get("inboundIds")
    if (not uid or not subid or client.get("email")!=email
            or uid not in (client.get("uuid"),client.get("id"))
            or client.get("subId")!=subid or type(client.get("enable")) is not bool
            or type(client.get("expiryTime")) is not int
            or type(client.get("totalGB")) is not int or client["totalGB"]<0
            or not isinstance(ids,list) or (not ids and not allow_unattached)
            or any(type(i) is not int or i<=0 for i in ids) or len(set(ids))!=len(ids)):
        raise ValueError("Client identity or state mismatch")
    return dict(client),tuple(sorted(ids)),payload.get("usedTraffic")


@contextmanager
def operation_lock(lock_path):
    """Lock a private, regular file owned by the service account.

    Never follow symlinks, truncate a file, or silently change its owner.
    The deployment must repair pre-existing root-owned locks offline.
    """
    import os
    import stat
    fd=os.open(lock_path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=os.geteuid():
            raise PermissionError("Unexpected operation lock owner or file type")
        fcntl.flock(fd,fcntl.LOCK_EX)
        current=os.lstat(lock_path)
        if (current.st_dev,current.st_ino)!=(info.st_dev,info.st_ino) or current.st_nlink!=1:
            raise PermissionError("Operation lock was replaced")
        os.fchmod(fd,0o600)
        yield
    finally:
        os.close(fd)


@contextmanager
def renewal_lock(path, subscription_id):
    if type(subscription_id) is not int or subscription_id<=0:
        raise ValueError("Invalid subscription")
    with operation_lock(Path(path).with_name(f".renew-{subscription_id}.lock")):
        yield


def paid_limits(db, payment_id, owner, tariff_id, days):
    """The frozen terms of the verified order, not the current tariff catalog."""
    from expired_key_restore import paid_claim
    paid_claim(db,payment_id,owner,tariff_id,days)
    return frozen_limits(db,payment_id,owner,tariff_id,days)


def frozen_limits(db,payment_id,owner,tariff_id,days):
    from manual_key_terms import validate_terms, require_schema
    from vpn_creation_guard import gb_to_bytes
    require_schema(db)
    row=db.execute("""SELECT traffic_gb,ip_limit FROM checkout_terms
        WHERE payment_id=? AND telegram_id=? AND tariff_id=? AND duration_days=?""",
        (payment_id,owner,tariff_id,days)).fetchone()
    if row is None:
        raise ValueError("Paid terms missing")
    _,traffic,ip=validate_terms(days,*row)
    return traffic,ip,gb_to_bytes(traffic)


def store_paid_limits(db, sid, paid, days):
    from manual_key_terms import require_schema
    require_schema(db)
    db.execute("""INSERT INTO manual_subscription_terms
        (subscription_id,traffic_gb,ip_limit,issued_days) VALUES(?,?,?,?)
        ON CONFLICT(subscription_id) DO UPDATE SET
          traffic_gb=excluded.traffic_gb,ip_limit=excluded.ip_limit""",
        (sid,paid[0],paid[1],days))


def verify_paid_update(api,key,ids,before,used,changes,*,reenable=False):
    from admin_key_edit import verified_state
    after,after_used=verified_state(api,key,ids)
    ignored=set(changes)|{"updatedAt","updated_at"}
    if reenable:
        ignored.add("enable")
    if (after_used<used or any(after.get(field)!=value for field,value in changes.items())
            or {k:v for k,v in before.items() if k not in ignored}
               !={k:v for k,v in after.items() if k not in ignored}):
        raise ValueError("Paid renewal settings or traffic not confirmed")
    return after,after_used


# Keep the existing physical table name for Hotfix V2 rollback compatibility.
# Every paid renewal, irrespective of how a key was issued, uses this journal.
def paid_renewal_held(db, sid, payment_id=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='restricted_paid_renewal_ops'").fetchone():
        return False
    return bool(db.execute("""SELECT 1 FROM restricted_paid_renewal_ops r
        LEFT JOIN payment_processing p ON p.payment_id=r.payment_id
        WHERE r.payment_id=? OR (r.subscription_id=? AND
             (r.state<>'local_done' OR COALESCE(p.vpn_state,'')<>'done')) LIMIT 1""",
        (payment_id,sid)).fetchone())


def renewal_fingerprint(api,key,ids,client):
    """Fingerprint immutable settings, without retaining credentials in the journal."""
    from admin_key_removal import verify_memberships
    from dynamic_memberships import _member_records
    rows=api.get_inbounds(use_cache=False)
    verify_memberships(rows,key,ids)
    members=_member_records(rows,key,ids)
    ignored={"expiryTime","totalGB","limitIp","enable","updatedAt","updated_at"}
    def stable(item):
        return {k:v for k,v in item.items() if k not in ignored}
    value=[list(ids),stable(client),{i:stable(item) for i,item in members.items()}]
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def reserve_paid_renewal(db,payment_id,sid,owner,old_ms,target_ms,tariff_id,days,paid,*,evidence):
    """Commit one durable intent before any paid term write."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS restricted_paid_renewal_ops(
            payment_id TEXT PRIMARY KEY, subscription_id INTEGER NOT NULL,
            telegram_id INTEGER NOT NULL, original_expiry_ms INTEGER NOT NULL,
            target_expiry_ms INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('prepared','local_done')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        if "evidence_json" not in {r[1] for r in db.execute("PRAGMA table_info(restricted_paid_renewal_ops)")}:
            db.execute("ALTER TABLE restricted_paid_renewal_ops ADD COLUMN evidence_json TEXT")
        if paid_renewal_held(db,sid,payment_id):
            raise ValueError("Paid renewal awaits reconciliation")
        if paid_limits(db,payment_id,owner,tariff_id,days)!=paid:
            raise ValueError("Paid terms changed before renewal")
        db.execute("""INSERT INTO restricted_paid_renewal_ops
            (payment_id,subscription_id,telegram_id,original_expiry_ms,target_expiry_ms,state,evidence_json)
            VALUES(?,?,?,?,?,'prepared',?)""",(payment_id,sid,owner,old_ms,target_ms,
                    json.dumps(evidence,sort_keys=True)))


def paid_write(api,endpoint,payload,readback,*,stage,delays=(0,0.3,1,2)):
    """Send exactly one POST; retry only independent read-after-write verification."""
    try:
        reply=api._request("POST",endpoint,payload,retries=1)
        if not isinstance(reply,dict) or reply.get("success") is not True:
            LOG.warning("Paid renewal acknowledgment uncertain stage=%s",stage)
    except Exception as exc:
        LOG.warning("Paid renewal acknowledgment error stage=%s error=%s",stage,type(exc).__name__)
    last=None
    for attempt,delay in enumerate(delays,1):
        if delay:
            time.sleep(delay)
        try:
            return readback()
        except Exception as exc:
            last=exc
            LOG.warning("Paid renewal readback stage=%s attempt=%s error=%s",stage,attempt,type(exc).__name__)
    raise ValueError("Paid renewal outcome requires reconciliation") from last


def checkout_preflight(path,sid,owner,tariff_id,price,*,api_factory=None,clock=None,campaign=False):
    """Read-only check before a provider invoice, under the caller's key lock.

    A successful check is not a guarantee of later fulfillment: all paid
    operations must revalidate their own facts. No panel write is attempted.
    """
    from admin_key_removal import target, configured_servers, absent_on_panel
    from admin_key_edit import assert_supported, verified_state
    from auto_renewal import pending, manual_attempt_pending
    from refund_access import blocks_renewal
    from expired_key_restore import state, archive_facts
    from inbound_policy import dynamic_enabled, select_for_restore, select_for_server
    from dynamic_memberships import _observe,_plan,_attach_evidence,_other_panels
    from subscription_expiry_evidence import matches
    from order_terms import catalog_terms
    from balance_ledger import kopecks
    from vpn_creation_guard import gb_to_bytes
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    now=(clock or (lambda:time.time_ns()//1000000))()
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        key,ids=target(db,sid,owner)
        if (key["is_active"]!=1 or not key["end_date"] or
            not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone()
            or pending(db,sid) or manual_attempt_pending(db,sid)
            or blocks_renewal(db,sid) or paid_renewal_held(db,sid)):
            raise ValueError("Renewal unavailable")
        if db.execute("""SELECT 1 FROM subscriptions WHERE id<>? AND
            (lower(xui_email)=lower(?) OR xui_client_uid=? OR xui_subid=?) LIMIT 1""",
            (sid,key["xui_email"],key["xui_client_uid"],key["xui_subid"])).fetchone():
            raise ValueError("Duplicate local identity")
        terms=catalog_terms(db,owner,tariff_id,kopecks(price,positive=True),campaign=campaign)
        cap=gb_to_bytes(terms[4])
        servers=configured_servers(db)
        archived=state(db,sid)=="archived"
        if archived:
            _,_,archive,_,_=archive_facts(db,sid,owner,now)
    api=api_factory(url=key["url"],api_token=key["api_token"])
    try:
        assert_supported(api)
        if archived:
            rows=api.get_inbounds(use_cache=False)
            destination=tuple(sorted(select_for_server(path,key["server_id"],rows))) if dynamic_enabled() else ids
            if not destination or (not dynamic_enabled() and tuple(sorted(select_for_restore(path,key["server_id"],rows,ids)))!=ids):
                raise ValueError("Archived destination unavailable")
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
            used=archive["used_bytes"]
        else:
            if dynamic_enabled():
                client,actual,used,rows,visible=_observe(api,key)
                add,_=_plan(ids,actual,rows,visible)
                if add or actual!=ids:
                    _attach_evidence(key,actual,client,rows,add)
                if client["totalGB"] and used>=client["totalGB"]:
                    raise ValueError("Current quota exhausted")
                with closing(sqlite3.connect(path)) as db:
                    previous=db.execute("SELECT traffic_used_gb FROM subscriptions WHERE id=?",(sid,)).fetchone()[0]
                if previous is not None and (not isinstance(previous,(int,float)) or previous<0 or used+1<round(previous*1024**3)):
                    raise ValueError("Traffic decreased")
            else:
                client,used=verified_state(api,key,ids,allow_disabled=True)
            _other_panels(key,servers,api_factory)
            expiry=client["expiryTime"]
            with closing(sqlite3.connect(path)) as db:
                if expiry<=0 or not matches(db,sid,key["end_date"],expiry,allow_legacy=True):
                    raise ValueError("Expiry unconfirmed")
            if not client["enable"] and (expiry>now or
                (client["totalGB"] and used>=client["totalGB"])):
                raise ValueError("Client unavailable")
        if cap and used>=cap:
            raise ValueError("Purchased traffic cap depleted")
        return terms
    finally:
        api.session.close()


def renew_subscription(path, subscription_id, paid_days, tariff_id, api_factory, *, clock=None, auto=None, bonus=None, payment_id=None):
    if type(subscription_id) is not int or subscription_id<=0 or type(paid_days) is not int or paid_days<=0:
        raise ValueError("Invalid subscription or duration")
    from auto_renewal import pending, reserve, complete, review
    if sum(mode is not None for mode in (auto,bonus,payment_id))>1:
        raise ValueError("Conflicting renewal modes")
    if bonus is not None:
        from referral_redemption import validate, reserve as bonus_reserve, complete as bonus_complete, review as bonus_review
        validate(bonus)
        if (bonus.subscription_id,bonus.days,tariff_id)!=(subscription_id,paid_days,None):
            raise ValueError("Bonus renewal identity mismatch")
    now_ms=clock or (lambda: time.time_ns()//1000000)
    with renewal_lock(path,subscription_id), closing(sqlite3.connect(path,timeout=15)) as db:
        from refund_access import blocks_renewal
        if blocks_renewal(db,subscription_id):
            raise ValueError("Subscription is blocked for renewal by a refund")
        if pending(db,subscription_id):
            raise ValueError("Automatic renewal awaits reconciliation")
        if paid_renewal_held(db,subscription_id,payment_id):
            raise ValueError("Paid renewal awaits reconciliation")
        from expired_key_restore import state as archive_state
        if archive_state(db,subscription_id)=="archived":
            raise ValueError("Archived key requires explicit verified paid restoration")
        if auto is not None and (auto.subscription_id,auto.days,auto.tariff_id)!=(subscription_id,paid_days,tariff_id):
            raise ValueError("Automatic renewal identity mismatch")
        row=db.execute("""
            SELECT s.end_date,s.xui_email,s.xui_client_uid,s.xui_subid,
                   v.url,v.api_token,s.is_active,s.managed_by_vpn4us,
                   u.is_blocked,v.is_active,s.server_id,s.telegram_id
              FROM subscriptions s JOIN servers v ON v.id=s.server_id
              JOIN users u ON u.telegram_id=s.telegram_id WHERE s.id=?
        """,(subscription_id,)).fetchone()
        if not row:
            raise ValueError("Subscription or owner missing")
        end,email,uid,subid,url,token,active,managed,blocked,server_active,server_id,owner=row
        if auto is not None and (owner,end)!=(auto.owner,auto.end_date):
            raise ValueError("Automatic renewal candidate changed")
        if bonus is not None and (owner,end)!=(bonus.owner,bonus.original_end):
            raise ValueError("Bonus renewal candidate changed")
        if (active,managed,blocked,server_active)!=(1,1,0,1):
            raise ValueError("Subscription or owner administratively unavailable")
        if payment_id is not None:
            from marketing_checkout import verify_renewal_target
            verify_renewal_target(db,payment_id,owner,subscription_id)
        paid=paid_limits(db,payment_id,owner,tariff_id,paid_days) if payment_id is not None else None
        expected=tuple(r[0] for r in db.execute("""
            SELECT inbound_id FROM subscription_inbound_memberships
             WHERE subscription_id=? AND server_id=? ORDER BY inbound_id
        """,(subscription_id,server_id)))
        api=api_factory(url=url,api_token=token)
        from inbound_policy import dynamic_enabled
        if dynamic_enabled():
            # Refuse an unlimited or unproven entitlement before any membership write.
            from subscription_expiry_evidence import matches
            candidate,_,_=client_state(api,email,uid,subid,allow_unattached=True)
            if candidate["expiryTime"]<=0 or not matches(db,subscription_id,end,candidate["expiryTime"],allow_legacy=auto is None):
                raise ValueError("Local and panel subscription require reconciliation")
            from dynamic_memberships import reconcile_locked
            expected=reconcile_locked(path,subscription_id,owner,api,api_factory,now_ms(),renewing=True)
        before,inbounds,used=client_state(api,email,uid,subid)
        old_ms=before["expiryTime"]
        from subscription_expiry_evidence import matches,next_end,record
        if old_ms<=0 or not matches(db,subscription_id,end,old_ms,allow_legacy=auto is None) or inbounds!=expected:
            raise ValueError("Local and panel subscription require reconciliation")
        now=now_ms()
        if not before["enable"]:
            if old_ms>now:
                raise ValueError("Disabled unexpired client")
            total=before["totalGB"]
            if total and (type(used) is not int or not 0<=used<total):
                raise ValueError("Traffic depletion or unknown usage")
        adjustment=renewal_days(old_ms,now,paid_days)
        target_ms=old_ms+adjustment*DAY_MS
        if paid is not None:
            from admin_key_edit import assert_supported, verified_state
            from admin_key_removal import configured_servers
            from dynamic_memberships import _other_panels
            servers=configured_servers(db)
            if any(server[0]!=server_id for server in servers):
                _other_panels({"server_id":server_id,"xui_email":email,
                               "xui_client_uid":uid,"xui_subid":subid},servers,api_factory)
            assert_supported(api)
            key={"xui_email":email,"xui_client_uid":uid,"xui_subid":subid}
            fresh,used=verified_state(api,key,inbounds,allow_disabled=True)
            if fresh!=before or (paid[2] and used>=paid[2]):
                raise ValueError("Client or purchased traffic cap requires review")
            if paid_limits(db,payment_id,owner,tariff_id,paid_days)!=paid:
                raise ValueError("Paid terms changed before renewal")
        operation_id=None
        if auto is not None:
            if type(used) is not int or used<0:
                raise ValueError("Automatic renewal usage unconfirmed")
            operation_id=reserve(path,auto,now=now,target_ms=target_ms,
                                 server_id=server_id,uid=uid,subid=subid,email=email,
                                 url=url,token=token,inbounds=inbounds,before=before)
        if bonus is not None:
            operation_id=bonus_reserve(path,bonus,now=now,target_ms=target_ms,server_id=server_id,
                uid=uid,subid=subid,email=email,url=url,token=token,inbounds=inbounds,before=before)
        try:
            if paid is not None:
                old_tariff=db.execute("SELECT tariff_id FROM subscriptions WHERE id=?",(subscription_id,)).fetchone()[0]
                evidence={"version":1,"server_id":server_id,"original_end":end,
                          "original_tariff":old_tariff,"tariff_id":tariff_id,"days":paid_days,
                          "inbounds":list(inbounds),"used_bytes":used,
                          "traffic_bytes":paid[2],"ip_limit":paid[1],
                          "fingerprint":renewal_fingerprint(api,key,inbounds,before)}
                reserve_paid_renewal(db,payment_id,subscription_id,owner,old_ms,target_ms,tariff_id,paid_days,paid,evidence=evidence)
                LOG.info("Paid renewal intent recorded sid=%s",subscription_id)
                endpoint="/panel/api/clients/update/"+quote(email,safe="")+"?inboundIds="+",".join(map(str,inbounds))
                if before["enable"]:
                    # Same absolute update for every active key, with or without a tariff transition.
                    changes={"expiryTime":target_ms}
                    if (before["totalGB"],before["limitIp"])!=(paid[2],paid[1]):
                        changes.update(totalGB=paid[2],limitIp=paid[1])
                    paid_write(api,endpoint,changes,
                        lambda:verify_paid_update(api,key,inbounds,before,used,changes),
                        stage="terms")
                else:
                    # Preserve expiry reactivation semantics; never force enable.
                    after,after_used=paid_write(api,"/panel/api/clients/bulkAdjust",
                        {"emails":[email],"addDays":adjustment},
                        lambda:verify_paid_update(api,key,inbounds,before,used,
                            {"expiryTime":target_ms},reenable=True),stage="reactivation")
                    changes={field:value for field,value in
                             {"totalGB":paid[2],"limitIp":paid[1]}.items()
                             if after[field]!=value}
                    if changes:
                        if paid[2] and after_used>=paid[2]:
                            raise ValueError("Purchased traffic cap depleted")
                        if paid_limits(db,payment_id,owner,tariff_id,paid_days)!=paid:
                            raise ValueError("Paid terms changed after expiry update")
                        paid_write(api,endpoint,changes,
                            lambda:verify_paid_update(api,key,inbounds,after,after_used,changes),
                            stage="limits")
                LOG.info("Paid renewal panel confirmed sid=%s",subscription_id)
            else:
                reply=api._request("POST","/panel/api/clients/bulkAdjust",
                                   {"emails":[email],"addDays":adjustment},retries=1)
                if (not reply or reply.get("success") is not True
                        or (reply.get("obj") or {}).get("adjusted")!=1):
                    raise ValueError("Renewal not confirmed; manual reconciliation required")
                after,after_ids,after_used=client_state(api,email,uid,subid)
                if (after["expiryTime"]!=target_ms or after["enable"] is not True
                        or after_ids!=inbounds or after["totalGB"]!=before["totalGB"]):
                    raise ValueError("Renewal not confirmed; manual reconciliation required")
                if auto is not None and (type(after.get("limitIp")) is not int
                        or after["limitIp"]!=before["limitIp"] or type(after_used) is not int
                        or after_used<used):
                    raise ValueError("Automatic renewal IP limit or usage changed")
            new_end=next_end(end,old_ms,target_ms)
            with db:
                if paid is not None and paid_limits(db,payment_id,owner,tariff_id,paid_days)!=paid:
                    raise ValueError("Paid terms changed during renewal")
                updated=db.execute("""
                    UPDATE subscriptions SET end_date=?,tariff_id=COALESCE(?,tariff_id)
                     WHERE id=? AND end_date=? AND xui_client_uid=? AND xui_subid=?
                       AND server_id=? AND telegram_id=? AND is_active=1 AND managed_by_vpn4us=1
                       AND EXISTS(SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0)
                       AND EXISTS(SELECT 1 FROM servers WHERE id=? AND is_active=1)
                """,(new_end.isoformat(),tariff_id,subscription_id,end,uid,subid,
                     server_id,owner,owner,server_id))
                if updated.rowcount!=1:
                    raise ValueError("Subscription changed during renewal; reconciliation required")
                from tariff_visibility import disable_special_auto_renew
                disable_special_auto_renew(db,subscription_id,tariff_id)
                record(db,subscription_id,new_end.isoformat(),target_ms,"renewal")
                if paid is not None:
                    store_paid_limits(db,subscription_id,paid,paid_days)
                    finished=db.execute("""UPDATE restricted_paid_renewal_ops
                        SET state='local_done',updated_at=CURRENT_TIMESTAMP
                        WHERE payment_id=? AND subscription_id=? AND state='prepared'
                          AND original_expiry_ms=? AND target_expiry_ms=?""",
                        (payment_id,subscription_id,old_ms,target_ms))
                    if finished.rowcount!=1:
                        raise ValueError("Paid renewal journal changed")
                if operation_id is not None:
                    (bonus_complete if bonus is not None else complete)(db,operation_id,subscription_id,server_id,inbounds)
        except Exception as exc:
            if paid is not None:
                LOG.error("Paid renewal requires review sid=%s error=%s",subscription_id,type(exc).__name__)
            if operation_id is not None:
                try:
                    (bonus_review if bonus is not None else review)(path,operation_id)
                except Exception:
                    # The durable reserved row already blocks retries.
                    pass
            raise
        return new_end


def expiry_presentation(end_date, *, now=None,path=None,subscription_id=None):
    if end_date == "":
        return True, "Бессрочно", "Без ограничения срока"
    from date_display import subscription_display_end
    normalized=subscription_display_end(path,subscription_id,end_date)
    end=datetime.fromisoformat(normalized)
    if now is not None and end.tzinfo is not None and now.tzinfo is None:
        now=now.astimezone(end.tzinfo)
    if now is None:
        now=datetime.now(end.tzinfo)
    seconds=(end-now).total_seconds()
    if seconds<=0:
        return False,end.strftime("%d.%m.%Y"),"Срок действия истёк"
    return True,end.strftime("%d.%m.%Y"),("Менее суток" if seconds<86400 else f"{int(seconds//86400)} дн.")


def display_key_name(email):
    """Display only: retain exact 3x-ui identity in storage and API calls."""
    if not email:
        return "Без имени"
    return email[5:] if email.startswith("user_") and len(email)>5 else email


def key_button_label(email, end_date, *, active=True,path=None,subscription_id=None):
    try:
        current, date, _ = expiry_presentation(end_date,path=path,subscription_id=subscription_id)
        term = ("до " if current else "истёк ") + date if end_date else date
    except (ValueError, TypeError):
        current, term = False, "срок неизвестен"
    return f"{'✅' if current and active else '❌'} {display_key_name(email)} · {term}"


def owned_key_names(path, owner):
    """Presentation only: never expose another owner's panel names."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)) as db:
        return {sid: email or "Без имени" for sid,email in db.execute(
            "SELECT id,xui_email FROM subscriptions WHERE telegram_id=?", (owner,))}


def renewable_subscriptions(path, owner, subscription_id=None):
    """Only locally managed, unblocked keys; expiration is not a block."""
    sql="""SELECT s.id,s.end_date,t.name FROM subscriptions s
        JOIN users u ON u.telegram_id=s.telegram_id
        JOIN servers v ON v.id=s.server_id
        JOIN tariffs t ON t.id=s.tariff_id
        WHERE s.telegram_id=? AND s.is_active=1 AND s.managed_by_vpn4us=1
          AND u.is_blocked=0 AND v.is_active=1 AND s.end_date<>''"""
    params=[owner]
    if subscription_id is not None:
        sql+=" AND s.id=?"
        params.append(subscription_id)
    sql+=" ORDER BY s.end_date DESC,s.id DESC"
    with closing(sqlite3.connect(path)) as db:
        from auto_renewal import pending
        from refund_access import blocks_renewal
        return [row for row in db.execute(sql,params).fetchall()
                if not pending(db,row[0]) and not blocks_renewal(db,row[0])]


def renewal_tariff(path, tariff_id):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("""SELECT id,name,price_rub,duration_days,traffic_gb,ip_limit
          FROM tariffs WHERE id=? AND is_active=1 AND price_rub>0 AND duration_days>0 AND lower(trim(name))<>'admin tariff'""",
          (tariff_id,)).fetchone()
