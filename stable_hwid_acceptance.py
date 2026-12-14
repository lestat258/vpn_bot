"""Operator-only live acceptance on the previously verified operator key #33.

Only synthetic registrations created by this run are removed. A new real
registration or changed key state causes a hold. Never use customer keys."""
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
from device_migration import snapshot,device_set,production_allowed
from sub_gateway_setup import BOT_DB,HOST,PUBLIC
from stable_hwid_observer import assigned_server
import os
from subscription_devices import read_registry,json_reply
from subscription_renewal import renewal_lock
from device_limit_notices import rejected,enabled,table,COOLDOWN

OPERATOR_KEY=33


def candidates():
    with closing(sqlite3.connect(BOT_DB.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        return db.execute("""SELECT id,telegram_id FROM subscriptions
            WHERE is_active=1 AND managed_by_vpn4us=1 ORDER BY id""").fetchall()


def find(sid):
    rows=[row for row in candidates() if row[0]==sid]
    if len(rows)!=1:
        raise ValueError("Operator key unavailable")
    return rows[0]


def notice_baseline(sid):
    with closing(sqlite3.connect(BOT_DB.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if not enabled(db):
            raise ValueError("STABLE notifications disabled")
        if not table(db):
            return 0
        if db.execute("SELECT 1 FROM device_limit_outbox WHERE subscription_id=? AND created>?",(sid,int(time.time())-COOLDOWN)).fetchone():
            raise ValueError("Operator key is in notice cooldown")
        return db.execute("SELECT COALESCE(MAX(id),0) FROM device_limit_outbox").fetchone()[0]


def observed_rows(sid,baseline):
    with closing(sqlite3.connect(BOT_DB.resolve().as_uri()+"?mode=ro",uri=True)) as db:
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


async def exercise(identity,data,*,prefix):
    if not production_allowed(BOT_DB,identity[3]) or data[0]!=5:
        raise ValueError("Expected verified STABLE panel with limit five")
    if len(data[1])!=1 or data[1][0]["blocked"]:
        raise ValueError("Expected original single operator registration")
    observe_sid=OPERATOR_KEY
    original=device_set(data)
    baseline=notice_baseline(observe_sid)
    count=sum(not d["blocked"] for d in data[1])
    if count!=1:
        raise ValueError("Operator registry changed")
    ids=[secrets.token_hex(24) for _ in range(6-count)]
    synthetic={hashlib.sha256(v.encode()).hexdigest()[:12] for v in ids}
    marker="VPN4US-CHECK-"+secrets.token_hex(6)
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
            base=f"https://{HOST}:{PUBLIC}{prefix}"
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
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    parser=argparse.ArgumentParser()
    parser.add_argument("--operator-key",type=int,required=True,choices=[OPERATOR_KEY])
    parser.add_argument("--ack-pause",action="store_true",required=True)
    parser.parse_args()
    from runtime_config import DB_PATH
    from pathlib import Path
    if Path(DB_PATH).resolve()!=BOT_DB or os.environ.get("VPN4US_PAYMENT_MODE")!="live":
        raise ValueError("Installed STABLE only")
    sid,owner=find(OPERATOR_KEY)
    server,prefix=assigned_server(BOT_DB)
    with renewal_lock(BOT_DB,sid):
        key,_,identity,before,used,data=snapshot(BOT_DB,sid,owner)
        if key["server_id"]!=server:
            raise ValueError("Operator panel differs")
        asyncio.run(exercise(identity,data,prefix=prefix))


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        # Do not dump tracebacks containing subscription URLs or credentials.
        print("STABLE CHECK HELD:",type(exc).__name__)
        raise SystemExit(1) from None
