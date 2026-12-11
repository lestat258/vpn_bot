"""Local fiscal evidence review. No FNS calls or receipt mutations."""
import sqlite3
from pathlib import Path
from contextlib import closing
from payment_origin import native_sql
from balance_ledger import kopecks
from business_control import has


def classify(p,receipts):
    state=p["tax_state"]
    if state in ("queued","processing","needs_review"):
        return "review"
    if state=="skipped":
        return "skipped" if not receipts and not p["receipt_uuid"] else "review"
    if state not in ("done","canceled"):
        return "unconfirmed"
    if len(receipts)!=1 or not p["receipt_uuid"]:
        return "review"
    uid,owner,amount=receipts[0]
    try:
        if uid!=p["receipt_uuid"] or owner!=p["telegram_id"] or kopecks(amount,positive=True)!=kopecks(p["amount_rub"],positive=True):
            return "review"
    except ValueError:
        return "review"
    if state=="canceled":
        return "canceled" if p["refund_state"]=="full_done" else "review"
    if p["refund_state"] not in (None,"none"):
        return "review"
    return "recorded"


def audit(path,kind="all",page=1):
    if kind not in ("all","review","unconfirmed","recorded","skipped","canceled"):
        raise ValueError("Invalid filter")
    try:
        page=max(1,min(100000,int(page)))
    except (ValueError,TypeError):
        page=1
    counts={k:0 for k in ("review","unconfirmed","recorded","skipped","canceled")}
    rows=[]
    matched=0
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        available=has(db,"tax_receipts","payment_id","receipt_uuid","user_id","amount")
        native=native_sql(db)
        excluded=db.execute("SELECT COUNT(*) FROM payments p WHERE p.status='paid' AND p.amount_rub>0 AND NOT "+native).fetchone()[0]
        for p in db.execute("""SELECT p.id,p.payment_id,p.telegram_id,p.tariff_id,p.amount_rub,
            j.tax_state,j.refund_state,j.receipt_uuid
            FROM payments p LEFT JOIN payment_processing j USING(payment_id)
            WHERE p.status='paid' AND """+native+" ORDER BY p.id DESC"):
            receipts=db.execute("SELECT receipt_uuid,user_id,amount FROM tax_receipts WHERE payment_id=? LIMIT 2",(p["payment_id"],)).fetchall() if available else []
            state=classify(p,receipts) if available else "unconfirmed"
            counts[state]+=1
            if kind not in ("all",state):
                continue
            matched+=1
            if (page-1)*50<matched<=page*50:
                rows.append(dict(id=p["id"],owner=p["telegram_id"],deposit=p["tariff_id"]==0,
                    amount=p["amount_rub"],state=state,tax_state=p["tax_state"],refund_state=p["refund_state"]))
    return dict(counts=counts,rows=rows,kind=kind,page=page,has_next=matched>page*50,
                excluded=excluded,available=available)
