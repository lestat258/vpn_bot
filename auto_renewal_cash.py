"""Conservative proof of cash backing for new auto-renewal reservations.

Unknown opening balances and administrative credits are not cash. Every debit
consumes proven cash first, even when another interpretation could be possible.
An interrupted ledger chain proves nothing. No historical renewal is awarded.
"""
from collections import deque
import sqlite3

from balance_ledger import kopecks
from referral_accrual import enabled, table_exists


def verified_deposit(db,owner,pid,amount):
    if not isinstance(pid,str) or not pid or type(amount) is not int or amount<=0:
        return False
    row=db.execute("""SELECT d.telegram_id,d.amount_kopecks,d.refunded_kopecks,
        p.telegram_id,p.tariff_id,p.amount_rub,p.status,j.payment_state,j.vpn_state,
        j.is_legacy,j.refund_state,o.telegram_id,o.kind,o.delta_kopecks,o.actor_id,o.payment_id
        FROM balance_deposit_orders d JOIN payments p USING(payment_id)
        JOIN payment_processing j USING(payment_id)
        JOIN balance_operations o ON o.operation_id='deposit:'||d.payment_id
        WHERE d.payment_id=?""",(pid,)).fetchone()
    if not row:
        return False
    try:
        return (tuple(row[:5])==(owner,amount,0,owner,0)
                and kopecks(row[5])==amount
                and tuple(row[6:])==("paid","verified","done",0,"none",owner,"deposit",amount,None,pid))
    except (TypeError,ValueError):
        return False


def cash_sources(db,owner,cost):
    """Return a full conservative allocation or no proof, never partial credit."""
    if type(cost) is not int or cost<=0:
        raise ValueError("Invalid reservation amount")
    if not all(table_exists(db,t) for t in ("balance_operations","balance_deposit_orders","payment_processing")):
        return []
    user=db.execute("SELECT balance FROM users WHERE telegram_id=?",(owner,)).fetchone()
    if not user:
        return []
    try:
        current=kopecks(user[0])
    except ValueError:
        return []
    lots=deque()
    previous=None
    rows=db.execute("""SELECT operation_id,kind,delta_kopecks,before_kopecks,after_kopecks,actor_id,payment_id
        FROM balance_operations WHERE telegram_id=? ORDER BY rowid""",(owner,))
    for oid,kind,delta,before,after,actor,pid in rows:
        if (any(type(n) is not int for n in (delta,before,after)) or before<0 or after<0
            or after!=before+delta or (previous is not None and previous!=before)):
            return []
        previous=after
        if delta<0:
            remaining=-delta
            while remaining and lots:
                lot=lots[0]
                used=min(remaining,lot[2])
                lot[2]-=used
                remaining-=used
                if lot[2]==0:
                    lots.popleft()
        elif delta>0 and kind=="deposit" and actor is None and pid and oid=="deposit:"+pid:
            if verified_deposit(db,owner,pid,delta):
                lots.append([pid,delta,delta])
    if previous is None or previous!=current or sum(lot[2] for lot in lots)>current:
        return []
    result=[]
    remaining=cost
    for pid,total,left in lots:
        used=min(remaining,left)
        result.append((pid,total,used))
        remaining-=used
        if not remaining:
            return result
    return []


def capture(db,operation_id,owner,cost):
    """Called in the same write transaction immediately before the balance debit."""
    if not enabled(db):
        return False
    sources=cash_sources(db,owner,cost)
    if not sources:
        return False
    db.execute("""CREATE TABLE IF NOT EXISTS auto_renewal_cash_sources(
        operation_id TEXT NOT NULL, payment_id TEXT NOT NULL,
        deposit_kopecks INTEGER NOT NULL CHECK(deposit_kopecks>0),
        allocated_kopecks INTEGER NOT NULL CHECK(allocated_kopecks>0 AND allocated_kopecks<=deposit_kopecks),
        PRIMARY KEY(operation_id,payment_id))""")
    db.executemany("""INSERT INTO auto_renewal_cash_sources
        (operation_id,payment_id,deposit_kopecks,allocated_kopecks) VALUES(?,?,?,?)""",
        [(operation_id,pid,total,used) for pid,total,used in sources])
    return True


def confirmed_cash(db,operation_id,owner,cost):
    """Recheck captured evidence and current refund status; no retroactive capture."""
    if not table_exists(db,"auto_renewal_cash_sources"):
        return False
    sources=db.execute("""SELECT payment_id,deposit_kopecks,allocated_kopecks
        FROM auto_renewal_cash_sources WHERE operation_id=?""",(operation_id,)).fetchall()
    debit=db.execute("""SELECT telegram_id,kind,delta_kopecks,actor_id,payment_id
        FROM balance_operations WHERE operation_id=?""",(operation_id,)).fetchone()
    return (bool(sources) and debit is not None and tuple(debit)==(owner,"auto_renew_reserve",-cost,None,None)
            and sum(row[2] for row in sources)==cost
            and all(type(used) is int and 0<used<=total and verified_deposit(db,owner,pid,total)
                    for pid,total,used in sources))


def valid_award_sql():
    """Correlated predicate for award alias a. Revalidate all source deposits.

    Match the same evidence as confirmed_cash without a connection-specific
    SQLite UDF: readers in the bot, webhook and admin use independent connections.
    """
    return """EXISTS(SELECT 1 FROM auto_renewal_operations ar
        JOIN balance_operations b ON b.operation_id=ar.operation_id
        WHERE a.auto_operation_id=ar.operation_id AND a.payment_id=ar.operation_id
        AND ar.telegram_id=a.payer_id AND ar.subscription_id=a.subscription_id
        AND ar.duration_days=a.duration_days AND ar.tariff_id>0 AND ar.state='done'
        AND a.action='renew' AND b.telegram_id=ar.telegram_id
        AND b.kind='auto_renew_reserve' AND b.delta_kopecks=-ar.amount_kopecks
        AND b.actor_id IS NULL AND b.payment_id IS NULL
        AND ar.amount_kopecks>0
        AND NOT EXISTS(SELECT 1 FROM balance_operations refund
            WHERE refund.operation_id='auto-refund:'||ar.operation_id)
        AND ar.amount_kopecks=(SELECT SUM(cs.allocated_kopecks)
            FROM auto_renewal_cash_sources cs WHERE cs.operation_id=ar.operation_id)
        AND NOT EXISTS(SELECT 1 FROM auto_renewal_cash_sources cs
            WHERE cs.operation_id=ar.operation_id AND NOT EXISTS(
                SELECT 1 FROM balance_deposit_orders d
                JOIN payments p USING(payment_id)
                JOIN payment_processing j USING(payment_id)
                JOIN balance_operations o ON o.operation_id='deposit:'||d.payment_id
                WHERE d.payment_id=cs.payment_id AND d.telegram_id=ar.telegram_id
                AND d.amount_kopecks=cs.deposit_kopecks AND d.refunded_kopecks=0
                AND cs.allocated_kopecks>0 AND cs.allocated_kopecks<=cs.deposit_kopecks
                AND p.telegram_id=ar.telegram_id AND p.tariff_id=0
                AND p.amount_rub=cs.deposit_kopecks/100.0 AND p.status='paid'
                AND j.payment_state='verified' AND j.vpn_state='done'
                AND j.is_legacy=0 AND j.refund_state='none'
                AND o.telegram_id=ar.telegram_id AND o.kind='deposit'
                AND o.delta_kopecks=cs.deposit_kopecks AND o.actor_id IS NULL
                AND o.payment_id=cs.payment_id)))"""
