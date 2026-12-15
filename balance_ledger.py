"""Durable balance operations. All monetary arithmetic is in integer kopecks.
Existing users.balance remains the compatibility projection in rubles.
Only explicitly registered new deposits are eligible; no historical replay.
"""
import sqlite3
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

MAX_KOPECKS=10_000_000


def kopecks(value, *, positive=False, maximum=None):
    try:
        v=Decimal(str(value))
        if not v.is_finite() or v<0 or v!=v.quantize(Decimal("0.01")):
            raise ValueError("Invalid amount")
        n=int(v*100)
    except (InvalidOperation, TypeError, OverflowError):
        raise ValueError("Invalid amount") from None
    if (positive and n<=0) or (maximum is not None and n>maximum):
        raise ValueError("Invalid amount")
    return n


def rubles(n):
    return Decimal(n)/100


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path,timeout=15)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        try:
            ensure_schema(db)
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS balance_deposit_orders (
        payment_id TEXT PRIMARY KEY REFERENCES payments(payment_id),
        telegram_id INTEGER NOT NULL, amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks>0),
        refunded_kopecks INTEGER NOT NULL DEFAULT 0 CHECK(refunded_kopecks>=0),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE TABLE IF NOT EXISTS balance_operations (
        operation_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
        kind TEXT NOT NULL, delta_kopecks INTEGER NOT NULL,
        before_kopecks INTEGER NOT NULL CHECK(before_kopecks>=0),
        after_kopecks INTEGER NOT NULL CHECK(after_kopecks>=0),
        actor_id INTEGER, payment_id TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK(after_kopecks=before_kopecks+delta_kopecks))""")


def has_deposit_table(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='balance_deposit_orders'").fetchone())


def deposit_exists(db,payment_id):
    return has_deposit_table(db) and bool(db.execute(
        "SELECT 1 FROM balance_deposit_orders WHERE payment_id=?",(payment_id,)).fetchone())


def deposit_scope_sql(db,alias="p"):
    # alias is an internal fixed SQL identifier, not user input.
    return (f"EXISTS (SELECT 1 FROM balance_deposit_orders d WHERE d.payment_id={alias}.payment_id)"
            if has_deposit_table(db) else "0")


def is_registered(path,payment_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        return deposit_exists(db,payment_id)


def validate_deposit_amount(value):
    amount=kopecks(value,positive=True,maximum=MAX_KOPECKS)
    if amount<1000:
        raise ValueError("Minimum deposit is 10 rubles")
    return amount


def deposit_metadata(owner,amount):
    return {"telegram_id":str(owner),"tariff_id":"0","action":"deposit","type":"deposit",
            "amount":f"{rubles(amount):.2f}"}


def metadata_matches(owner,amount,meta):
    try:
        return (isinstance(meta,dict) and str(meta.get("telegram_id"))==str(owner)
            and str(meta.get("tariff_id"))=="0" and meta.get("action")=="deposit"
            and meta.get("type")=="deposit" and kopecks(meta.get("amount"))==amount)
    except ValueError:
        return False


def register_deposit(path,payment_id,owner,amount):
    if not isinstance(payment_id,str) or not payment_id or len(payment_id)>128:
        raise ValueError("Invalid payment id")
    if type(amount) is not int or not 1000<=amount<=MAX_KOPECKS:
        raise ValueError("Invalid deposit amount")
    with transaction(path) as db:
        user=db.execute("SELECT is_blocked FROM users WHERE telegram_id=?",(owner,)).fetchone()
        if not user or user[0]!=0:
            raise ValueError("User unavailable")
        old=db.execute("SELECT telegram_id,amount_kopecks FROM balance_deposit_orders WHERE payment_id=?",(payment_id,)).fetchone()
        if old:
            if tuple(old)!=(owner,amount):
                raise ValueError("Deposit identity mismatch")
            return
        db.execute("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status) VALUES(?,?,0,?,'pending')",
                   (payment_id,owner,str(rubles(amount))))
        db.execute("INSERT INTO balance_deposit_orders(payment_id,telegram_id,amount_kopecks) VALUES(?,?,?)",
                   (payment_id,owner,amount))


def deposit_row(db,payment_id):
    row=db.execute("""SELECT d.telegram_id,d.amount_kopecks,d.refunded_kopecks,
        p.status,p.tariff_id,p.amount_rub,p.telegram_id AS payer
        FROM balance_deposit_orders d JOIN payments p USING(payment_id)
        WHERE d.payment_id=?""",(payment_id,)).fetchone()
    from payment_origin import historical
    if historical(db,payment_id):
        raise ValueError("Historical deposit cannot be processed automatically")
    if not row or row["tariff_id"]!=0 or row["payer"]!=row["telegram_id"] or kopecks(row["amount_rub"])!=row["amount_kopecks"]:
        raise ValueError("Deposit order mismatch")
    return row


def settled_refund(db,payment_id,owner):
    """Verify each local adjustment against its immutable balance operation."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deposit_refund_settlements'").fetchone():
        return 0
    total=0
    for cumulative,delta,actor,oid,actual_owner,kind,actual_delta,before,after,actual_actor,actual_payment in db.execute("""
        SELECT s.cumulative_kopecks,s.delta_kopecks,s.actor_id,s.operation_id,
            b.telegram_id,b.kind,b.delta_kopecks,b.before_kopecks,b.after_kopecks,b.actor_id,b.payment_id
        FROM deposit_refund_settlements s LEFT JOIN balance_operations b USING(operation_id)
        WHERE s.payment_id=? ORDER BY s.cumulative_kopecks""",(payment_id,)):
        if (type(delta) is not int or delta<=0 or cumulative!=total+delta
                or oid!=f"deposit-refund:{payment_id}:{cumulative}"
                or type(actor) is not int or actor<=0
                or (actual_owner,kind,actual_delta,actual_actor,actual_payment)!=(owner,"deposit_refund_adjust",-delta,actor,payment_id)
                or type(before) is not int or type(after) is not int or after<0 or before-delta!=after):
            raise ValueError("Refund settlement journal inconsistent")
        total=cumulative
    return total


def balance_held(db,owner):
    # Fiscal cancellation is independent of recovery of refunded cash.
    if not has_deposit_table(db):
        return False
    for pid,amount in db.execute("""SELECT payment_id,refunded_kopecks FROM balance_deposit_orders
        WHERE telegram_id=? AND refunded_kopecks>0""",(owner,)):
        if settled_refund(db,pid,owner)!=amount:
            return True
    return False


def apply_operation(db,operation_id,owner,kind,delta,*,actor=None,payment_id=None):
    if kind=="deposit_refund_adjust":
        raise ValueError("Use explicit deposit refund reconciliation")
    return _apply_operation(db,operation_id,owner,kind,delta,actor=actor,payment_id=payment_id)


def _apply_operation(db,operation_id,owner,kind,delta,*,actor=None,payment_id=None,allow_held=False):
    old=db.execute("SELECT * FROM balance_operations WHERE operation_id=?",(operation_id,)).fetchone()
    if old:
        if (old["telegram_id"],old["kind"],old["delta_kopecks"],old["actor_id"],old["payment_id"])!=(owner,kind,delta,actor,payment_id):
            raise ValueError("Operation identity mismatch")
        return old["after_kopecks"],False
    before=current_balance(db,owner)
    after=before+delta
    if after<0 or (delta<0 and not allow_held and balance_held(db,owner)):
        raise ValueError("Insufficient or held balance")
    db.execute("UPDATE users SET balance=? WHERE telegram_id=?",(str(rubles(after)),owner))
    db.execute("""INSERT INTO balance_operations(operation_id,telegram_id,kind,delta_kopecks,
        before_kopecks,after_kopecks,actor_id,payment_id) VALUES(?,?,?,?,?,?,?,?)""",
        (operation_id,owner,kind,delta,before,after,actor,payment_id))
    return after,True


def admin_amount(value):
    """Parse a manual ruble amount identically in both admin interfaces."""
    if isinstance(value,str):
        value=value.strip().replace(",",".")
    return kopecks(value,positive=True,maximum=MAX_KOPECKS)


def current_balance(db,owner):
    row=db.execute("SELECT balance FROM users WHERE telegram_id=?",(owner,)).fetchone()
    if not row:
        raise ValueError("User not found")
    return kopecks(row[0])


def apply_admin_delta(db,operation_id,owner,actor,delta):
    if type(delta) is not int or not 0<abs(delta)<=MAX_KOPECKS:
        raise ValueError("Invalid adjustment")
    return apply_operation(db,operation_id,owner,"admin_credit" if delta>0 else "admin_withdraw",
                           delta,actor=actor)


def admin_adjust(path,operation_id,owner,actor,amount,*,withdraw=False):
    n=admin_amount(amount)
    with transaction(path) as db:
        return apply_admin_delta(db,operation_id,owner,actor,-n if withdraw else n)


def credit_verified(path,payment_id,metadata):
    """Called only after provider verification, with zero verified refund."""
    with transaction(path) as db:
        row=deposit_row(db,payment_id)
        owner,amount=row["telegram_id"],row["amount_kopecks"]
        if not metadata_matches(owner,amount,metadata):
            raise ValueError("Deposit metadata mismatch")
        j=db.execute("SELECT * FROM payment_processing WHERE payment_id=?",(payment_id,)).fetchone()
        if row["refunded_kopecks"] or (j and j["refund_state"]!="none"):
            return "held",owner,None
        if row["status"]=="paid":
            op=db.execute("SELECT * FROM balance_operations WHERE operation_id=?",("deposit:"+payment_id,)).fetchone()
            if not op or op["telegram_id"]!=owner or op["delta_kopecks"]!=amount or op["kind"]!="deposit" or op["payment_id"]!=payment_id or not j or j["is_legacy"] or j["vpn_state"]!="done":
                raise ValueError("Paid deposit requires reconciliation")
            return "done",owner,op["after_kopecks"]
        if row["status"]!="pending" or j:
            raise ValueError("Unexpected deposit state")
        balance,_=apply_operation(db,"deposit:"+payment_id,owner,"deposit",amount,payment_id=payment_id)
        # Only new, verified cash deposits under an explicitly approved NPD
        # prepayment policy are eligible. A duplicate event never requeues history.
        tax=dict(db.execute("SELECT key,value FROM settings WHERE key IN ('tax_enabled','tax_deposit_policy')"))
        tax_state="skipped"
        from payment_mode import mode
        if mode()=="live" and tax.get("tax_enabled")=="true":
            tax_state="queued" if tax.get("tax_deposit_policy")=="npd_prepayment" else "needs_review"
        db.execute("""INSERT INTO payment_processing(payment_id,payment_state,vpn_state,tax_state)
            VALUES(?,'verified','done',?)""",(payment_id,tax_state))
        db.execute("UPDATE payments SET status='paid' WHERE payment_id=?",(payment_id,))
        return "credited",owner,balance


def record_deposit_change(path,payment_id,metadata,*,refund=None,canceled=False):
    """Verified provider event. Refunds hold spending pending human review;
    never silently remove funds or issue/cancel a tax receipt."""
    with transaction(path) as db:
        row=deposit_row(db,payment_id)
        if not metadata_matches(row["telegram_id"],row["amount_kopecks"],metadata):
            raise ValueError("Deposit metadata mismatch")
        j=db.execute("SELECT * FROM payment_processing WHERE payment_id=?",(payment_id,)).fetchone()
        if canceled:
            if row["status"]=="canceled":
                return "done"
            if row["status"]!="pending" or j or row["refunded_kopecks"]:
                raise ValueError("Canceled deposit requires reconciliation")
            db.execute("UPDATE payments SET status='canceled' WHERE payment_id=?",(payment_id,))
            db.execute("""INSERT INTO payment_processing(payment_id,payment_state,vpn_state,tax_state)
                VALUES(?,'canceled','not_started','skipped')""",(payment_id,))
            return "done"
        amount=kopecks(refund,positive=True)
        if amount>row["amount_kopecks"] or row["status"] not in ("paid","pending"):
            raise ValueError("Invalid refund")
        if amount<=row["refunded_kopecks"]:
            return "review"
        state="full_review" if amount==row["amount_kopecks"] else "partial_review"
        db.execute("UPDATE balance_deposit_orders SET refunded_kopecks=? WHERE payment_id=?",(amount,payment_id))
        if not j:
            db.execute("""INSERT INTO payment_processing(payment_id,payment_state,vpn_state,tax_state,refund_state)
                VALUES(?,'verified','not_started','skipped',?)""",(payment_id,state))
        else:
            db.execute("""UPDATE payment_processing SET refund_state=?,
                tax_state=CASE WHEN tax_state='queued' THEN 'needs_review' ELSE tax_state END,
                updated_at=CURRENT_TIMESTAMP WHERE payment_id=?""",(state,payment_id))
        return "review"


def _close_full_deposit_refund(db, payment_id, amount, total):
    """Close the journal only after the balance adjustment is accounted for."""
    if amount != total:
        return
    db.execute("""
        UPDATE payment_processing
           SET refund_state='full_done', updated_at=CURRENT_TIMESTAMP
         WHERE payment_id=? AND refund_state='full_review' AND tax_state='skipped'
           AND COALESCE(receipt_uuid, '')='' AND COALESCE(receipt_url, '')=''
           AND NOT EXISTS (SELECT 1 FROM tax_receipts WHERE payment_id=?)
    """, (payment_id, payment_id))


def settle_deposit_refund(path,payment_id,confirmed_amount,actor,evidence,*,verified=False):
    """Account locally for an already verified external refund, never request one.

    The operator must independently confirm the cumulative provider amount and
    examine prior debits. Only credited orders with sufficient available balance
    can be settled; fiscal correction is independent and is not performed here.
    """
    if (type(actor) is not int or actor<=0 or verified is not True
            or not isinstance(evidence,str) or not 20<=len(evidence.strip())<=500):
        raise ValueError("Explicit operator verification and evidence required")
    amount=kopecks(confirmed_amount,positive=True)
    with transaction(path) as db:
        admin=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
        if not admin or admin[0]!=str(actor):
            raise ValueError("Operator mismatch")
        row=deposit_row(db,payment_id)
        owner,total=row["telegram_id"],row["amount_kopecks"]
        if row["status"]!="paid" or row["refunded_kopecks"]!=amount or amount>total:
            raise ValueError("Deposit or confirmed cumulative refund mismatch")
        j=db.execute("SELECT * FROM payment_processing WHERE payment_id=?",(payment_id,)).fetchone()
        if (not j or j["is_legacy"] or j["payment_state"]!="verified" or j["vpn_state"]!="done"
                or j["refund_state"] not in ("partial_review","full_review","full_done","full_queued","full_processing")):
            raise ValueError("Deposit refund requires independent review")
        credit=db.execute("SELECT * FROM balance_operations WHERE operation_id=?",("deposit:"+payment_id,)).fetchone()
        if (not credit or (credit["telegram_id"],credit["kind"],credit["delta_kopecks"],credit["actor_id"],credit["payment_id"])
                !=(owner,"deposit",total,None,payment_id)
                or credit["before_kopecks"]+total!=credit["after_kopecks"]):
            raise ValueError("Original credit inconsistent")
        previous=settled_refund(db,payment_id,owner)
        if previous>amount:
            raise ValueError("Refund settlement exceeds verified refund")
        if previous==amount:
            _close_full_deposit_refund(db, payment_id, amount, total)
            return "already_settled"
        # Do not interfere with any unresolved auto-renewal debit for the owner.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_renewal_operations'").fetchone():
            from auto_renewal import resolution_filter
            if db.execute("SELECT 1 FROM auto_renewal_operations WHERE telegram_id=? AND state IN ('reserved','needs_review')"+resolution_filter(db)+" LIMIT 1",(owner,)).fetchone():
                raise ValueError("Automatic renewal awaits reconciliation")
        delta=amount-previous
        oid=f"deposit-refund:{payment_id}:{amount}"
        _,changed=_apply_operation(db,oid,owner,"deposit_refund_adjust",-delta,actor=actor,
                                   payment_id=payment_id,allow_held=True)
        if not changed:
            raise ValueError("Existing debit without matching settlement")
        db.execute("""CREATE TABLE IF NOT EXISTS deposit_refund_settlements(
            payment_id TEXT NOT NULL,cumulative_kopecks INTEGER NOT NULL CHECK(cumulative_kopecks>0),
            delta_kopecks INTEGER NOT NULL CHECK(delta_kopecks>0),
            actor_id INTEGER NOT NULL,evidence TEXT NOT NULL,operation_id TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(payment_id,cumulative_kopecks))""")
        db.execute("""INSERT INTO deposit_refund_settlements(payment_id,cumulative_kopecks,delta_kopecks,
            actor_id,evidence,operation_id) VALUES(?,?,?,?,?,?)""",
            (payment_id,amount,delta,actor,evidence.strip(),oid))
        _close_full_deposit_refund(db, payment_id, amount, total)
    return "settled"
