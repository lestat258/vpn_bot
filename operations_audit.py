"""Read-only local operational evidence; no payment replay or repair."""
import sqlite3
import time
from pathlib import Path
from contextlib import closing

# Static SQL, never interpolate user input. Age refers to the last journal update,
# not the age of an invoice or the duration of a particular external API call.
QUEUES=(
    ("fulfillment","Исполнение оплаты","vpn_state","processing","needs_review",900),
    ("fiscal","Формирование чека","tax_state","processing","needs_review",1800),
    ("refund","Полный возврат","refund_state","full_processing","full_review",1800),
)
PENDING=(
    ("fulfillment","Исполнение оплаты","vpn_state","not_started",900,
     "AND p.status='pending' AND j.refund_state='none'"),
    ("fiscal","Формирование чека","tax_state","queued",1800,"AND j.refund_state='none'"),
    ("refund","Полный возврат","refund_state","full_queued",1800,""),
)


def connect(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=3)
    db.row_factory=sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def table(db,name,columns):
    return set(columns)<={r[1] for r in db.execute("PRAGMA table_info("+name+")")}


def queues(path,*,now=None):
    now=int(time.time()) if now is None else int(now)
    out=[]
    with closing(connect(path)) as db:
        db.execute("BEGIN")
        available=table(db,"payment_processing",("payment_id","is_legacy","payment_state","vpn_state","tax_state","refund_state","updated_at")) and table(db,"payments",("id","payment_id","amount_rub","status","tariff_id"))
        from payment_origin import native_sql
        for (key,label,col,processing,review,limit),(_,_,_,pending,_,extra) in zip(QUEUES,PENDING):
            if not available:
                out.append(dict(key=key,label=label,state="unknown",pending=None,processing=None,review=None,overdue=None,orders=[]))
                continue
            scope=" FROM payment_processing j JOIN payments p USING(payment_id) WHERE j.is_legacy=0 AND j.payment_state='verified' AND "+native_sql(db)
            if key=="fulfillment":
                scope+=" AND p.tariff_id>0 "
            rows=db.execute("SELECT p.id,j."+col+" AS phase,CAST(strftime('%s',j.updated_at) AS INTEGER) AS stamp,CASE WHEN j."+col+"=? "+extra+" THEN 1 ELSE 0 END AS waiting"+scope+
                            " AND j."+col+" IN (?,?,?) ORDER BY p.id",(pending,pending,processing,review)).fetchall()
            waiting=active=manual=overdue=unknown=0
            orders=[]
            for row in rows:
                phase=row["phase"]
                if phase==pending and not row["waiting"]:
                    continue
                waiting+=phase==pending
                active+=phase==processing
                manual+=phase==review
                stamp=row["stamp"]
                old=type(stamp) is int and 0<=stamp<=now and now-stamp>=limit
                if phase!=review and (type(stamp) is not int or not 0<=stamp<=now):
                    unknown+=1
                if old and phase!=review:
                    overdue+=1
                if (old or phase==review) and len(orders)<20:
                    orders.append(dict(id=row["id"],phase="review" if phase==review else "overdue"))
            out.append(dict(key=key,label=label,pending=waiting,processing=active,review=manual,
                            overdue=overdue,orders=orders,state="bad" if overdue else "unknown" if unknown else "good"))
    return out


def observations(path,*,now=None):
    return {"opsqueue:"+r["key"]:(r["label"],"Просрочено" if r["state"]=="bad" else
            "Работает" if r["state"]=="good" else "Нет данных") for r in queues(path,now=now)}
