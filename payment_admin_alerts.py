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


def claim_alerts(path):
    # Explicit recipient only; no hard-coded fallback.
    with transaction(path) as db:
        row = db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
        if not row or not str(row[0]).isdigit() or int(row[0]) <= 0:
            return None, []
        recipient = int(row[0])
        ensure_alert_schema(db)
        from purchase_admin_notifications import _review_scope,exists
        scope=_review_scope(db)
        # Detailed notices own the verified, unfulfilled subscription subset.
        # All other VPN incidents retain the existing generic alert path.
        detailed={r[0] for r in db.execute("""SELECT p.id FROM payments p
            JOIN payment_processing j USING(payment_id) WHERE """+scope)} if scope else set()
        if exists(db,"payment_review_outbox"):
            # Preserve claims recorded by the earlier candidate, even if its
            # detailed outbox is already sent or delivery is uncertain.
            db.execute("""INSERT OR IGNORE INTO payment_admin_alerts(order_id,category,state)
                SELECT p.id,'vpn',CASE o.state WHEN 'sent' THEN 'sent'
                   WHEN 'attempting' THEN 'attempted' ELSE 'unconfirmed' END
                FROM payment_review_outbox o JOIN payments p USING(payment_id)
                WHERE o.state<>'skipped'""")
        rows = db.execute("""
            SELECT p.id, j.payment_state, j.vpn_state, j.tax_state, j.refund_state,
                   COALESCE(datetime(j.updated_at)<=datetime('now','-15 minutes'),0) AS stale
              FROM payments p JOIN payment_processing j USING(payment_id)
             WHERE """+native_sql(db)+"""
               AND p.amount_rub>0 AND j.is_legacy=0
             ORDER BY p.id
        """).fetchall()
        alerts = []
        for row in rows:
            categories = []
            if row["payment_state"] == "needs_review":
                categories.append("payment")
            if row["id"] not in detailed and (row["vpn_state"] == "needs_review" or
                    (row["stale"] and row["vpn_state"] == "processing")):
                categories.append("vpn")
            if row["tax_state"] == "needs_review" or (row["stale"] and row["tax_state"] in ("queued","processing")):
                categories.append("tax")
            if row["refund_state"] in ("partial_review","full_review") or (row["stale"] and row["refund_state"] in ("full_queued","full_processing")):
                categories.append("refund")
            for category in categories:
                cur = db.execute("INSERT OR IGNORE INTO payment_admin_alerts(order_id,category) VALUES (?,?)",(row["id"],category))
                if cur.rowcount:
                    alerts.append((row["id"],category))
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
