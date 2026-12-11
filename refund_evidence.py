"""Cumulative verified provider refund facts; never a monetary or fiscal action."""
from balance_ledger import kopecks
from marketing_analytics import exists


def record(db,pid,amount,total):
    n=kopecks(amount,positive=True)
    maximum=kopecks(total,positive=True)
    if n>maximum:
        raise ValueError("Refund exceeds original amount")
    db.execute("""CREATE TABLE IF NOT EXISTS subscription_refund_evidence(
        payment_id TEXT PRIMARY KEY REFERENCES payments(payment_id),
        cumulative_kopecks INTEGER NOT NULL CHECK(cumulative_kopecks>0),
        original_kopecks INTEGER NOT NULL CHECK(original_kopecks>=cumulative_kopecks),
        verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    previous=db.execute("""SELECT cumulative_kopecks,original_kopecks
        FROM subscription_refund_evidence WHERE payment_id=?""",(pid,)).fetchone()
    if previous:
        if previous[1]!=maximum:
            raise ValueError("Original refund amount changed")
        if n<=previous[0]:
            return False
        db.execute("""UPDATE subscription_refund_evidence SET cumulative_kopecks=?,
            verified_at=CURRENT_TIMESTAMP WHERE payment_id=?""",(n,pid))
    else:
        db.execute("INSERT INTO subscription_refund_evidence(payment_id,cumulative_kopecks,original_kopecks) VALUES(?,?,?)",
                   (pid,n,maximum))
    return True


def read(db,pid,total):
    if not exists(db,"subscription_refund_evidence"):
        return None
    row=db.execute("""SELECT cumulative_kopecks,original_kopecks
        FROM subscription_refund_evidence WHERE payment_id=?""",(pid,)).fetchone()
    if row is None:
        return None
    if row[1]!=kopecks(total,positive=True) or type(row[0]) is not int or not 0<row[0]<=row[1]:
        raise ValueError("Invalid refund evidence")
    return row[0]
