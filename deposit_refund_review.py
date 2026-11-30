"""Local operator reconciliation of already completed provider deposit refunds.

No provider POST, no FNS mutation, no automatic withdrawal or VPN modification.
"""
import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from balance_ledger import has_deposit_table, settled_refund, settle_deposit_refund


def pending(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        if not has_deposit_table(db):
            return []
        result=[]
        for pid,owner,amount,status in db.execute("""SELECT d.payment_id,d.telegram_id,
            d.refunded_kopecks,p.status FROM balance_deposit_orders d
            LEFT JOIN payments p USING(payment_id) WHERE d.refunded_kopecks>0 ORDER BY d.payment_id"""):
            accounted=settled_refund(db,pid,owner)
            if accounted!=amount:
                result.append(dict(payment_id=pid,owner=owner,refunded_kopecks=amount,
                    locally_adjusted_kopecks=accounted,deposit_status=status))
        return result


def main():
    from runtime_config import DB_PATH
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("list")
    r=sub.add_parser("settle")
    r.add_argument("payment_id")
    r.add_argument("--confirmed-refund",required=True,help="Cumulative confirmed refund in rubles")
    r.add_argument("--actor",required=True,type=int)
    r.add_argument("--evidence",required=True)
    r.add_argument("--verified",action="store_true")
    a=p.parse_args()
    if a.command=="list":
        result=pending(DB_PATH)
    else:
        result=settle_deposit_refund(DB_PATH,a.payment_id,a.confirmed_refund,a.actor,a.evidence,verified=a.verified)
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()
