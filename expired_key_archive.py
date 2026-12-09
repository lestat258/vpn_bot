"""Grace-period cleanup: archive only proven, disabled, restorable entitlements.

Never delete a DB subscription. Keep traffic in the panel. Every remote deletion
has a durable journal entry before the request; ambiguous effects are held.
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
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from admin_key_removal import configured_servers, absent_on_panel, verify_memberships
from admin_key_edit import assert_supported
from subscription_expiry_evidence import reference,require_reference,candidates as possible_epochs
from expired_key_restore import FIELDS, OPTIONAL_FIELDS, client_options, options_match, snapshot_payload, state
from inbound_policy import select_for_restore, dynamic_enabled
from lifecycle_sync import eligible, setting, tx, table_exists
from subscription_renewal import renewal_lock, DAY_MS

LOG=logging.getLogger(__name__)
DEFAULT_GRACE_DAYS=7
INTERVAL_SECONDS=86400
MAX_DELETIONS=25


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS expired_archive_history(
        id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
        original_end TEXT NOT NULL, payment_id TEXT NOT NULL, target_end TEXT NOT NULL,
        archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE TABLE IF NOT EXISTS expired_archive_reports(
        id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        report_json TEXT NOT NULL)""")


def grace_days(db):
    raw=setting(db,"expired_archive_delay_days")
    if raw is None:
        return DEFAULT_GRACE_DAYS
    if not isinstance(raw,str) or not raw.isascii() or not raw.isdigit() or not 1<=int(raw)<=365:
        raise ValueError("Invalid archive grace period")
    return int(raw)


def activated(db):
    return (os.environ.get("VPN4US_LIFECYCLE_ARCHIVE_ACTIVATED")=="1"
            and setting(db,"expired_archive_enabled")=="true")


def facts(db,sid,owner,now):
    key,ids,limits,previous=eligible(db,sid,owner)
    delay=grace_days(db)
    expiry=require_reference(db,sid,key["end_date"])
    if not key["end_date"] or expiry<=0 or expiry+delay*DAY_MS>now:
        raise ValueError("Grace period not complete or unlimited")
    if key["auto_renew"]!=0:
        raise ValueError("Automatic renewal still requested")
    if state(db,sid) not in (None,"restored"):
        raise ValueError("Archive operation already exists")
    # Identity-proven legacy rows are deliberately not promoted here.
    if not db.execute("SELECT 1 FROM tariffs WHERE is_active=1 AND price_rub>0 AND duration_days>0 AND lower(trim(name))<>'admin tariff' LIMIT 1").fetchone():
        raise ValueError("No purchasable restoration tariff")
    return key,ids,limits,previous,configured_servers(db),delay,expiry


# Reject unsupported nondefault settings. Do not silently drop fields that affect
# authentication, routing, renewal, devices or subscription composition.
EMPTY_FIELDS={"password","auth","reverse","clientHostRuleIds","wireguardDevices",
    "wgDeviceLimit","privateKey","publicKey","allowedIPs","preSharedKey","keepAlive",
    "forwardedPorts","secret","adTag","resetDay","resetWeekday","resetMax"}
META_FIELDS={"uuid","createdAt","updatedAt","created_at","updated_at","id",
    "trafficReset","trafficResetDay"}


def empty(value):
    return value is None or value is False or value=="" or value==0 or value==[] or value=={}


LEGACY_TRAFFIC_FIELDS={"auth","password","group"}


def legacy_options(raw):
    options={field:raw[field] for field in LEGACY_TRAFFIC_FIELDS
             if field in raw and not empty(raw[field])}
    if any(not isinstance(value,str) for value in options.values()):
        raise ValueError("Invalid legacy client options")
    return options


def read_snapshot(api,key,ids,limits,previous,expiry,*,enabled=False,allow_legacy_traffic=False,validate_catalog=None):
    reply=api._request("GET","/panel/api/clients/get/"+quote(key["xui_email"],safe=""),retries=1)
    if not isinstance(reply,dict) or reply.get("success") is not True:
        raise ValueError("Client unavailable")
    obj=reply.get("obj")
    if not isinstance(obj,dict) or not isinstance(obj.get("client"),dict):
        raise ValueError("Incomplete client record")
    if ("externalLinks" not in obj or "tunnelAllowedIPs" not in obj
        or not empty(obj["externalLinks"]) or not empty(obj["tunnelAllowedIPs"])):
        raise ValueError("External subscription links or tunnel options require review")
    raw=obj["client"]
    if set(raw)-set(FIELDS)-EMPTY_FIELDS-META_FIELDS:
        raise ValueError("Unrecognized client settings")
    if allow_legacy_traffic and not enabled:
        raise ValueError("Traffic-only inspection requires an enabled client")
    allowed=LEGACY_TRAFFIC_FIELDS
    custom=client_options(raw)
    per_inbound={}
    if any(not empty(raw.get(field)) for field in EMPTY_FIELDS-allowed):
        raise ValueError("Custom client options require review")
    if raw.get("trafficReset") not in ("never","",None) or raw.get("trafficResetDay") not in (0,1,None):
        raise ValueError("Traffic reset policy requires review")
    if raw.get("reset")!=0 or raw.get("limitHwid")!=0:
        raise ValueError("Custom renewal or HWID settings")
    if not all(field in raw for field in FIELDS if field!="id"):
        raise ValueError("Missing client settings")
    identity=raw.get("uuid") or raw.get("id")
    if identity!=key["xui_client_uid"] or (isinstance(raw.get("id"),str) and raw["id"]!=identity):
        raise ValueError("UUID mismatch")
    if raw["email"]!=key["xui_email"] or raw["subId"]!=key["xui_subid"]:
        raise ValueError("Client identity mismatch")
    actual_ids=obj.get("inboundIds")
    if not isinstance(actual_ids,list) or any(type(i) is not int for i in actual_ids) or tuple(sorted(actual_ids))!=ids:
        raise ValueError("Client membership mismatch")
    used=obj.get("usedTraffic")
    if type(used) is not int or used<0 or (previous is not None and used+1<round(previous*1024**3)):
        raise ValueError("Unconfirmed traffic")
    updated=raw.get("updatedAt",raw.get("updated_at"))
    if (raw["enable"] is not enabled or type(raw["expiryTime"]) is not int or abs(raw["expiryTime"]-expiry)>1
        or (not enabled and (type(updated) is not int or updated<expiry))):
        raise ValueError("Expiry disable not confirmed")
    if (raw["totalGB"],raw["limitIp"])!=limits:
        raise ValueError("Panel limits differ from stored terms")
    if type(raw["tgId"]) is not int or raw["tgId"]<0:
        raise ValueError("Invalid Telegram binding")
    saved={field:raw[field] for field in FIELDS if field!="id"}
    saved["id"]=identity
    if not allow_legacy_traffic:
        saved.update({field:custom[field] for field in OPTIONAL_FIELDS if field in custom})
    archive={"client_json":json.dumps(saved,sort_keys=True),"inbound_ids_json":json.dumps(list(ids)),
             "used_bytes":used}
    validation=dict(archive)
    if allow_legacy_traffic and "group" in custom:
        validation["client_json"]=json.dumps(dict(saved,group=""),sort_keys=True)
    snapshot_payload(key,validation,ids,expiry,enabled=enabled)
    rows=api.get_inbounds(use_cache=False)
    verify_memberships(rows,key,ids)
    if validate_catalog is not None:
        validate_catalog(rows)
    for row in rows:
        if row["id"] not in ids:
            continue
        if type(row.get("enable")) is not bool or (not dynamic_enabled() and row["enable"] is not True):
            raise ValueError("Inbound unavailable for restoration")
        settings=row["settings"]
        if isinstance(settings,str):
            settings=json.loads(settings)
        item=next(c for c in settings["clients"] if c.get("email")==key["xui_email"])
        for field in ("expiryTime","totalGB","limitIp","enable"):
            if type(item.get(field)) is not type(saved[field]) or item[field]!=saved[field]:
                raise ValueError("Inconsistent inbound terms")
        if item.get("flow","")!=saved["flow"]:
            raise ValueError("Per-inbound flow differs")
        if allow_legacy_traffic:
            options=legacy_options(item)
            if options:
                per_inbound[row["id"]]=options
        elif not options_match(item,raw,inbound=True):
            raise ValueError("Inconsistent inbound client options")
        if any(not empty(item.get(field)) for field in EMPTY_FIELDS-allowed):
            raise ValueError("Custom inbound client options")
        if set(item)-set(FIELDS)-EMPTY_FIELDS-META_FIELDS:
            raise ValueError("Unknown inbound client options")
        if item.get("trafficReset") not in ("never","",None) or item.get("trafficResetDay") not in (0,1,None):
            raise ValueError("Custom inbound traffic reset")
    if allow_legacy_traffic and (custom or per_inbound):
        # Never return a restorable payload or persist custom credentials.
        option_digest=hashlib.sha256(json.dumps(
            [saved,custom,per_inbound],sort_keys=True).encode()).hexdigest()
        return {"used_bytes":used,"traffic_only":True,"option_digest":option_digest}
    return archive


def archive_one(path,sid,owner,api_factory,*,apply=False,clock=None,preview=False,expected_preview=None):
    now=(clock or (lambda:time.time_ns()//1000000))()
    with renewal_lock(path,sid):
        with closing(sqlite3.connect(path,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            original=facts(db,sid,owner,now)
        key,ids,limits,previous,servers,delay,expiry=original
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            assert_supported(api)
            saved=read_snapshot(api,key,ids,limits,previous,expiry)
            if tuple(sorted(select_for_restore(path,key["server_id"],api.get_inbounds(use_cache=False),ids)))!=ids:
                raise ValueError("Restoration policy differs")
            for server_id,url,token,_ in servers:
                if not url or not token:
                    raise ValueError("Panel configuration incomplete")
                if server_id==key["server_id"]:
                    continue
                other=api_factory(url=url,api_token=token)
                try:
                    absent_on_panel(other,key,())
                finally:
                    other.session.close()
            # Fresh independent sample immediately before registering deletion.
            if read_snapshot(api,key,ids,limits,previous,expiry)!=saved:
                raise ValueError("Client changed during preview")
            with tx(path) as db:
                if facts(db,sid,owner,now)!=original:
                    raise ValueError("Subscription changed")
                receipt={"fingerprint":hashlib.sha256(json.dumps([original,saved],sort_keys=True,default=str).encode()).hexdigest(),
                         "subscription_id":sid,"end":key["end_date"],"grace_days":delay,"used_bytes":saved["used_bytes"]}
                if preview:
                    return receipt
                if expected_preview is not None and receipt!=expected_preview:
                    raise ValueError("Preview changed")
                if not apply or not activated(db):
                    return "WOULD_ARCHIVE"
                existing=db.execute("SELECT state,original_end,payment_id,target_end FROM expired_key_archives WHERE subscription_id=?",(sid,)).fetchone()
                if existing:
                    if existing[0]!="restored" or not all(existing[1:]):
                        raise ValueError("Previous archive requires review")
                    db.execute("""INSERT INTO expired_archive_history(subscription_id,original_end,payment_id,target_end)
                        VALUES(?,?,?,?)""",(sid,*tuple(existing[1:])))
                    db.execute("DELETE FROM expired_key_archives WHERE subscription_id=? AND state='restored'",(sid,))
                db.execute("""INSERT INTO expired_key_archives(subscription_id,telegram_id,server_id,original_end,
                    client_json,inbound_ids_json,used_bytes,state) VALUES(?,?,?,?,?,?,?,'archiving')""",
                    (sid,owner,key["server_id"],key["end_date"],saved["client_json"],saved["inbound_ids_json"],saved["used_bytes"]))
            try:
                reply=api._request("POST","/panel/api/clients/del/"+quote(key["xui_email"],safe="")+"?keepTraffic=1",retries=1)
                if not isinstance(reply,dict) or reply.get("success") is not True:
                    raise ValueError("Deletion unconfirmed")
                # Any pending node propagation needs manual reconciliation.
                if isinstance(reply.get("obj"),dict) and any(reply["obj"].get(k) for k in ("pendingNode","pendingNodes","pendingNodeSync")):
                    raise ValueError("Node propagation pending")
                absent_on_panel(api,key,ids)
                with tx(path) as db:
                    from admin_key_removal import target
                    if target(db,sid,owner)!=(key,ids) or configured_servers(db)!=servers:
                        raise ValueError("Identity changed after archive")
                    if db.execute("""UPDATE expired_key_archives SET state='archived',updated_at=CURRENT_TIMESTAMP
                        WHERE subscription_id=? AND state='archiving'""",(sid,)).rowcount!=1:
                        raise ValueError("Archive journal changed")
                    # Keep the original subscription, link, tariff and payment history.
                    db.execute("UPDATE subscriptions SET traffic_used_gb=? WHERE id=?",
                               (saved["used_bytes"]/1024**3,sid))
                return "ARCHIVED"
            except Exception:
                with tx(path) as db:
                    db.execute("""UPDATE expired_key_archives SET state='review',updated_at=CURRENT_TIMESTAMP
                        WHERE subscription_id=? AND state='archiving'""",(sid,))
                return "ARCHIVE_REVIEW"
        finally:
            api.session.close()


def run_cycle(path,api_factory=None,*,apply=False,clock=None):
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    now=(clock or (lambda:time.time_ns()//1000000))()
    with Path(path).with_name(".expired-archive.lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status":"BUSY"}
        with closing(sqlite3.connect(path)) as db:
            delay=grace_days(db)
            enabled=apply and activated(db)
            rows=db.execute("""SELECT id,telegram_id,end_date FROM subscriptions
                WHERE is_active=1 AND managed_by_vpn4us=1 AND auto_renew=0 AND end_date<>''
                ORDER BY end_date,id""").fetchall()
            candidates=[]
            unresolved=[]
            for sid,owner,end in rows:
                try:
                    if state(db,sid) not in (None,"restored"):
                        continue
                    expiry=reference(db,sid,end)
                    if expiry is None:
                        if min(possible_epochs(end))+delay*DAY_MS<=now:
                            unresolved.append(sid)
                    elif expiry+delay*DAY_MS<=now:
                        candidates.append((sid,owner))
                except (ValueError,TypeError,OverflowError):
                    unresolved.append(sid)
        details=[{"subscription_id":sid,"status":"EXPIRY_TIME_UNVERIFIED"} for sid in unresolved]
        attempts=0
        for sid,owner in candidates:
            if enabled and attempts>=MAX_DELETIONS:
                status="DEFERRED"
            else:
                try:
                    status=archive_one(path,sid,owner,api_factory,apply=enabled,clock=clock)
                except Exception:
                    status="HELD_OR_UNVERIFIED"
                if status in ("ARCHIVED","ARCHIVE_REVIEW"):
                    attempts+=1
            details.append({"subscription_id":sid,"status":status})
        report={"status":"OK","mode":"APPLY" if enabled else "PREVIEW","grace_days":delay,
                "counts":dict(Counter(r["status"] for r in details)),"subscriptions":details}
        with tx(path) as db:
            ensure_schema(db)
            db.execute("INSERT INTO expired_archive_reports(report_json) VALUES(?)",(json.dumps(report),))
            db.execute("DELETE FROM expired_archive_reports WHERE id NOT IN (SELECT id FROM expired_archive_reports ORDER BY id DESC LIMIT 90)")
        return report


async def worker(path,*,interval=None):
    while True:
        try:
            report=await asyncio.to_thread(run_cycle,path,apply=True)
            LOG.info("Expiry archive: mode=%s counts=%s",report.get("mode"),report.get("counts",{}))
        except Exception as exc:
            LOG.warning("Expiry archive unavailable: %s",type(exc).__name__)
        from sync_admin import intervals
        await asyncio.sleep(interval if interval is not None else intervals(path)[2]*3600)
