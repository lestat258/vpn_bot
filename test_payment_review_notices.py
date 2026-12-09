import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from purchase_admin_notifications import claim_review,drain_review_notices


class ReviewNoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('admin_id','42');
                CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,
                    telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT,origin TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,
                    payment_state TEXT,vpn_state TEXT,refund_state TEXT,is_legacy INTEGER,updated_at TEXT);
                INSERT INTO payments VALUES
                    (209,'review',10,1,120,'pending','native'),
                    (210,'fresh',10,1,120,'pending','native'),
                    (211,'stuck',11,1,120,'pending','native'),
                    (212,'done',11,1,120,'paid','native'),
                    (213,'old',11,1,120,'pending','historical'),
                    (214,'refund',11,1,120,'pending','native'),
                    (215,'deferred',11,1,120,'pending','native');
                INSERT INTO payment_processing VALUES
                    ('review','verified','needs_review','none',0,CURRENT_TIMESTAMP),
                    ('fresh','verified','processing','none',0,CURRENT_TIMESTAMP),
                    ('stuck','verified','processing','none',0,datetime('now','-16 minutes')),
                    ('done','verified','done','none',0,CURRENT_TIMESTAMP),
                    ('old','verified','needs_review','none',0,CURRENT_TIMESTAMP),
                    ('refund','verified','needs_review','full_queued',0,CURRENT_TIMESTAMP),
                    ('deferred','verified','not_started','none',0,CURRENT_TIMESTAMP);
            """)
        self.sender=AsyncMock()

    def rows(self):
        with sqlite3.connect(self.path) as db:
            return dict(db.execute("SELECT payment_id,state FROM payment_review_outbox"))

    def payment_states(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT * FROM payment_processing ORDER BY payment_id").fetchall()

    async def test_only_review_and_stale_processing_alert_once(self):
        before=self.payment_states()
        await drain_review_notices(self.path,sender=self.sender)
        await drain_review_notices(self.path,sender=self.sender)
        self.assertEqual(self.rows(),{"review":"sent","stuck":"sent"})
        self.assertEqual(self.sender.await_count,2)
        for call in self.sender.await_args_list:
            self.assertEqual(call.args[0],42)
            self.assertIn("Оплата требует внимания",call.args[1])
        self.assertEqual(self.payment_states(),before)

    async def test_ambiguous_delivery_never_replayed(self):
        self.sender.side_effect=TimeoutError()
        await drain_review_notices(self.path,sender=self.sender)
        await drain_review_notices(self.path,sender=self.sender)
        self.assertEqual(self.rows(),{"review":"unconfirmed","stuck":"unconfirmed"})
        self.assertEqual(self.sender.await_count,2)

    async def test_crashed_claim_not_replayed(self):
        item=claim_review(self.path)
        self.assertEqual(item[0],"stuck")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_review_outbox SET updated_at=datetime('now','-3 minutes')")
        await drain_review_notices(self.path,sender=self.sender)
        self.assertEqual(self.rows(),{"stuck":"unconfirmed","review":"sent"})
        self.sender.assert_awaited_once()

    async def test_missing_admin_does_not_consume_alert(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM settings")
        await drain_review_notices(self.path,sender=self.sender)
        self.sender.assert_not_awaited()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO settings VALUES('admin_id','42')")
        await drain_review_notices(self.path,sender=self.sender)
        self.assertEqual(self.sender.await_count,2)


    async def test_old_alert_and_detailed_worker_share_durable_claim(self):
        from payment_admin_alerts import drain_alerts
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE payment_processing ADD COLUMN tax_state TEXT DEFAULT 'done'")
            db.execute("""CREATE TABLE payment_admin_alerts(
                order_id INTEGER,category TEXT,state TEXT DEFAULT 'attempted',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(order_id,category))""")
            db.execute("INSERT INTO payment_admin_alerts(order_id,category,state) VALUES(209,'vpn','sent')")
            db.execute("UPDATE payment_processing SET tax_state='needs_review' WHERE payment_id='review'")
        await drain_alerts(self.path,sender=self.sender)
        await drain_review_notices(self.path,sender=self.sender)
        await drain_alerts(self.path,sender=self.sender)
        await drain_review_notices(self.path,sender=self.sender)
        self.assertEqual(self.sender.await_count,3)
        messages=[call.args[1] for call in self.sender.await_args_list]
        self.assertEqual(sum("Заказ №209" in m and "Формирование чека" in m for m in messages),1)
        self.assertEqual(sum("Заказ: №211" in m for m in messages),1)
        self.assertEqual(sum("Заказ №214" in m for m in messages),1)
        self.assertEqual(self.rows(),{"stuck":"sent"})
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM payment_admin_alerts WHERE order_id=211 AND category='vpn'").fetchone(),("sent",))
