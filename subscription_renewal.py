"""Renewal through the identity-preserving 3x-ui v3.11 bulkAdjust API.
Never force enable. Direct panel-only blocks after expiry cannot be
distinguished from quota enforcement by this API version.
"""
import fcntl
import logging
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
def renewal_lock(path, subscription_id):
    if type(subscription_id) is not int or subscription_id<=0:
        raise ValueError("Invalid subscription")
    lock_path=Path(path).with_name(f".renew-{subscription_id}.lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield


def paid_limits(db, payment_id, owner, tariff_id, days):
    """The frozen terms of the verified order, not the current tariff catalog."""
    from expired_key_restore import paid_claim
    from manual_key_terms import validate_terms, require_schema
    from vpn_creation_guard import gb_to_bytes
    paid_claim(db,payment_id,owner,tariff_id,days)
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


def restricted_paid_snapshot(path, sid, owner, payment_id, paid, end, expiry, api, api_factory):
    """Payment execution requires an exact registered order, never a checkout preview."""
    if not isinstance(payment_id,str) or not payment_id:
        raise ValueError("Explicit paid renewal binding required")
    return _restricted_snapshot(path,sid,owner,payment_id,paid,end,expiry,api,api_factory)


def _restricted_snapshot(path, sid, owner, payment_id, paid, end, expiry, api, api_factory):
    """Read-only shared proof. None payment ID is used only before checkout."""
    from historical_key_attestation import candidate, confirmed_target, traffic_only, table
    from dynamic_memberships import _observe, _other_panels, _member_records
    from admin_key_removal import blocked as removed, configured_servers
    from admin_key_edit import blocked as edited, assert_supported
    from lifecycle_sync import membership_held
    from referral_redemption import pending as bonus_pending
    from refund_access import blocks_renewal
    from expired_key_archive import read_snapshot
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=15)) as check:
        check.row_factory=sqlite3.Row
        if not traffic_only(check,sid) or (table(check,"historical_key_attestations") and check.execute(
            "SELECT 1 FROM historical_key_attestations WHERE subscription_id=?",(sid,)).fetchone()):
            raise ValueError("Restricted historical proof required")
        key,ids=candidate(check,sid,owner)
        if confirmed_target(check,sid,owner,allow_traffic_only=True)!=(key,ids):
            raise ValueError("Historical proof mismatch")
        if (key["is_active"]!=1 or key["end_date"]!=end or membership_held(check,sid)
                or removed(check,sid) or edited(check,sid) or bonus_pending(check,sid)
                or blocks_renewal(check,sid) or not check.execute(
                "SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone()):
            raise ValueError("Restricted key held or unavailable")
        if payment_id is not None and not check.execute("""SELECT 1 FROM manual_renewal_attempts m
            JOIN checkout_terms c ON c.checkout_id=m.checkout_id
            WHERE c.payment_id=? AND c.telegram_id=? AND m.telegram_id=?
              AND m.subscription_id=? AND m.state='registered'""",
            (payment_id,owner,owner,sid)).fetchone():
            raise ValueError("Explicit paid renewal binding required")
        previous=check.execute("SELECT traffic_used_gb FROM subscriptions WHERE id=?",(sid,)).fetchone()[0]
        if not isinstance(previous,(int,float)) or previous<0:
            raise ValueError("Historical traffic unconfirmed")
        servers=configured_servers(check)
    assert_supported(api)
    client,actual,used,rows,visible=_observe(api,key)
    if (actual!=ids or not set(ids)&visible or not client["enable"]
            or client["expiryTime"]!=expiry
            or (client["totalGB"],client["limitIp"])!=(paid[2],paid[1])
            or (paid[2] and used>=paid[2])):
        raise ValueError("Restricted renewal requires unchanged active terms and visible membership")
    saved=read_snapshot(api,key,ids,(paid[2],paid[1]),max(previous,used/1024**3),
                        expiry,enabled=True,allow_legacy_traffic=True)
    if not saved.get("traffic_only"):
        raise ValueError("Restricted options require renewed confirmation")
    _other_panels(key,servers,api_factory)
    second,second_ids,second_used,second_rows,second_visible=_observe(api,key)
    def stable(record):
        return {k:v for k,v in record.items() if k not in ("expiryTime","updatedAt","updated_at")}
    members=_member_records(rows,key,ids)
    second_members=_member_records(second_rows,key,ids)
    if (second_ids!=ids or not set(ids)&second_visible or second_used<used
            or second["expiryTime"]!=expiry or stable(second)!=stable(client)
            or second_members!=members):
        raise ValueError("Restricted key changed during verification")
    return key,ids,stable(second),{i:stable(v) for i,v in second_members.items()},second_used


def restricted_checkout_preflight(path, sid, owner, tariff_id, api_factory=None, *, clock=None):
    """Read-only eligibility for the narrow historical renewal path, before invoice creation.
    Caller holds the subscription lock. Returns frozen candidate terms or None for other keys.
    """
    from historical_key_attestation import traffic_only, confirmed_target
    from inbound_policy import dynamic_enabled
    from subscription_expiry_evidence import matches
    from manual_key_terms import validate_terms, require_schema
    from vpn_creation_guard import gb_to_bytes
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        db.row_factory=sqlite3.Row
        if not traffic_only(db,sid):
            return None
        if not dynamic_enabled():
            raise ValueError("Restricted historical renewal unavailable")
        restricted_renewal_hold(db,sid,None)
        require_schema(db)
        key,ids=confirmed_target(db,sid,owner,allow_traffic_only=True)
        terms=db.execute("""SELECT duration_days,traffic_gb,ip_limit FROM tariffs
            WHERE id=? AND is_active=1 AND price_rub>0 AND duration_days>0
                AND lower(trim(name))<>'admin tariff'""",(tariff_id,)).fetchone()
        if not terms:
            raise ValueError("Renewal tariff unavailable")
        days,traffic,ip=validate_terms(*terms)
        paid=(traffic,ip,gb_to_bytes(traffic))
        if api_factory is None:
            from xui_client import XUIClient
            api_factory=XUIClient
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            before,actual,_=client_state(api,key["xui_email"],key["xui_client_uid"],key["xui_subid"])
            now=(clock or (lambda:time.time_ns()//1000000))()
            expiry=before["expiryTime"]
            if (not before["enable"] or expiry<=now or actual!=ids
                    or not matches(db,sid,key["end_date"],expiry,allow_legacy=True)):
                raise ValueError("Restricted key expiry or membership unavailable")
            _restricted_snapshot(path,sid,owner,None,paid,key["end_date"],expiry,api,api_factory)
            return days,traffic,ip
        finally:
            api.session.close()


def restricted_renewal_hold(db, sid, payment_id):
    """Do not extend a key again while a recorded restricted write is unresolved."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='restricted_paid_renewal_ops'").fetchone():
        return
    if db.execute("""SELECT 1 FROM restricted_paid_renewal_ops r
        LEFT JOIN payment_processing p ON p.payment_id=r.payment_id
        WHERE r.subscription_id=? AND (r.payment_id=? OR r.state='prepared'
             OR COALESCE(p.vpn_state,'')<>'done') LIMIT 1""",(sid,payment_id)).fetchone():
        raise ValueError("Restricted paid renewal awaits reconciliation")


def reserve_restricted_renewal(db, payment_id, sid, owner, old_ms, target_ms):
    """Persist the exact external intent before the single expiry write."""
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS restricted_paid_renewal_ops(
            payment_id TEXT PRIMARY KEY, subscription_id INTEGER NOT NULL,
            telegram_id INTEGER NOT NULL, original_expiry_ms INTEGER NOT NULL,
            target_expiry_ms INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('prepared','local_done')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        restricted_renewal_hold(db,sid,payment_id)
        db.execute("""INSERT INTO restricted_paid_renewal_ops
            (payment_id,subscription_id,telegram_id,original_expiry_ms,target_expiry_ms,state)
            VALUES(?,?,?,?,?,'prepared')""",(payment_id,sid,owner,old_ms,target_ms))


def confirm_restricted_write(readback, *, delays=(0,0.3,1,2)):
    """Repeat verification only. A missing/negative write reply is not proof of no effect."""
    last=None
    for attempt, delay in enumerate(delays,1):
        if delay:
            time.sleep(delay)
        try:
            return readback()
        except Exception as exc:
            last=exc
            # Only stage, exception class and attempt; never client payloads.
            LOG.warning("Restricted renewal readback attempt=%s error=%s",attempt,type(exc).__name__)
    raise ValueError("Restricted renewal outcome requires reconciliation") from last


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
        restricted_renewal_hold(db,subscription_id,payment_id)
        if blocks_renewal(db,subscription_id):
            raise ValueError("Subscription is blocked for renewal by a refund")
        if pending(db,subscription_id):
            raise ValueError("Automatic renewal awaits reconciliation")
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
        paid=paid_limits(db,payment_id,owner,tariff_id,paid_days) if payment_id is not None else None
        expected=tuple(r[0] for r in db.execute("""
            SELECT inbound_id FROM subscription_inbound_memberships
             WHERE subscription_id=? AND server_id=? ORDER BY inbound_id
        """,(subscription_id,server_id)))
        api=api_factory(url=url,api_token=token)
        from inbound_policy import dynamic_enabled
        restricted=None
        if dynamic_enabled():
            # Refuse an unlimited or unproven entitlement before any membership write.
            from subscription_expiry_evidence import matches
            candidate,_,_=client_state(api,email,uid,subid,allow_unattached=True)
            if candidate["expiryTime"]<=0 or not matches(db,subscription_id,end,candidate["expiryTime"],allow_legacy=auto is None):
                raise ValueError("Local and panel subscription require reconciliation")
            from historical_key_attestation import traffic_only
            if payment_id is not None and traffic_only(db,subscription_id):
                if not candidate["enable"] or candidate["expiryTime"]<=now_ms():
                    raise ValueError("Restricted historical renewal requires an enabled unexpired key")
                restricted=restricted_paid_snapshot(path,subscription_id,owner,payment_id,paid,end,
                                                    candidate["expiryTime"],api,api_factory)
            else:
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
            if restricted is not None:
                if not before["enable"] or old_ms<=now or (before["totalGB"],before["limitIp"])!=(paid[2],paid[1]):
                    raise ValueError("Restricted key terms changed")
                # Absolute, expiry-only update. Never attach, change limits or force enable.
                changes={"expiryTime":target_ms}
                fresh=restricted_paid_snapshot(path,subscription_id,owner,payment_id,paid,end,old_ms,api,api_factory)
                if fresh[:4]!=restricted[:4] or fresh[4]<restricted[4]:
                    raise ValueError("Restricted key changed before renewal")
                if paid_limits(db,payment_id,owner,tariff_id,paid_days)!=paid:
                    raise ValueError("Paid terms changed before restricted renewal")
                endpoint="/panel/api/clients/update/"+quote(email,safe="")+"?inboundIds="+",".join(map(str,inbounds))
                reserve_restricted_renewal(db,payment_id,subscription_id,owner,old_ms,target_ms)
                LOG.info("Restricted renewal intent recorded sid=%s",subscription_id)
                try:
                    reply=api._request("POST",endpoint,changes,retries=1)
                    if not isinstance(reply,dict) or reply.get("success") is not True:
                        LOG.warning("Restricted renewal write acknowledgment unconfirmed")
                except Exception as exc:
                    LOG.warning("Restricted renewal write acknowledgment error=%s",type(exc).__name__)
                # Never resend the POST. Even a negative reply may follow a committed write.
                def readback():
                    verify_paid_update(api,key,inbounds,before,used,changes)
                    after=restricted_paid_snapshot(path,subscription_id,owner,payment_id,paid,end,target_ms,api,api_factory)
                    if after[:4]!=fresh[:4] or after[4]<fresh[4]:
                        raise ValueError("Restricted renewal changed historical settings")
                    return after
                confirm_restricted_write(readback)
                LOG.info("Restricted renewal panel confirmation sid=%s",subscription_id)
            elif paid is not None and before["enable"] and (before["totalGB"],before["limitIp"])!=(paid[2],paid[1]):
                # Active tariff transition: one absolute write; never add days twice.
                changes={"expiryTime":target_ms,"totalGB":paid[2],"limitIp":paid[1]}
                endpoint="/panel/api/clients/update/"+quote(email,safe="")+"?inboundIds="+",".join(map(str,inbounds))
                reply=api._request("POST",endpoint,changes,retries=1)
                if not isinstance(reply,dict) or reply.get("success") is not True:
                    raise ValueError("Paid renewal outcome unconfirmed")
                verify_paid_update(api,key,inbounds,before,used,changes)
            else:
                reply=api._request("POST","/panel/api/clients/bulkAdjust",
                                   {"emails":[email],"addDays":adjustment},retries=1)
                if (not reply or reply.get("success") is not True
                        or (reply.get("obj") or {}).get("adjusted")!=1):
                    raise ValueError("Renewal not confirmed; manual reconciliation required")
                if paid is None:
                    after,after_ids,after_used=client_state(api,email,uid,subid)
                    if (after["expiryTime"]!=target_ms or after["enable"] is not True
                            or after_ids!=inbounds or after["totalGB"]!=before["totalGB"]):
                        raise ValueError("Renewal not confirmed; manual reconciliation required")
                    if auto is not None and (type(after.get("limitIp")) is not int
                            or after["limitIp"]!=before["limitIp"] or type(after_used) is not int
                            or after_used<used):
                        raise ValueError("Automatic renewal IP limit or usage changed")
                else:
                    # Keep the existing expiry reactivation rules. Never force enable.
                    after,after_used=verify_paid_update(api,key,inbounds,before,used,
                        {"expiryTime":target_ms},reenable=not before["enable"])
                    changes={field:value for field,value in
                             {"totalGB":paid[2],"limitIp":paid[1]}.items()
                             if after[field]!=value}
                    if changes:
                        if paid[2] and after_used>=paid[2]:
                            raise ValueError("Purchased traffic cap depleted")
                        if paid_limits(db,payment_id,owner,tariff_id,paid_days)!=paid:
                            raise ValueError("Paid terms changed after expiry update")
                        endpoint="/panel/api/clients/update/"+quote(email,safe="")+"?inboundIds="+",".join(map(str,inbounds))
                        reply=api._request("POST",endpoint,changes,retries=1)
                        if not isinstance(reply,dict) or reply.get("success") is not True:
                            raise ValueError("Paid limit update outcome unconfirmed")
                        verify_paid_update(api,key,inbounds,after,after_used,changes)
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
                record(db,subscription_id,new_end.isoformat(),target_ms,"renewal")
                if paid is not None:
                    store_paid_limits(db,subscription_id,paid,paid_days)
                if restricted is not None:
                    finished=db.execute("""UPDATE restricted_paid_renewal_ops
                        SET state='local_done',updated_at=CURRENT_TIMESTAMP
                        WHERE payment_id=? AND subscription_id=? AND state='prepared'
                          AND original_expiry_ms=? AND target_expiry_ms=?""",
                        (payment_id,subscription_id,old_ms,target_ms))
                    if finished.rowcount!=1:
                        raise ValueError("Restricted renewal journal changed")
                if operation_id is not None:
                    (bonus_complete if bonus is not None else complete)(db,operation_id,subscription_id,server_id,inbounds)
        except Exception as exc:
            if restricted is not None:
                LOG.error("Restricted renewal requires review sid=%s error=%s",subscription_id,type(exc).__name__)
            if operation_id is not None:
                try:
                    (bonus_review if bonus is not None else review)(path,operation_id)
                except Exception:
                    # The durable reserved row already blocks retries.
                    pass
            raise
        return new_end


def expiry_presentation(end_date, *, now=None):
    if end_date == "":
        return True, "Бессрочно", "Без ограничения срока"
    end=datetime.fromisoformat(end_date)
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


def key_button_label(email, end_date, *, active=True):
    try:
        current, date, _ = expiry_presentation(end_date)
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
