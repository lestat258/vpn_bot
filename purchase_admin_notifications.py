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
from admin_notice_format import heading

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
    from marketing_checkout import completed_campaign
    campaign=completed_campaign(db,pid)
    campaign_line=""
    if campaign:
        from marketing_schema import percent,list_price
        cid,paid,bonus=campaign["campaign_id"],campaign["paid_days"],campaign["bonus_days"]
        if percent(campaign):
            campaign_line=f"Акция №{cid}: скидка {percent(campaign)}% · {paid} дн. за {rubles(campaign['price_kopecks']):.2f} ₽ вместо {rubles(list_price(campaign)):.2f} ₽\n"
        else:
            campaign_line=f"Акция №{cid}: {paid} + {bonus} дней = {paid+bonus} дней (подарок {bonus} дн.)\n"
    return (f"{heading(title,'success')}\n\nПользователь: {escape(name)}\n"
            f"Оплата: <b>{money} ₽</b>\nТариф: {escape(tariff_name)} · {days} дн.\n"
            f"{campaign_line}Заказ: №{escape(str(order)[:100])}\nКлюч: {key_name}\n\n"
            f"{status}. {delivered}.")


@contextmanager
def read_probe(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        db.execute("BEGIN")
        yield db


def purchase_work(path):
    with read_probe(path) as db:
        return exists(db,"purchase_admin_outbox") and exists(db,"settings") and bool(db.execute("""
            SELECT 1 FROM purchase_admin_outbox WHERE state='queued'
            AND (customer_card<>'pending' OR datetime(created_at)<=datetime('now','-2 minutes'))
            LIMIT 1""").fetchone())


def claim(path, *, include_owner=False):
    if not purchase_work(path):
        return None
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
    await drain_deferred_notices(path,sender=sender,limit=limit)
    await drain_review_notices(path,sender=sender,limit=limit)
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


# Deferred payment notices share the existing purchase-notice worker. The
# receipt is durable in the same transaction as the verified deferral, and
# unique per payment, not per retry. Completed-payment notices are independent.
def enqueue_deferred(db,payment_id,sid):
    db.execute("""CREATE TABLE IF NOT EXISTS deferred_payment_outbox(
        payment_id TEXT PRIMARY KEY,subscription_id INTEGER NOT NULL,
        customer_state TEXT NOT NULL DEFAULT 'queued',
        admin_state TEXT NOT NULL DEFAULT 'queued',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK(customer_state IN ('queued','attempting','sent','unconfirmed','skipped')),
        CHECK(admin_state IN ('queued','attempting','sent','unconfirmed','skipped')))""")
    db.execute("""INSERT OR IGNORE INTO deferred_payment_outbox(payment_id,subscription_id)
                  VALUES(?,?)""",(payment_id,sid))


def deferred_work(path):
    with read_probe(path) as db:
        # Keep cleanup of obsolete queued rows and interrupted sends intact.
        return exists(db,"deferred_payment_outbox") and bool(db.execute("""
            SELECT 1 FROM deferred_payment_outbox WHERE
            customer_state='queued' OR admin_state='queued'
            OR ((customer_state='attempting' OR admin_state='attempting')
                AND updated_at<=datetime('now','-2 minutes')) LIMIT 1""").fetchone())


def claim_deferred(path):
    if not deferred_work(path):
        return None
    with tx(path) as db:
        if not exists(db,"deferred_payment_outbox"):
            return None
        # A crashed send may already have reached Telegram. Never blindly
        # resend it; inform the admin that customer delivery is unconfirmed.
        for column in ("customer_state","admin_state"):
            db.execute(f"""UPDATE deferred_payment_outbox SET {column}='unconfirmed'
                WHERE {column}='attempting' AND updated_at<=datetime('now','-2 minutes')""")
            db.execute(f"""UPDATE deferred_payment_outbox SET {column}='skipped'
                WHERE {column}='queued' AND EXISTS(
                    SELECT 1 FROM payments p JOIN payment_processing j USING(payment_id)
                    WHERE p.payment_id=deferred_payment_outbox.payment_id
                      AND (p.status<>'pending' OR j.refund_state<>'none' OR j.vpn_state='done'))""")
        admin=None
        if exists(db,"settings"):
            row=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
            try:
                admin=configured_admin_id(row[0] if row else None)
            except ValueError:
                pass
        item=db.execute("""SELECT d.payment_id,d.subscription_id,p.telegram_id,p.amount_rub,
                                  d.customer_state,d.admin_state
            FROM deferred_payment_outbox d JOIN payments p USING(payment_id)
            JOIN payment_processing j USING(payment_id)
            JOIN subscriptions s ON s.id=d.subscription_id AND s.telegram_id=p.telegram_id
            WHERE p.status='pending' AND p.tariff_id>0 AND p.amount_rub>0
              AND j.payment_state='verified' AND j.vpn_state='not_started'
              AND j.is_legacy=0 AND j.refund_state='none'
              AND j.last_error=('waiting_visible_routes:' || d.subscription_id)
              AND (d.customer_state='queued' OR (? IS NOT NULL AND
                   d.customer_state IN ('sent','unconfirmed') AND d.admin_state='queued'))
            ORDER BY CASE WHEN d.customer_state='queued' THEN 0 ELSE 1 END,d.updated_at,d.payment_id
            LIMIT 1""",(admin,)).fetchone()
        if not item:
            return None
        pid,sid,owner,amount,customer_state,_=item
        stage="customer" if customer_state=="queued" else "admin"
        column=stage+"_state"
        if db.execute(f"""UPDATE deferred_payment_outbox SET {column}='attempting',
                updated_at=CURRENT_TIMESTAMP WHERE payment_id=? AND {column}='queued'""",(pid,)).rowcount!=1:
            return None
        order=""
        if "id" in {r[1] for r in db.execute("PRAGMA table_info(payments)")}:
            row=db.execute("SELECT id FROM payments WHERE payment_id=?",(pid,)).fetchone()
            if row:
                order=f"\nЗаказ: №{escape(str(row[0])[:100])}"
        money=f"{rubles(kopecks(amount,positive=True)):.2f}".replace(".",",")
        if stage=="customer":
            body=(f"<b>Оплата получена</b>\n\nСумма: <b>{money} ₽</b>{order}\n\n"
                  "Продление подписки временно отложено по техническим причинам. "
                  "Оплаченный срок будет добавлен автоматически после восстановления сервиса. "
                  "Мы сообщим вам о результате.\n\n"
                  "<b>Повторная оплата не требуется.</b>\n"
                  "Если нужна помощь, воспользуйтесь разделом «Вопросы» в меню.")
            recipient=owner
        else:
            delivery="отправлено" if customer_state=="sent" else "не подтверждено"
            body=(f"{heading('Продление ожидает исполнения','warning')}\n\nПользователь: ID {owner}\n"
                  f"Оплата: <b>{money} ₽</b>{order}\nКлюч: №{sid}\n\n"
                  "Платёж подтверждён, доступных маршрутов нет. Продление будет повторено автоматически.\n"
                  f"Уведомление клиенту: {delivery}.")
            recipient=admin
        return pid,stage,recipient,body,owner


def finish_deferred(path,pid,stage,state):
    if stage not in ("customer","admin") or state not in ("sent","unconfirmed","skipped"):
        raise ValueError("Invalid deferred notice result")
    column=stage+"_state"
    with tx(path) as db:
        db.execute(f"""UPDATE deferred_payment_outbox SET {column}=?,updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND {column}='attempting'""",(state,pid))


def still_deferred(path,pid):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        return bool(db.execute("""SELECT 1 FROM deferred_payment_outbox d
            JOIN payments p USING(payment_id) JOIN payment_processing j USING(payment_id)
            WHERE d.payment_id=? AND p.status='pending' AND j.payment_state='verified'
              AND j.is_legacy=0 AND j.refund_state='none' AND j.vpn_state='not_started'
              AND j.last_error=('waiting_visible_routes:' || d.subscription_id)""",(pid,)).fetchone())


async def drain_deferred_notices(path,*,sender=None,limit=20):
    for _ in range(limit):
        item=await asyncio.to_thread(claim_deferred,path)
        if item is None:
            return
        pid,stage,recipient,body,owner=item
        try:
            if not await asyncio.to_thread(still_deferred,path,pid):
                # If renewal is being retried, let the next verified deferral
                # requeue the unsent notice; never send an obsolete warning.
                with tx(path) as db:
                    column=stage+"_state"
                    db.execute(f"""UPDATE deferred_payment_outbox SET {column}='queued',updated_at=CURRENT_TIMESTAMP
                        WHERE payment_id=? AND {column}='attempting'""",(pid,))
                continue
            if sender is not None:
                delivery=sender(recipient,body)
            elif stage=="admin":
                delivery=send(recipient,body,owner)
            else:
                from payment_fulfillment import _telegram_notify
                delivery=_telegram_notify(recipient,body,None,include_guide=False)
            await asyncio.wait_for(delivery,30)
        except Exception as exc:
            LOG.warning("Deferred payment notice not confirmed: %s",type(exc).__name__)
            state="unconfirmed"
        else:
            state="sent"
        await asyncio.to_thread(finish_deferred,path,pid,stage,state)


# Reuse the purchase notice worker. No extra service, provider request or
# automatic renewal attempt is necessary to report a held payment.
def _review_scope(db):
    from payment_origin import native_sql,columns
    if not {"payment_state","vpn_state","refund_state","is_legacy","updated_at"}<=columns(db,"payment_processing"):
        return None
    if not {"id","payment_id","telegram_id","tariff_id","amount_rub","status","origin"}<=columns(db,"payments"):
        return None
    return native_sql(db)+""" AND p.status='pending' AND p.tariff_id>0
        AND j.payment_state='verified' AND j.refund_state='none' AND j.is_legacy=0
        AND (j.vpn_state='needs_review' OR
          (j.vpn_state='processing' AND j.updated_at<=datetime('now','-15 minutes')))"""


def review_work(path):
    with read_probe(path) as db:
        scope=_review_scope(db)
        if scope is None or not exists(db,"settings"):
            return False
        # Preserve the original lazy schema initialization on first use.
        if not (exists(db,"payment_review_outbox") and exists(db,"payment_admin_alerts")):
            return True
        if db.execute("""SELECT 1 FROM payment_review_outbox WHERE state='attempting'
            AND updated_at<=datetime('now','-2 minutes') LIMIT 1""").fetchone():
            return True
        return bool(db.execute("""SELECT 1 FROM payments p
            JOIN payment_processing j USING(payment_id)
            WHERE """+scope+""" AND NOT EXISTS(SELECT 1 FROM payment_review_outbox o
                WHERE o.payment_id=p.payment_id)
            AND NOT EXISTS(SELECT 1 FROM payment_admin_alerts a
                WHERE a.order_id=p.id AND a.category='vpn') LIMIT 1""").fetchone())


def claim_review(path):
    if not review_work(path):
        return None
    with tx(path) as db:
        scope=_review_scope(db)
        if scope is None or not exists(db,"settings"):
            return None
        row=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
        try:
            admin=configured_admin_id(row[0] if row else None)
        except ValueError:
            return None
        from payment_admin_alerts import ensure_alert_schema
        ensure_alert_schema(db)
        db.execute("""CREATE TABLE IF NOT EXISTS payment_review_outbox(
            payment_id TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK(state IN ('attempting','sent','unconfirmed','skipped')),
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""UPDATE payment_review_outbox SET state='unconfirmed'
            WHERE state='attempting' AND updated_at<=datetime('now','-2 minutes')""")
        item=db.execute("""SELECT p.payment_id,p.id,p.telegram_id,p.amount_rub,j.vpn_state
            FROM payments p JOIN payment_processing j USING(payment_id)
            WHERE """+scope+""" AND NOT EXISTS(SELECT 1 FROM payment_review_outbox o
                WHERE o.payment_id=p.payment_id)
            AND NOT EXISTS(SELECT 1 FROM payment_admin_alerts a
                WHERE a.order_id=p.id AND a.category='vpn')
            ORDER BY j.updated_at,p.id LIMIT 1""").fetchone()
        if not item:
            return None
        pid,order,owner,amount,state=item
        money=f"{rubles(kopecks(amount,positive=True)):.2f}".replace(".",",")
        detail=("Исполнение требует сверки." if state=="needs_review" else
                "Исполнение находится в обработке более 15 минут.")
        body=(f"{heading('Оплата требует внимания','warning')}\n\n"
              f"Заказ: №{escape(str(order))}\nПользователь: ID {owner}\n"
              f"Оплата: <b>{money} ₽</b>\n\n{detail}\n"
              "Платёж подтверждён, но завершение VPN-операции не подтверждено. "
              "Откройте журнал платежей в веб-админке. "
              "Не продлевайте ключ повторно без сверки.")
        # Both workers share the same category claim. An uncertain historical
        # delivery is never resent simply because its format has changed.
        if db.execute("""INSERT OR IGNORE INTO payment_admin_alerts(order_id,category)
            VALUES(?,'vpn')""",(order,)).rowcount!=1:
            return None
        db.execute("INSERT INTO payment_review_outbox(payment_id,state) VALUES(?,'attempting')",(pid,))
        return pid,admin,body,owner


def still_review(path,pid):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        scope=_review_scope(db)
        return bool(scope and db.execute("""SELECT 1 FROM payments p
            JOIN payment_processing j USING(payment_id) WHERE p.payment_id=? AND """+scope,(pid,)).fetchone())


def finish_review(path,pid,state):
    if state not in ("sent","unconfirmed","skipped"):
        raise ValueError("Invalid payment review notice state")
    with tx(path) as db:
        if db.execute("""UPDATE payment_review_outbox SET state=?,updated_at=CURRENT_TIMESTAMP
            WHERE payment_id=? AND state='attempting'""",(state,pid)).rowcount==1:
            if state=="skipped":
                db.execute("""DELETE FROM payment_admin_alerts WHERE category='vpn' AND state='attempted'
                    AND order_id=(SELECT id FROM payments WHERE payment_id=?)""",(pid,))
            else:
                db.execute("""UPDATE payment_admin_alerts SET state=? WHERE category='vpn' AND state='attempted'
                    AND order_id=(SELECT id FROM payments WHERE payment_id=?)""",(state,pid))


async def drain_review_notices(path,*,sender=None,limit=20):
    for _ in range(limit):
        item=await asyncio.to_thread(claim_review,path)
        if item is None:
            return
        pid,recipient,body,owner=item
        try:
            if not await asyncio.to_thread(still_review,path,pid):
                await asyncio.to_thread(finish_review,path,pid,"skipped")
                continue
            delivery=send(recipient,body,owner) if sender is None else sender(recipient,body)
            await asyncio.wait_for(delivery,30)
        except Exception as exc:
            LOG.warning("Payment review notice not confirmed: %s",type(exc).__name__)
            state="unconfirmed"
        else:
            state="sent"
        await asyncio.to_thread(finish_review,path,pid,state)
