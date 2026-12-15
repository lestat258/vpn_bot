"""Operator-only controlled STABLE HWID rollout via verified panel API.

No raw panel database writes. No bulk cross-client POST. A limit change may
trim registrations if a concurrent fetch fills the registry between the
last read and POST. The operator must explicitly acknowledge this residual
risk. Never retry an uncertain operation. Journal contains only local IDs
and counts; neither credential nor registry identifiers are persisted.
"""
import argparse
import logging
import os
from pathlib import Path
import sqlite3

from admin_key_edit import tx
from device_migration import snapshot, stable, device_set, decision, fingerprint, production_allowed, prepare_limit, LAB_PATH, LAB_PANEL
from device_rollout_preview import STABLE_PATH, inventory
from services.xui_client import XUIClient
from subscription_renewal import renewal_lock


def ensure_journal(db):
    db.execute("""CREATE TABLE IF NOT EXISTS device_rollout_journal(
        id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
        old_limit INTEGER NOT NULL, new_limit INTEGER NOT NULL,
        prior_count INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('applying','done','review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_device_rollout_pending
        ON device_rollout_journal(subscription_id)
        WHERE state IN ('applying','review')""")


def same(before,after,*,changed=False,desired=5):
    key,ids,identity,client,used,data=before
    k2,i2,id2,c2,u2,d2=after
    return ((key,ids,identity)==(k2,i2,id2)
            and stable(client,ignore_limit=changed)==stable(c2,ignore_limit=changed)
            and u2>=used
            and (d2[0]==desired if changed else d2[0]==data[0])
            and (device_set(data)<=device_set(d2) if changed else device_set(data)==device_set(d2)))


def checked_plan(path,sid,owner,row,plan,*,lab=False):
    key,ids,identity,client,used,data=row
    view={"id":sid,"owner":owner,"lab":lab and identity[3]==LAB_PANEL,
          "production":not lab and production_allowed(path,identity[3]),
          "limit":data[0],"registered":sum(not d["blocked"] for d in data[1]),
          "decision":decision(data),"fingerprint":fingerprint(sid,owner,identity,ids,client,data)}
    if prepare_limit(view,str(plan["desired"]))!=plan:
        raise ValueError("Stale or ineligible plan")


def apply_plan(path,plan):
    if Path(path).resolve()==LAB_PATH:
        from device_migration import apply_lab_plan
        return apply_lab_plan(path,plan)
    state,_=apply_one(path,plan["sid"],plan["owner"],plan=plan)
    return state


def apply_one(path,sid,owner,*,read=snapshot,api_factory=XUIClient,plan=None,lab=False):
    with renewal_lock(path,sid):
        before=read(path,sid,owner)
        key,ids,identity,client,used,data=before
        desired=5 if plan is None else plan["desired"]
        if plan is not None:
            checked_plan(path,sid,owner,before,plan,lab=lab)
        elif lab or not identity[3].startswith("https://") or decision(data)!="candidate":
            raise ValueError("Not a verified candidate")
        with tx(path) as db:
            ensure_journal(db)
            if db.execute("SELECT 1 FROM device_rollout_journal WHERE subscription_id=? AND state IN ('applying','review')",(sid,)).fetchone():
                raise ValueError("Unresolved rollout operation")
            from missing_key_restore import invalidate
            invalidate(db,sid)
            op=db.execute("""INSERT INTO device_rollout_journal
                (subscription_id,old_limit,new_limit,prior_count,state) VALUES(?,?,?,?,'applying')""",
                (sid,data[0],desired,len(device_set(data)))).lastrowid
        try:
            fresh=read(path,sid,owner)
            if not same(before,fresh) or (plan is None and decision(fresh[-1])!="candidate"):
                raise ValueError("Registry changed")
            api=api_factory(url=identity[3],api_token=identity[4])
            try:
                # Single native request. Even if the response is lost,
                # verify rather than blindly retry.
                try:
                    api._request("POST","/panel/api/clients/bulkAdjust",
                        {"emails":[identity[0]],"limitHwid":desired},retries=1)
                except Exception:
                    # Lost responses are ambiguous; read back once.
                    pass
            finally:
                api.session.close()
            after=read(path,sid,owner)
            if not same(fresh,after,changed=True,desired=desired):
                raise ValueError("Result requires review")
            registered=sum(not d["blocked"] for d in after[-1][1])
            if registered>desired:
                raise ValueError("Registry over limit")
        except Exception:
            with tx(path) as db:
                db.execute("UPDATE device_rollout_journal SET state='review',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,))
            return "review",None
        with tx(path) as db:
            result=db.execute("UPDATE device_rollout_journal SET state='done',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,))
            if result.rowcount!=1:
                raise ValueError("Journal state changed")
        return "done",registered


def selected(path,ids):
    flags,targets=inventory(path)
    if flags.get("hwid_new_keys")!="5":
        raise ValueError("New-key rollout is not enabled")
    if len(set(ids))!=len(ids) or not 1<=len(ids)<=20 or any(type(i) is not int or i<=0 for i in ids):
        raise ValueError("Explicit unique IDs required")
    choices={sid:owner for sid,owner,state in targets if state is None}
    if any(sid not in choices for sid in ids):
        raise ValueError("Ineligible subscription")
    return [(sid,choices[sid]) for sid in ids]


def main():
    from runtime_config import DB_PATH
    if Path(DB_PATH).resolve()!=STABLE_PATH or os.environ.get("VPN4US_PAYMENT_MODE")!="live":
        raise ValueError("Installed STABLE only")
    for name in ("httpx","httpcore","urllib3","requests"):
        logging.getLogger(name).setLevel(logging.WARNING)
    parser=argparse.ArgumentParser()
    parser.add_argument("--ids",type=int,nargs="+",required=True)
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--ack-nonatomic",action="store_true")
    args=parser.parse_args()
    targets=selected(STABLE_PATH,args.ids)
    if args.apply and not args.ack_nonatomic:
        raise ValueError("Explicit acknowledgement required")
    # All selected clients must pass read-only validation before any write.
    for sid,owner in targets:
        row=snapshot(STABLE_PATH,sid,owner)
        state=decision(row[-1])
        print("ID",sid,"limit",row[-1][0],"registered",sum(not d["blocked"] for d in row[-1][1]),state,flush=True)
        if state!="candidate":
            raise ValueError("At least one candidate no longer eligible")
    if not args.apply:
        print("PREVIEW ONLY; no changes")
        return
    for sid,owner in targets:
        state,count=apply_one(STABLE_PATH,sid,owner)
        print("ID",sid,state,"registered",count,flush=True)
        if state!="done":
            raise ValueError("Stop; reconcile journal before further rollout")
    print("MIGRATION COMPLETE",len(targets))


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("ROLLOUT HELD:",type(exc).__name__)
        raise SystemExit(1) from None
