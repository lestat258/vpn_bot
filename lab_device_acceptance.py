"""Operator-only TEST acceptance; no production addresses or tokens in output."""
import argparse
import asyncio
import hashlib
import logging
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote

import httpx
from device_migration import LAB_PATH,LAB_PANEL,lab_guard,snapshot,device_set,migrate_lab,preview
from subscription_devices import read_registry,json_reply
from subscription_renewal import renewal_lock
from device_limit_notices import rejected,record_rejection,enabled,table,COOLDOWN

LAB_SUB="http://127.0.0.1:18296/vpn4us-lab-sub/"
LAB_PUBLIC="https://bot-test.vpn4us.ru:8443/vpn4us-lab-sub/"


def candidates():
    with closing(sqlite3.connect(LAB_PATH.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        return db.execute("""SELECT id,telegram_id FROM subscriptions
            WHERE is_active=1 AND managed_by_vpn4us=1 ORDER BY id""").fetchall()


def find(sid):
    rows=[row for row in candidates() if row[0]==sid]
    if len(rows)!=1:
        raise ValueError("Select exactly one active TEST subscription")
    return rows[0]


def notice_baseline(sid):
    with closing(sqlite3.connect(LAB_PATH.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if not enabled(db):
            raise ValueError("TEST notifications disabled")
        if not table(db):
            return 0
        if db.execute("SELECT 1 FROM device_limit_outbox WHERE subscription_id=? AND created>?",(sid,int(time.time())-COOLDOWN)).fetchone():
            raise ValueError("This TEST key is in notice cooldown")
        return db.execute("SELECT COALESCE(MAX(id),0) FROM device_limit_outbox").fetchone()[0]


def observed_rows(sid,baseline):
    with closing(sqlite3.connect(LAB_PATH.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if not table(db):
            return []
        return db.execute("SELECT id,state FROM device_limit_outbox WHERE subscription_id=? AND id>? ORDER BY id",(sid,baseline)).fetchall()


async def wait_observed(sid,baseline):
    for _ in range(30):
        rows=await asyncio.to_thread(observed_rows,sid,baseline)
        if rows:
            if len(rows)!=1 or rows[0][1] not in ("queued","attempting","sent"):
                raise ValueError("Unexpected observer queue state")
            return rows[0][0]
        await asyncio.sleep(.2)
    raise ValueError("No automatic event received")


async def exercise(identity,data,*,notice_server=None,observe_sid=None):
    if identity[3]!=LAB_PANEL or data[0]!=5:
        raise ValueError("Expected isolated TEST panel with limit five")
    original=device_set(data)
    baseline=notice_baseline(observe_sid) if observe_sid is not None else None
    count=sum(not d["blocked"] for d in data[1])
    if not 1<=count<=4:
        raise ValueError("Use the new test key with 1–4 real registrations")
    ids=[secrets.token_hex(24) for _ in range(6-count)]
    synthetic={hashlib.sha256(v.encode()).hexdigest()[:12] for v in ids}
    marker="VPN4US-LAB-"+secrets.token_hex(6)
    email,_,subid,url,token=identity
    endpoint=url+"/panel/api/clients/hwids/"+quote(email,safe="")
    async with httpx.AsyncClient(timeout=8,follow_redirects=False,trust_env=False) as http:
        async def records():
            return await read_registry(http,identity)
        async def raw():
            reply=await json_reply(http,"POST",endpoint,token)
            if not isinstance(reply,dict) or reply.get("success") is not True or not isinstance(reply.get("obj"),list):
                raise ValueError("Registry unavailable")
            return reply["obj"]
        async def fetch(value):
            headers={"X-HWID":value,"X-Device-OS":"iOS","X-Ver-OS":"27.0",
                     "X-Device-Model":marker,"User-Agent":"Happ/6.5.0/ios"}
            # No admin token is sent to the subscription listener.
            base=LAB_PUBLIC if observe_sid is not None else LAB_SUB
            return await http.get(base+quote(subid,safe=""),headers=headers)
        try:
            if device_set(await records())!=original:
                raise ValueError("Registry changed before test")
            for i,value in enumerate(ids[:-1],start=count+1):
                response=await fetch(value)
                actual=await records()
                if response.status_code!=200 or actual[0]!=5 or sum(not d["blocked"] for d in actual[1])!=i:
                    raise ValueError("Registration not confirmed")
                if not original<=device_set(actual):
                    raise ValueError("Existing registration changed")
                print("Registration",i,"OK")
            response=await fetch(ids[-1])
            actual=await records()
            if actual[0]!=5 or sum(not d["blocked"] for d in actual[1])!=5 or not original<=device_set(actual):
                raise ValueError("Sixth registration changed the registry")
            if not rejected(response.status_code,dict(response.headers),response.content):
                print("Sixth registration not admitted; denial response format unrecognized; HTTP",response.status_code)
                raise ValueError("Denial classifier requires review")
            print("Sixth registration denied; response classifier OK")
            if notice_server is not None:
                queued=record_rejection(LAB_PATH,notice_server,subid,response.status_code,dict(response.headers),response.content)
                if not queued:
                    raise ValueError("Notice disabled, cooldown active or owner unavailable")
                repeat=record_rejection(LAB_PATH,notice_server,subid,response.status_code,dict(response.headers),response.content)
                if repeat:
                    raise ValueError("Duplicate notice admitted")
                print("Verified denial queued; repeat suppressed")
            if observe_sid is not None:
                event=await wait_observed(observe_sid,baseline)
                print("Automatic nginx event observed; queue entry:",event)
                response=await fetch(ids[-1])
                if not rejected(response.status_code,dict(response.headers),response.content):
                    raise ValueError("Repeat denial unavailable")
                await asyncio.sleep(1)
                if len(await asyncio.to_thread(observed_rows,observe_sid,baseline))!=1:
                    raise ValueError("Unexpected repeat queue entry")
                print("Repeated denial did not create an extra notice")
        finally:
            # Remove only this run's exact random fingerprint + test model.
            # Do not clear the registry or revoke anyone's actual device.
            for row in await raw():
                if row.get("fingerprint") in synthetic and row.get("deviceModel")==marker:
                    did=row.get("id")
                    if type(did) is not int or did<=0 or row.get("blocked") is not False:
                        raise ValueError("Unexpected synthetic registration")
                    try:
                        await json_reply(http,"DELETE",endpoint+"/"+str(did),token)
                    except Exception:
                        pass
            remaining=await raw()
            if any(row.get("fingerprint") in synthetic for row in remaining):
                raise ValueError("Synthetic cleanup incomplete; inspect registry")
            final=await records()
            if final[0]!=5 or not original<=device_set(final):
                raise ValueError("Original registration preservation unconfirmed")
            print("Synthetic records removed; original registrations preserved:",len(original))


def main():
    # Subscription URLs include bearer-like secrets; never print HTTP request URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    parser=argparse.ArgumentParser()
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--preview",action="store_true")
    group.add_argument("--sixth",type=int)
    group.add_argument("--notice",type=int,help="Queue a real denial on the isolated TEST key; requires enabled notices")
    group.add_argument("--observe",type=int,help="Verify automatic nginx ingestion via TEST HTTPS; never directly queue")
    group.add_argument("--migrate",type=int)
    args=parser.parse_args()
    lab_guard(LAB_PATH)
    if args.preview:
        for sid,owner in candidates():
            try:
                row=preview(LAB_PATH,sid,owner)
                print("ID",sid,"limit",row["limit"],"registered",row["registered"],row["decision"])
            except Exception:
                print("ID",sid,"held")
        return
    sid,owner=find(next(v for v in (args.sixth,args.notice,args.observe,args.migrate) if v is not None))
    if args.migrate is not None:
        print("Migration:",migrate_lab(LAB_PATH,sid,owner))
    else:
        with renewal_lock(LAB_PATH,sid):
            key,_,identity,before,used,data=snapshot(LAB_PATH,sid,owner)
            asyncio.run(exercise(identity,data,notice_server=key["server_id"] if args.notice is not None else None,observe_sid=sid if args.observe is not None else None))


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        # Do not dump tracebacks containing subscription URLs or credentials.
        print("TEST HELD:",type(exc).__name__)
        raise SystemExit(1) from None
