"""Durable at-most-one-attempt referral notifications. No VPN or balance effects."""
import asyncio
import logging
import sqlite3
from contextlib import closing, contextmanager
from decimal import Decimal
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from referral_accrual import enabled, table_exists, valid_sql, credited_units

LOG = logging.getLogger(__name__)


def enqueue(db, payment_id, promoted):
    # Called inside the same transaction as the award; never backfill.
    db.execute("""CREATE TABLE IF NOT EXISTS referral_notification_outbox(
        payment_id TEXT PRIMARY KEY,
        promoted INTEGER NOT NULL CHECK(promoted IN (0,1)),
        state TEXT NOT NULL DEFAULT 'queued'
            CHECK(state IN ('queued','attempting','sent','unconfirmed','skipped')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_referral_notification_state
        ON referral_notification_outbox(state,created_at)""")
    db.execute("INSERT INTO referral_notification_outbox(payment_id,promoted) VALUES(?,?)",
               (payment_id,int(promoted)))


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",
                                  uri=True,timeout=15)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def queued_work(path):
    # No writer lock when the feature is paused or the outbox is idle.
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        db.execute("BEGIN")
        return (enabled(db) and all(table_exists(db,t) for t in (
            "referral_notification_outbox","referral_redemption_links","referral_redemptions"))
            and bool(db.execute("SELECT 1 FROM referral_notification_outbox WHERE state='queued' LIMIT 1").fetchone()))


def claim(path):
    if not queued_work(path):
        return None
    with transaction(path) as db:
        if not enabled(db) or not all(table_exists(db,t) for t in (
            "referral_notification_outbox","referral_redemption_links","referral_redemptions")):
            return None
        # One row at a time, with a durable claim before any Telegram call.
        units_expr=credited_units(db)
        row=db.execute(f"""SELECT n.payment_id,n.promoted,a.recipient_id,a.level_name,
            a.rate_percent,{units_expr},a.action,r.target_ms FROM referral_notification_outbox n
            JOIN referral_purchase_awards a USING(payment_id)
            JOIN referral_redemption_links l USING(payment_id)
            JOIN referral_redemptions r ON r.request_id=l.request_id AND r.owner=a.recipient_id
                 AND r.centidays={units_expr} AND r.state='done'
            WHERE n.state='queued' ORDER BY n.created_at,n.payment_id LIMIT 1""").fetchone()
        if not row:
            return None
        pid,promoted,recipient,name,rate,units,action,target_ms=row
        valid=db.execute("SELECT 1 "+valid_sql(db)+" AND a.payment_id=?",(recipient,pid)).fetchone()
        available=db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",
                             (recipient,)).fetchone()
        state="attempting" if valid and available else "skipped"
        db.execute("""UPDATE referral_notification_outbox SET state=?,updated_at=CURRENT_TIMESTAMP
                      WHERE payment_id=? AND state='queued'""",(state,pid))
        return (pid,recipient,message(name,rate,units,action,promoted,target_ms,db=db)) if state=="attempting" else (pid,None,None)


def message(name,rate,units,action,promoted,target_ms,*,db=None):
    from customer_texts import render, Fragment
    days=format(Decimal(units)/100,".2f").rstrip("0").rstrip(".").replace(".",",")
    description="Ваш друг продлил подписку." if action=="renew" else "Ваш друг оплатил подписку."
    promotion=Fragment("\n\n"+render(None,"text_referral_promotion",db=db,level=name,rate=rate) if promoted else "")
    expiry=datetime.fromtimestamp(target_ms/1000,timezone.utc).strftime("%d.%m.%Y")
    return render(None,"text_referral_award",db=db,bonus_days=days,purchase_description=description,
                  promotion_line=promotion,end_date=expiry)


def finish(path,pid,state):
    if state not in ("sent","unconfirmed"):
        raise ValueError("Invalid notification result")
    with transaction(path) as db:
        db.execute("""UPDATE referral_notification_outbox SET state=?,updated_at=CURRENT_TIMESTAMP
                      WHERE payment_id=? AND state='attempting'""",(state,pid))


async def send(recipient,text):
    from payment_fulfillment import _telegram_notify
    await _telegram_notify(recipient,text,None,include_guide=False)


async def drain(path, *, sender=None, limit=20):
    for _ in range(limit):
        item=await asyncio.to_thread(claim,path)
        if item is None:
            return
        pid,recipient,text=item
        if recipient is None:
            continue
        try:
            await asyncio.wait_for((sender or send)(recipient,text),30)
        except Exception as exc:
            LOG.warning("Referral notification delivery unconfirmed: %s",type(exc).__name__)
            state="unconfirmed"
        else:
            state="sent"
        # Cancellation or a crash can leave 'attempting'; never replay it.
        await asyncio.to_thread(finish,path,pid,state)


async def notification_worker(path, *, interval=15):
    while True:
        try:
            await drain(path)
        except Exception as exc:
            LOG.error("Referral notification worker unavailable: %s",type(exc).__name__)
        await asyncio.sleep(interval)
