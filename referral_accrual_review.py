"""Operator review of referral accrual failures; never repeats paid VPN effects.

Only frozen, originally calculated awards can be restored. Other failures
require independent investigation, not recalculation using today's policy.
"""
import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from referral_accrual import table_exists, ensure_schema, valid_sql, rounded_centidays
from referral_redemption import transaction

FIELDS=("payment_id","payer_id","recipient_id","subscription_id","duration_days",
        "qualifying_count","level_name","rate_percent","centidays","action",
        "credited_centidays","auto_operation_id","created_at","promoted")


def save_frozen(db,event_id,values):
    if len(values)!=len(FIELDS) or values[0]!=event_id:
        raise ValueError("Frozen award identity mismatch")
    db.execute("""CREATE TABLE IF NOT EXISTS referral_accrual_frozen(
        event_id TEXT PRIMARY KEY, payload TEXT NOT NULL)""")
    db.execute("INSERT INTO referral_accrual_frozen(event_id,payload) VALUES(?,?)",
               (event_id,json.dumps(list(values),ensure_ascii=False,separators=(",",":"))))


def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)


def pending(path):
    with closing(ro(path)) as db:
        result=[]
        if table_exists(db,"referral_accrual_failures"):
            closed=(" AND NOT EXISTS(SELECT 1 FROM referral_accrual_restorations r WHERE r.event_id=f.event_id AND f.phase='accrual')"
                    if table_exists(db,"referral_accrual_restorations") else "")
            frozen=("EXISTS(SELECT 1 FROM referral_accrual_frozen z WHERE z.event_id=f.event_id AND f.phase='accrual')"
                    if table_exists(db,"referral_accrual_frozen") else "0")
            for eid,phase,error,created,has in db.execute(
                "SELECT f.event_id,f.phase,f.error_type,f.created_at,"+frozen+
                " FROM referral_accrual_failures f WHERE 1=1"+closed+" ORDER BY f.created_at,f.event_id,f.phase"):
                result.append(dict(event_id=eid,phase=phase,reason=error,created_at=created,frozen=bool(has)))
        if table_exists(db,"referral_accrual_reviews"):
            for eid,reason,created in db.execute("SELECT payment_id,reason,created_at FROM referral_accrual_reviews ORDER BY created_at,payment_id"):
                result.append(dict(event_id=eid,phase="eligibility",reason=reason,created_at=created,frozen=False))
        return result


def inspect(path,event_id):
    with closing(ro(path)) as db:
        row=db.execute("SELECT payload FROM referral_accrual_frozen WHERE event_id=?",(event_id,)).fetchone() if table_exists(db,"referral_accrual_frozen") else None
        if not row:
            return {"event_id":event_id,"frozen":False}
        return dict(zip(FIELDS,json.loads(row[0])))


def restore(path,event_id,actor,evidence,*,verified=False):
    if type(actor) is not int or actor<=0 or verified is not True or not isinstance(evidence,str) or not 20<=len(evidence.strip())<=500:
        raise ValueError("Explicit operator verification and evidence required")
    with transaction(path) as db:
        admin=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
        if not admin or admin[0]!=str(actor):
            raise ValueError("Operator mismatch")
        if not all(table_exists(db,t) for t in ("referral_accrual_frozen","referral_accrual_failures")):
            raise ValueError("Original award unavailable")
        row=db.execute("SELECT payload FROM referral_accrual_frozen WHERE event_id=?",(event_id,)).fetchone()
        if not row or not db.execute("SELECT 1 FROM referral_accrual_failures WHERE event_id=? AND phase='accrual'",(event_id,)).fetchone():
            raise ValueError("Original failure unavailable")
        v=json.loads(row[0])
        if not isinstance(v,list) or len(v)!=len(FIELDS):
            raise ValueError("Frozen award malformed")
        pid,payer,recipient,sid,duration,count,name,rate,raw,action,units,auto,created,promoted=v
        if (pid!=event_id or any(type(n) is not int or n<=0 for n in (payer,recipient,sid,duration,count,rate,raw,units))
                or payer==recipient or duration>3660 or rate>100 or raw!=duration*rate
                or units!=rounded_centidays(duration,rate) or action not in ("new_key","renew")
                or type(promoted) is not int or promoted not in (0,1)
                or not isinstance(name,str) or not 1<=len(name.strip())<=40
                or not isinstance(created,str) or not created
                or (auto is not None and (auto!=pid or not pid.startswith("auto-renew:") or action!="renew"))
                or (auto is None and pid.startswith("auto-renew:"))):
            raise ValueError("Frozen award invalid")
        if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND referrer_id=? AND is_blocked=0",(payer,recipient)).fetchone():
            raise ValueError("Payer/referrer changed")
        if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(recipient,)).fetchone():
            raise ValueError("Recipient unavailable")
        if not db.execute("SELECT 1 FROM subscriptions WHERE id=? AND telegram_id=?",(sid,payer)).fetchone():
            raise ValueError("Subscription ownership changed")
        if auto is None:
            if not db.execute("SELECT 1 FROM payment_processing WHERE payment_id=? AND subscription_id=?",(pid,sid)).fetchone():
                raise ValueError("Payment subscription changed")
        for table,col in (("referral_purchase_awards","payment_id"),("referral_notification_outbox","payment_id"),
                          ("referral_redemption_links","payment_id"),("referral_accrual_reviews","payment_id"),
                          ("referral_accrual_restorations","event_id")):
            if table_exists(db,table) and db.execute("SELECT 1 FROM "+table+" WHERE "+col+"=?",(pid,)).fetchone():
                raise ValueError("Existing award or review; no replay")
        ensure_schema(db)
        db.execute("""INSERT INTO referral_purchase_awards(payment_id,payer_id,recipient_id,subscription_id,
            duration_days,qualifying_count,level_name,rate_percent,centidays,action,credited_centidays,auto_operation_id,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",v[:-1])
        if not db.execute("SELECT 1 "+valid_sql(db)+" AND a.payment_id=?",(recipient,pid)).fetchone():
            raise ValueError("Original cash source is no longer valid")
        from referral_notifications import enqueue
        enqueue(db,pid,bool(promoted))
        db.execute("""CREATE TABLE IF NOT EXISTS referral_accrual_restorations(
            event_id TEXT PRIMARY KEY,actor_id INTEGER NOT NULL,evidence TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("INSERT INTO referral_accrual_restorations(event_id,actor_id,evidence) VALUES(?,?,?)",
                   (pid,actor,evidence.strip()))
    return "restored"


def main():
    from runtime_config import DB_PATH
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("list")
    i=sub.add_parser("inspect")
    i.add_argument("event_id")
    r=sub.add_parser("restore")
    r.add_argument("event_id")
    r.add_argument("--actor",type=int,required=True)
    r.add_argument("--evidence",required=True)
    r.add_argument("--verified",action="store_true")
    a=p.parse_args()
    if a.command=="list":
        result=pending(DB_PATH)
    elif a.command=="inspect":
        result=inspect(DB_PATH,a.event_id)
    else:
        result=restore(DB_PATH,a.event_id,a.actor,a.evidence,verified=a.verified)
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()
