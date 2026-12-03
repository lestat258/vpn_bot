"""First-paid-order policy for explicitly restricted manual promo codes.

Ordinary promotions are unchanged. Trial payments and balance deposits are
not paid subscription purchases. Pending or ambiguous paid checkout attempts
block eligibility until reconciliation.
"""
from contextlib import contextmanager,closing
import fcntl
import sqlite3
import time
from pathlib import Path


def exists(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS promo_first_purchase_policy(
        promocode_id INTEGER PRIMARY KEY,tariff_id INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE TABLE IF NOT EXISTS promo_first_purchase_checkouts(
        checkout_id TEXT PRIMARY KEY,promocode_id INTEGER NOT NULL,telegram_id INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS ordinary_checkout_attempts_v23(
        checkout_id TEXT PRIMARY KEY,telegram_id INTEGER NOT NULL,tariff_id INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('started','attached')),
        payment_id TEXT,created_at INTEGER NOT NULL)""")


def policy_for(db,promo_id):
    if not exists(db,"promo_first_purchase_policy"):
        return None
    row=db.execute("SELECT tariff_id FROM promo_first_purchase_policy WHERE promocode_id=?",(promo_id,)).fetchone()
    return row[0] if row else None


def first_paid_eligible(db,owner):
    if db.execute("""SELECT 1 FROM payments WHERE telegram_id=? AND tariff_id>0
        AND amount_rub>0 AND status IN ('paid','pending') LIMIT 1""",(owner,)).fetchone():
        return False
    if exists(db,"ordinary_checkout_attempts_v23") and db.execute("""SELECT 1
        FROM ordinary_checkout_attempts_v23 WHERE telegram_id=? AND state='started' LIMIT 1""",(owner,)).fetchone():
        return False
    # Any previously consumed restricted discount is a permanent marker even
    # if an administrator later archives or removes its payment history.
    if exists(db,"promo_first_purchase_checkouts") and exists(db,"promo_reservations"):
        if db.execute("""SELECT 1 FROM promo_first_purchase_checkouts c JOIN promo_reservations r
             USING(checkout_id) WHERE c.telegram_id=? AND r.state IN ('reserved','attached','consumed') LIMIT 1""",(owner,)).fetchone():
            return False
    return True


def restricted_grant(db,owner,value):
    if not exists(db,"manual_promo_grants") or not exists(db,"promo_first_purchase_policy"):
        return None
    row=db.execute("""SELECT g.promocode_id,p.tariff_id FROM manual_promo_grants g
         JOIN promo_first_purchase_policy p ON p.promocode_id=g.promocode_id
         WHERE g.telegram_id=? AND g.value=?""",(owner,value)).fetchone()
    return tuple(row) if row else None


def open_restricted(db,owner):
    return exists(db,"promo_first_purchase_checkouts") and exists(db,"promo_reservations") and bool(
        db.execute("""SELECT 1 FROM promo_first_purchase_checkouts c JOIN promo_reservations r USING(checkout_id)
             WHERE c.telegram_id=? AND r.state IN ('reserved','attached') LIMIT 1""",(owner,)).fetchone())


def bind_restricted(db,checkout_id,owner,promo_id):
    ensure_schema(db)
    db.execute("INSERT INTO promo_first_purchase_checkouts VALUES(?,?,?)",(checkout_id,promo_id,owner))


@contextmanager
def owner_checkout_lock(path,owner):
    if type(owner) is not int or not 0<owner<2**63:
        raise ValueError("Invalid checkout owner")
    # Serialize actual provider creation across bot/admin processes. Hash
    # buckets avoid unbounded lock files; collision only serializes users.
    lock=Path(path).resolve().with_name(f".paid-checkout-{owner%256:03d}.lock")
    with lock.open("a") as handle:
        fcntl.flock(handle,fcntl.LOCK_EX)
        yield


def begin_ordinary(path,checkout_id,owner,tariff_id):
    with closing(sqlite3.connect(path,timeout=15)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        ensure_schema(db)
        row=db.execute("SELECT telegram_id,tariff_id,state FROM ordinary_checkout_attempts_v23 WHERE checkout_id=?",(checkout_id,)).fetchone()
        if row:
            # Do not silently repeat an ambiguous or completed attempt.
            raise ValueError("Existing checkout attempt requires reconciliation")
        db.execute("""INSERT INTO ordinary_checkout_attempts_v23(checkout_id,telegram_id,tariff_id,state,created_at)
            VALUES(?,?,?,'started',?)""",(checkout_id,owner,tariff_id,int(time.time())))


def finish_ordinary(db,checkout_id,pid):
    if db.execute("""UPDATE ordinary_checkout_attempts_v23 SET state='attached',payment_id=?
        WHERE checkout_id=? AND state='started'""",(pid,checkout_id)).rowcount!=1:
        raise ValueError("Checkout attempt not confirmed")


def configure_unused(db,promo_id,tariff_id):
    """For future authenticated admin activation. No promotion is enabled here."""
    if type(promo_id) is not int or promo_id<=0 or type(tariff_id) is not int or tariff_id<=0:
        raise ValueError("Некорректный промокод или тариф")
    ensure_schema(db)
    promo=db.execute("""SELECT used_count,trigger_type FROM promocodes WHERE id=?""",(promo_id,)).fetchone()
    if not promo or promo[0]!=0 or promo[1]!="manual":
        raise ValueError("Только новый ручной промокод")
    if db.execute("SELECT 1 FROM promocode_uses WHERE promocode_id=? LIMIT 1",(promo_id,)).fetchone():
        raise ValueError("Промокод уже применяли")
    if not db.execute("""SELECT 1 FROM tariffs WHERE id=? AND is_active=1 AND price_rub>0
        AND duration_days=30 AND lower(trim(name))<>'admin tariff'""",(tariff_id,)).fetchone():
        raise ValueError("Выберите действующий месячный тариф")
    db.execute("INSERT INTO promo_first_purchase_policy(promocode_id,tariff_id) VALUES(?,?)",(promo_id,tariff_id))
