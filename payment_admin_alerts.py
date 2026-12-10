"""Alert on durable review/stalled states, never replay ambiguous Telegram delivery."""
import asyncio
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from tax_fulfillment import transaction
from payment_origin import native_sql
from admin_notice_format import heading

LOG = logging.getLogger(__name__)
LABELS = {
    "payment": "Проверка оплаты",
    "vpn": "Выдача или продление подписки",
    "tax": "Формирование чека",
    "refund": "Обработка возврата",
}


def ensure_alert_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS payment_admin_alerts (
        order_id INTEGER NOT NULL, category TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'attempted',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(order_id, category)
    )""")


def _recipient(db):
    row = db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    if not row or not str(row[0]).isdigit() or int(row[0]) <= 0:
        return None
    return int(row[0])


# Both the read probe and the write-side claim use the same eligibility
# rules. The read result never authorizes a send or reserves an order.
def _pending_alerts(db):
    from purchase_admin_notifications import _review_scope
    scope = _review_scope(db)
    detailed = {r[0] for r in db.execute("""SELECT p.id FROM payments p
        JOIN payment_processing j USING(payment_id) WHERE """+scope)} if scope else set()
    rows = db.execute("""
        SELECT p.id, j.payment_state, j.vpn_state, j.tax_state, j.refund_state,
               COALESCE(datetime(j.updated_at)<=datetime('now','-15 minutes'),0) AS stale
          FROM payments p JOIN payment_processing j USING(payment_id)
         WHERE """+native_sql(db)+"""
           AND p.amount_rub>0 AND j.is_legacy=0
           AND (j.payment_state='needs_review'
             OR j.vpn_state IN ('needs_review','processing')
             OR j.tax_state IN ('needs_review','queued','processing')
             OR j.refund_state IN ('partial_review','full_review','full_queued','full_processing'))
         ORDER BY p.id
    """)
    for order, payment, vpn, tax, refund, stale in rows:
        categories = []
        if payment == "needs_review":
            categories.append("payment")
        if order not in detailed and (vpn == "needs_review" or (stale and vpn == "processing")):
            categories.append("vpn")
        if tax == "needs_review" or (stale and tax in ("queued","processing")):
            categories.append("tax")
        if refund in ("partial_review","full_review") or (stale and refund in ("full_queued","full_processing")):
            categories.append("refund")
        for category in categories:
            if not db.execute("SELECT 1 FROM payment_admin_alerts WHERE order_id=? AND category=?",
                              (order,category)).fetchone():
                yield order,category


def _alert_probe(path):
    from purchase_admin_notifications import read_probe, exists
    with read_probe(path) as db:
        recipient = _recipient(db)
        if recipient is None:
            return None, False
        # Keep lazy schema initialization and earlier detailed-outbox claims.
        if not exists(db,"payment_admin_alerts"):
            return recipient, True
        if exists(db,"payment_review_outbox") and db.execute("""
            SELECT 1 FROM payment_review_outbox o JOIN payments p USING(payment_id)
            WHERE o.state<>'skipped' AND NOT EXISTS(
                SELECT 1 FROM payment_admin_alerts a WHERE a.order_id=p.id AND a.category='vpn')
            LIMIT 1
        """).fetchone():
            return recipient, True
        return recipient, next(_pending_alerts(db), None) is not None


def alert_work(path):
    return _alert_probe(path)[1]


def claim_alerts(path):
    recipient, work = _alert_probe(path)
    if not work:
        return recipient, []
    with transaction(path) as db:
        recipient = _recipient(db)
        if recipient is None:
            return None, []
        ensure_alert_schema(db)
        from purchase_admin_notifications import exists
        if exists(db,"payment_review_outbox"):
            # Preserve claims recorded by the earlier candidate, even if its
            # detailed outbox is already sent or delivery is uncertain.
            db.execute("""INSERT OR IGNORE INTO payment_admin_alerts(order_id,category,state)
                SELECT p.id,'vpn',CASE o.state WHEN 'sent' THEN 'sent'
                   WHEN 'attempting' THEN 'attempted' ELSE 'unconfirmed' END
                FROM payment_review_outbox o JOIN payments p USING(payment_id)
                WHERE o.state<>'skipped'""")
        alerts = []
        for order,category in list(_pending_alerts(db)):
            cur = db.execute("INSERT OR IGNORE INTO payment_admin_alerts(order_id,category) VALUES (?,?)",
                             (order,category))
            if cur.rowcount:
                alerts.append((order,category))
        return recipient, alerts


def finish(path,order_id,category,state):
    with transaction(path) as db:
        db.execute("UPDATE payment_admin_alerts SET state=? WHERE order_id=? AND category=? AND state='attempted'",
                   (state,order_id,category))


async def send(recipient, message):
    from payment_fulfillment import _telegram_notify
    await _telegram_notify(recipient,message,None,include_guide=False)


async def drain_alerts(path, *, sender=None):
    recipient, alerts = await asyncio.to_thread(claim_alerts,path)
    for order_id,category in alerts:
        try:
            await asyncio.wait_for((sender or send)(recipient,
                f"{heading('Оплата требует внимания','warning')}\n\nЗаказ №{order_id}\n{LABELS[category]}: требуется внимание.\nОткройте раздел «Оплаты»."),30)
        except Exception as exc:
            LOG.warning("Admin alert delivery not confirmed: %s",type(exc).__name__)
            state = "unconfirmed"
        else:
            state = "sent"
        await asyncio.to_thread(finish,path,order_id,category,state)


async def alert_worker(path):
    while True:
        try:
            await drain_alerts(path)
        except Exception as exc:
            LOG.error("Admin alert worker error: %s",type(exc).__name__)
        await asyncio.sleep(30)
