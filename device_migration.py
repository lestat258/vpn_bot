"""Read-only migration plans and a lab-only acceptance write.

Production application intentionally absent: 3x-ui v3.12.0 trims excess
registrations atomically on a limit write, but offers no compare-and-set
on registry contents. Previews never imply that race is impossible.
"""
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from admin_key_edit import eligible, assert_supported, verified_state, blocked
from subscription_traffic import target, lab_http_allowed
from subscription_devices import parse_devices, verified_limit
from subscription_renewal import renewal_lock
from manual_key_terms import is_admin_tariff
from tariff_visibility import special
from subscription_expiry_evidence import matches
from expired_key_restore import blocks_membership_sync
from services.xui_client import XUIClient

LAB_PATH=Path("/var/lib/vpn4us-test/data/data.db")
LAB_PANEL="http://127.0.0.1:18253/vpn4us-lab"


def local(path,sid,owner):
    identity=target(path,sid,owner)
    if identity is None:
        raise ValueError("Unverified owner")
    with closing(sqlite3.connect(path,timeout=5)) as db:
        db.row_factory=sqlite3.Row
        key,ids=eligible(db,sid,owner)
        tariff=db.execute("SELECT name FROM tariffs WHERE id=?",(key["tariff_id"],)).fetchone()
        scope=special(db,key["tariff_id"])
        from tariff_device_limits import issued_unlimited
        if not tariff or is_admin_tariff(tariff[0]) or (scope and scope[0]=="manual") or issued_unlimited(db,sid):
            raise ValueError("Administrative or manual tariff")
        if key["is_active"]!=1 or blocked(db,sid) or blocks_membership_sync(db,sid):
            raise ValueError("Inactive or pending operation")
        if (key["xui_email"],key["xui_client_uid"],key["xui_subid"])!=identity[:3]:
            raise ValueError("Identity changed")
    return key,ids,identity


def snapshot(path,sid,owner,*,api_factory=XUIClient):
    key,ids,identity=local(path,sid,owner)
    email,uid,subid,url,token=identity
    api=api_factory(url=url,api_token=token)
    try:
        assert_supported(api)
        before,used=verified_state(api,key,ids)
        limit=verified_limit({"success":True,"obj":{"client":before}},email,uid,subid)
        if before["expiryTime"]<=int(time.time()*1000):
            raise ValueError("Expired or unlimited subscription")
        with closing(sqlite3.connect(path,timeout=5)) as db:
            if not matches(db,sid,key["end_date"],before["expiryTime"],allow_legacy=True):
                raise ValueError("Expiry mismatch")
        devices=parse_devices(api._request("POST","/panel/api/clients/hwids/"+quote(email,safe=""),retries=1))
        after,after_used=verified_state(api,key,ids)
        if stable(before)!=stable(after) or after_used<used or local(path,sid,owner)!=(key,ids,identity):
            raise ValueError("Snapshot changed")
        return key,ids,identity,after,after_used,(limit,devices)
    finally:
        api.session.close()


def stable(client,*,ignore_limit=False):
    ignored={"updatedAt","updated_at"}
    if ignore_limit:
        ignored.add("limitHwid")
    return {k:v for k,v in client.items() if k not in ignored}


def device_set(data):
    if any(not d["stamp"] for d in data[1]):
        raise ValueError("Device identity unavailable")
    return {(d["id"],d["stamp"],d["blocked"]) for d in data[1]}


def decision(data,desired=5):
    limit,devices=data
    used=sum(not d["blocked"] for d in devices)
    if limit==desired:
        return "already"
    if limit!=0:
        return "custom"
    if used==0:
        return "no_devices"
    if used>=desired:
        return "full_or_over"
    device_set(data)
    return "candidate"


def preview(path,sid,owner):
    *_,data=snapshot(path,sid,owner)
    return {"id":sid,"limit":data[0],"registered":sum(not d["blocked"] for d in data[1]),
            "decision":decision(data)}


def lab_guard(path):
    if Path(path).resolve()!=LAB_PATH or not lab_http_allowed(path,LAB_PANEL):
        raise ValueError("TEST only")


def migrate_lab(path,sid,owner):
    lab_guard(path)
    with renewal_lock(path,sid):
        key,ids,identity,before,used,data=snapshot(path,sid,owner)
        if identity[3]!=LAB_PANEL or decision(data)!="candidate":
            raise ValueError("Not an eligible lab migration")
        previous=device_set(data)
        # One exact client, one write. Never replay a possibly committed write.
        api=XUIClient(url=identity[3],api_token=identity[4])
        try:
            api._request("POST","/panel/api/clients/bulkAdjust",
                         {"emails":[identity[0]],"limitHwid":5},retries=1)
        finally:
            api.session.close()
        key2,ids2,identity2,after,after_used,new=snapshot(path,sid,owner)
        if ((key,ids,identity)!=(key2,ids2,identity2) or new[0]!=5
                or stable(before,ignore_limit=True)!=stable(after,ignore_limit=True)
                or after_used<used or not previous<=device_set(new)):
            raise ValueError("Migration unconfirmed; inspect, do not replay")
        return {"old_limit":data[0],"new_limit":new[0],"preserved":len(previous),
                "registered":sum(not d["blocked"] for d in new[1])}

def fingerprint(sid,owner,identity,ids,client,data):
    import hashlib
    import json
    return hashlib.sha256(json.dumps([sid,owner,identity[:3],ids,stable(client),sorted(device_set(data))],
        sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()


def production_allowed(path,url):
    import os
    return (Path(path).resolve()==Path("/var/lib/vpn4us/data/data.db")
            and os.environ.get("VPN4US_PAYMENT_MODE","live")=="live"
            and url.startswith("https://"))


def limit_view(path,sid,owner):
    """Sanitized admin preview; no credentials or device fingerprints."""
    import hashlib
    import json
    from subscription_devices import device_label,app_label,date_label,safe_label
    key,ids,identity,client,used,data=snapshot(path,sid,owner)
    limit,devices=data
    count=sum(not d["blocked"] for d in devices)
    stamp=fingerprint(sid,owner,identity,ids,client,data)
    lab=Path(path).resolve()==LAB_PATH and lab_http_allowed(path,LAB_PANEL) and identity[3]==LAB_PANEL
    return {"id":sid,"owner":owner,"name":safe_label(identity[0].removeprefix("user_"),80),"limit":limit,"registered":count,
            "decision":decision(data),"fingerprint":stamp,"lab":lab,"production":production_allowed(path,identity[3]),
            "devices":[{"model":device_label(d),"app":app_label(d["app"]),
                        "last":date_label(d["last"]),"blocked":d["blocked"]} for d in devices]}


def prepare_limit(view,raw):
    """STABLE edits only for existing positive limits; decreases require headroom."""
    if not (view["lab"] or view.get("production")) or not isinstance(raw,str) or not raw.isascii() or not raw.isdecimal() or len(raw)>3:
        raise ValueError("Limit edit unavailable")
    desired=int(raw)
    old=view["limit"]
    if not 1<=desired<=100 or desired<view["registered"]:
        raise ValueError("Invalid limit")
    if old==0 and (view.get("production") or desired!=5 or view["decision"]!="candidate"):
        raise ValueError("Activation requires verified devices and free slots")
    if old>0 and desired==old:
        raise ValueError("Limit unchanged")
    if old>0 and desired<old and desired<=view["registered"]:
        raise ValueError("Decrease needs at least one free slot")
    return {"sid":view["id"],"owner":view["owner"],"fingerprint":view["fingerprint"],
            "old":old,"desired":desired,"registered":view["registered"]}


def apply_lab_plan(path,plan):
    """An explicit one-time lab operation. No live environment write path."""
    import hashlib
    import json
    lab_guard(path)
    sid,owner=plan["sid"],plan["owner"]
    with renewal_lock(path,sid):
        view=limit_view(path,sid,owner)
        if prepare_limit(view,str(plan["desired"]))!=plan:
            raise ValueError("Preview changed")
        key,ids,identity,before,used,data=snapshot(path,sid,owner)
        actual=hashlib.sha256(json.dumps([sid,owner,identity[:3],ids,stable(before),sorted(device_set(data))],
            sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()
        if actual!=plan["fingerprint"] or identity[3]!=LAB_PANEL:
            raise ValueError("Preview changed before operation")
        previous=device_set(data)
        # Native v3.12.0 has no atomic compare-and-set. For a decrease the
        # lab operator must keep subscription updates paused during confirmation.
        # Re-check all identities and slots immediately before the single write.
        # A durable record prevents an ambiguous operation being replayed.
        from admin_key_edit import tx
        with tx(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS device_limit_lab_edits(
                id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
                old_limit INTEGER NOT NULL, new_limit INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('applying','done','review')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            if db.execute("SELECT 1 FROM device_limit_lab_edits WHERE subscription_id=? AND state IN ('applying','review')",(sid,)).fetchone():
                raise ValueError("Previous limit operation needs review")
            op=db.execute("INSERT INTO device_limit_lab_edits(subscription_id,old_limit,new_limit,state) VALUES(?,?,?,'applying')",
                          (sid,plan["old"],plan["desired"])).lastrowid
        try:
            # The journal is durable; refuse if a new registration has arrived.
            k3,i3,id3,c3,u3,d3=snapshot(path,sid,owner)
            if ((k3,i3,id3)!=(key,ids,identity) or stable(c3)!=stable(before)
                    or device_set(d3)!=previous or d3[0]!=data[0] or u3<used):
                raise ValueError("Registry changed before write")
            api=XUIClient(url=identity[3],api_token=identity[4])
            try:
                api._request("POST","/panel/api/clients/bulkAdjust",
                    {"emails":[identity[0]],"limitHwid":plan["desired"]},retries=1)
            finally:
                api.session.close()
            k2,i2,id2,after,after_used,new=snapshot(path,sid,owner)
            if ((key,ids,identity)!=(k2,i2,id2) or new[0]!=plan["desired"]
                    or stable(before,ignore_limit=True)!=stable(after,ignore_limit=True)
                    or after_used<used or not previous<=device_set(new)):
                raise ValueError("Limit write needs review")
        except Exception:
            with tx(path) as db:
                db.execute("UPDATE device_limit_lab_edits SET state='review' WHERE id=? AND state='applying'",(op,))
            return "review"
        with tx(path) as db:
            db.execute("UPDATE device_limit_lab_edits SET state='done' WHERE id=? AND state='applying'",(op,))
        return "done"
