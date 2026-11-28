"""Operator-only referral extension reconciliation. GET only; never replay POST here."""
import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from referral_accrual import table_exists, credited_units
from referral_redemption import transaction, unresolved_filter
from subscription_renewal import renewal_lock, client_state, DAY_MS


def connect_ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)


def pending_ids(path):
    with closing(connect_ro(path)) as db:
        if not table_exists(db,"referral_redemptions"):
            return []
        return [r[0] for r in db.execute("""SELECT request_id FROM referral_redemptions
            WHERE state IN ('reserved','needs_review')"""+unresolved_filter(db)+" ORDER BY created_at,request_id")]


def facts(db,rid):
    db.row_factory=sqlite3.Row
    op=db.execute("SELECT * FROM referral_redemptions WHERE request_id=?",(rid,)).fetchone()
    if not op or op["state"] not in ("reserved","needs_review"):
        raise ValueError("Operation unavailable")
    if table_exists(db,"referral_redemption_resolutions") and db.execute(
        "SELECT 1 FROM referral_redemption_resolutions WHERE request_id=?",(rid,)).fetchone():
        raise ValueError("Already resolved")
    if not table_exists(db,"referral_redemption_links"):
        raise ValueError("Missing original award link")
    link=db.execute("SELECT payment_id FROM referral_redemption_links WHERE request_id=?",(rid,)).fetchone()
    if not link:
        raise ValueError("Missing original award link")
    pid=link[0]
    award=db.execute(f"SELECT a.recipient_id,{credited_units(db)} FROM referral_purchase_awards a WHERE a.payment_id=?",(pid,)).fetchone()
    if not award or tuple(award)!=(op["owner"],op["centidays"]):
        raise ValueError("Award evidence mismatch")
    sub=db.execute("""SELECT s.telegram_id,s.end_date,s.server_id,s.xui_email,
        s.xui_client_uid,s.xui_subid,s.is_active,s.managed_by_vpn4us,v.url,v.api_token,
        v.is_active AS server_active,u.is_blocked FROM subscriptions s
        JOIN servers v ON v.id=s.server_id JOIN users u ON u.telegram_id=s.telegram_id WHERE s.id=?""",
        (op["subscription_id"],)).fetchone()
    if not sub or tuple(sub[k] for k in ("telegram_id","end_date","server_id","xui_email","xui_client_uid","xui_subid"))!=tuple(
        op[k] for k in ("owner","original_end","server_id","email","client_uid","client_subid")):
        raise ValueError("Local identity changed")
    if (sub["is_active"],sub["managed_by_vpn4us"],sub["server_active"],sub["is_blocked"])!=(1,1,1,0):
        raise ValueError("Administrative state changed")
    if sha256(sub["url"].encode()).hexdigest()!=op["server_hash"]:
        raise ValueError("Server changed")
    ids=tuple(r[0] for r in db.execute("""SELECT inbound_id FROM subscription_inbound_memberships
        WHERE subscription_id=? AND server_id=? ORDER BY inbound_id""",(op["subscription_id"],op["server_id"])))
    if (not ids or ids!=tuple(json.loads(op["inbounds"]))
        or abs(int(datetime.fromisoformat(op["original_end"]).timestamp()*1000)-op["original_ms"])>1
        or op["target_ms"]!=op["original_ms"]+op["days"]*DAY_MS or op["centidays"]!=op["days"]*100
        or op["original_enabled"]!=1):
        raise ValueError("Original evidence inconsistent")
    return dict(op),pid,dict(sub),ids


def sid_for(path,rid):
    with closing(connect_ro(path)) as db:
        if not table_exists(db,"referral_redemptions"):
            raise ValueError("No journal")
        row=db.execute("SELECT subscription_id FROM referral_redemptions WHERE request_id=?",(rid,)).fetchone()
        if not row:
            raise ValueError("Unknown operation")
        return row[0]


def observe(f,api_factory):
    op,pid,sub,ids=f
    panel,actual,_=client_state(api_factory(url=sub["url"],api_token=sub["api_token"]),
        op["email"],op["client_uid"],op["client_subid"])
    expiry=panel["expiryTime"]
    state="unknown"
    if actual==ids and panel["totalGB"]==op["total_gb"] and panel["enable"] is True:
        if expiry==op["target_ms"]:
            state="target_observed"
        elif expiry==op["original_ms"]:
            state="original_observed"
    return state,expiry


def inspect(path,rid,api_factory):
    with renewal_lock(path,sid_for(path,rid)),closing(connect_ro(path)) as db:
        f=facts(db,rid)
        state,expiry=observe(f,api_factory)
        op=f[0]
        return dict(request_id=rid,payment_id=f[1],subscription_id=op["subscription_id"],
                    days=op["days"],status=state,observed_ms=expiry,target_ms=op["target_ms"])


def authorize(db,actor):
    row=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    if not row or row[0]!=str(actor):
        raise ValueError("Operator identity mismatch")


def resolve(path,rid,outcome,actor,evidence,api_factory,*,verified_finality=False):
    if outcome not in ("confirmed","retry_authorized") or type(actor) is not int or actor<=0:
        raise ValueError("Invalid decision")
    if verified_finality is not True or not isinstance(evidence,str) or not 20<=len(evidence.strip())<=500:
        raise ValueError("Independent finality evidence required, 20-500 characters")
    with renewal_lock(path,sid_for(path,rid)):
        with closing(connect_ro(path)) as db:
            authorize(db,actor)
            f=facts(db,rid)
        status,expiry=observe(f,api_factory)
        if status!=("target_observed" if outcome=="confirmed" else "original_observed"):
            raise ValueError("Panel outcome does not support decision")
        with transaction(path) as db:
            authorize(db,actor)
            if facts(db,rid)!=f:
                raise ValueError("Local facts changed")
            op,pid,sub,ids=f
            db.execute("""CREATE TABLE IF NOT EXISTS referral_redemption_resolutions(
                request_id TEXT PRIMARY KEY,payment_id TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK(outcome IN ('confirmed','retry_authorized')),
                actor_id INTEGER NOT NULL,evidence TEXT NOT NULL,observed_ms INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            if outcome=="confirmed":
                end=datetime.fromisoformat(op["original_end"])
                new_end=datetime.fromtimestamp(op["target_ms"]/1000,tz=end.tzinfo).isoformat()
                db.execute("UPDATE subscriptions SET end_date=? WHERE id=?",(new_end,op["subscription_id"]))
                db.execute("UPDATE referral_redemptions SET state='done',updated_at=CURRENT_TIMESTAMP WHERE request_id=?",(rid,))
            db.execute("""INSERT INTO referral_redemption_resolutions
                (request_id,payment_id,outcome,actor_id,evidence,observed_ms) VALUES(?,?,?,?,?,?)""",
                (rid,pid,outcome,actor,evidence.strip(),expiry))
    return outcome


def main():
    from runtime_config import DB_PATH
    from xui_client import XUIClient
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("list")
    i=sub.add_parser("inspect")
    i.add_argument("request_id")
    r=sub.add_parser("resolve")
    r.add_argument("request_id")
    r.add_argument("outcome",choices=("confirmed","retry_authorized"))
    r.add_argument("--actor",type=int,required=True)
    r.add_argument("--evidence",required=True)
    r.add_argument("--verified-finality",action="store_true")
    args=p.parse_args()
    if args.command=="list":
        result=pending_ids(DB_PATH)
    elif args.command=="inspect":
        result=inspect(DB_PATH,args.request_id,XUIClient)
    else:
        result=resolve(DB_PATH,args.request_id,args.outcome,args.actor,args.evidence,XUIClient,
                       verified_finality=args.verified_finality)
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()
