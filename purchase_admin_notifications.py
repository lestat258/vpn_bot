"""Admin notices for newly completed paid subscription fulfillment.

Queue in the payment transaction, never backfill historic purchases. A
customer-card delivery outcome releases the notice; an interrupted card send
is reported as unconfirmed after a short grace period. Claim before Telegram
send, never automatically retry an ambiguous external effect.
"""
import asyncio
import logging
import sqlite3
from contextlib import closing,contextmanager
from html import escape
from pathlib import Path
from balance_ledger import kopecks,rubles
from broadcast_content import configured_admin_id

LOG=logging.getLogger(__name__)


def exists(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def enqueue(db,payment_id,subscription_id,action,duration_days):
    if action not in ("new_key","renew") or type(duration_days) is not int or duration_days<=0:
        return
    row=db.execute("""SELECT telegram_id,tariff_id,amount_rub FROM payments
        WHERE payment_id=? AND tariff_id>0 AND amount_rub>0 AND status='paid'""",(payment_id,)).fetchone()
    if not row:
        return
    owner,tariff,amount=row
    db.execute("""CREATE TABLE IF NOT EXISTS purchase_admin_outbox(
        payment_id TEXT PRIMARY KEY,owner INTEGER NOT NULL,tariff_id INTEGER NOT NULL,
        amount_kopecks INTEGER NOT NULL,subscription_id INTEGER NOT NULL,action TEXT NOT NULL,
        duration_days INTEGER NOT NULL,customer_card TEXT NOT NULL DEFAULT 'pending'
        CHECK(customer_card IN ('pending','sent','unconfirmed')),
        state TEXT NOT NULL DEFAULT 'queued'
        CHECK(state IN ('queued','attempting','sent','unconfirmed','skipped')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""INSERT OR IGNORE INTO purchase_admin_outbox
        (payment_id,owner,tariff_id,amount_kopecks,subscription_id,action,duration_days)
        VALUES(?,?,?,?,?,?,?)""",(payment_id,owner,tariff,kopecks(amount,positive=True),
                                  subscription_id,action,duration_days))


@contextmanager
def tx(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=15)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def customer_result(path,payment_id,confirmed):
    with tx(path) as db:
        if exists(db,"purchase_admin_outbox"):
            db.execute("""UPDATE purchase_admin_outbox SET customer_card=?,updated_at=CURRENT_TIMESTAMP
                WHERE payment_id=? AND customer_card='pending'""",
                ("sent" if confirmed else "unconfirmed",payment_id))


def message(db,row):
    pid,owner,tariff,amount,sub,action,days,card=row
    order=pid
    if "id" in {r[1] for r in db.execute("PRAGMA table_info(payments)")}:
        value=db.execute("SELECT id FROM payments WHERE payment_id=?",(pid,)).fetchone()
        if value:
            order=str(value[0])
    title="Продление подписки" if action=="renew" else "Новая покупка"
    name=f"ID {owner}"
    if exists(db,"users"):
        cols={r[1] for r in db.execute("PRAGMA table_info(users)")}
        if {"username","first_name","telegram_id"}<=cols:
            u=db.execute("SELECT username,first_name FROM users WHERE telegram_id=?",(owner,)).fetchone()
            if u:
                username,first=u
                name=" · ".join([str(v)[:100] for v in (first,("@"+username.lstrip("@")) if username else None,f"ID {owner}") if v])
    tariff_name=f"Тариф №{tariff}"
    if exists(db,"tariffs"):
        v=db.execute("SELECT name FROM tariffs WHERE id=?",(tariff,)).fetchone()
        if v:
            tariff_name=str(v[0])[:150]
    # Use the actual fulfilled subscription, not another active key or
    # a synthesized name. No panel request is needed to send this notice.
    key_name="не найдено в записи подписки"
    if exists(db,"subscriptions"):
        cols={r[1] for r in db.execute("PRAGMA table_info(subscriptions)")}
        if {"id","telegram_id","xui_email"}<=cols:
            v=db.execute("SELECT xui_email FROM subscriptions WHERE id=? AND telegram_id=?",(sub,owner)).fetchone()
            if v and isinstance(v[0],str) and v[0].strip() and len(v[0])<=512 and not any(ord(c)<32 or ord(c)==127 for c in v[0]):
                from subscription_renewal import display_key_name
                key_name="<code>"+escape(display_key_name(v[0]))+"</code>"
    money=f"{rubles(amount):.2f}".replace(".",",")
    status="Ключ выдан" if action=="new_key" else "Ключ продлён"
    delivered="Карточка отправлена клиенту" if card=="sent" else "Отправка карточки клиенту не подтверждена"
    return (f"<b>{title}</b>\n\nПользователь: {escape(name)}\n"
            f"Оплата: <b>{money} ₽</b>\nТариф: {escape(tariff_name)} · {days} дн.\n"
            f"Заказ: №{escape(str(order)[:100])}\nКлюч: {key_name}\n\n"
            f"{status}. {delivered}.")


def claim(path, *, include_owner=False):
    with tx(path) as db:
        if not exists(db,"purchase_admin_outbox") or not exists(db,"settings"):
            return None
        row=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
        try:
            recipient=configured_admin_id(row[0] if row else None)
        except ValueError:
            return None
        item=db.execute("""SELECT payment_id,owner,tariff_id,amount_kopecks,subscription_id,
            action,duration_days,customer_card FROM purchase_admin_outbox
            WHERE state='queued' AND (customer_card<>'pending' OR datetime(created_at)<=datetime('now','-2 minutes'))
            ORDER BY created_at,payment_id LIMIT 1""").fetchone()
        if not item:
            return None
        pid=item[0]
        if db.execute("""UPDATE purchase_admin_outbox SET state='attempting',updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND state='queued'""",(pid,)).rowcount!=1:
            return None
        result = (pid,recipient,message(db,item))
        return (*result, item[1]) if include_owner else result


def finish(path,pid,state):
    if state not in ("sent","unconfirmed"):
        raise ValueError("Invalid notice result")
    with tx(path) as db:
        db.execute("""UPDATE purchase_admin_outbox SET state=?,updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND state='attempting'""",(state,pid))


async def send(recipient,text,owner):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from payment_fulfillment import _telegram_notify
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть профиль", callback_data=f"notice_admin_user_{int(owner)}")
    ]])
    await _telegram_notify(recipient,text,None,include_guide=False,reply_markup=markup)


async def drain(path,*,sender=None,limit=20):
    for _ in range(limit):
        item=await asyncio.to_thread(claim,path,include_owner=True)
        if item is None:
            return
        pid,recipient,text,owner=item
        try:
            delivery = send(recipient,text,owner) if sender is None else sender(recipient,text)
            await asyncio.wait_for(delivery,30)
        except Exception as exc:
            LOG.warning("Purchase notice not confirmed: %s",type(exc).__name__)
            state="unconfirmed"
        else:
            state="sent"
        await asyncio.to_thread(finish,path,pid,state)


async def worker(path,*,interval=2):
    while True:
        try:
            await drain(path)
        except Exception as exc:
            LOG.warning("Purchase notice worker unavailable: %s",type(exc).__name__)
        await asyncio.sleep(interval)
