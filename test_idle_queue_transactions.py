"""Idle read probes must never acquire the write transaction; live work is rechecked."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import contextmanager
import tariff_schedule as prices
import purchase_admin_notifications as notices


class IdleQueueTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('admin_id','42');
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,is_active INTEGER);
                INSERT INTO tariffs VALUES(1,'Month',120,30,1);
                CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,
                    telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT,origin TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,payment_state TEXT,
                    vpn_state TEXT,refund_state TEXT,is_legacy INTEGER,updated_at TEXT);
                INSERT INTO payments VALUES(1,'order',10,1,120,'paid','native');
                INSERT INTO payment_processing VALUES('order','verified','done','none',0,CURRENT_TIMESTAMP);
            """)
            prices.schema(db)
            db.execute("INSERT INTO tariff_price_schedule_v23(tariff_id,old_kopecks,new_kopecks,due_at,created_at) VALUES(1,12000,15000,100,1)")
            notices.enqueue(db,"order",1,"new_key",30)
        # Preserve schema initialization before testing the idle path.
        self.assertIsNone(notices.claim_review(self.path))

    def test_idle_while_another_writer_holds_lock(self):
        with sqlite3.connect(self.path) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch.object(prices,"tx",side_effect=AssertionError("writer acquired")), patch.object(notices,"tx",side_effect=AssertionError("writer acquired")):
                self.assertEqual(prices.apply_due(self.path,now=99),0)
                self.assertIsNone(notices.claim(self.path))
                self.assertIsNone(notices.claim_deferred(self.path))
                self.assertIsNone(notices.claim_review(self.path))
            writer.rollback()

    def test_due_price_and_eligible_purchase(self):
        self.assertEqual(prices.apply_due(self.path,now=100),1)
        notices.customer_result(self.path,"order",True)
        item=notices.claim(self.path,include_owner=True)
        self.assertEqual(item[0],"order")
        self.assertEqual(item[-1],10)
        self.assertIsNone(notices.claim(self.path))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT price_rub FROM tariffs").fetchone(),(150,))
            self.assertEqual(db.execute("SELECT amount_rub FROM payments").fetchone(),(120,))

    def test_purchase_rechecks_after_probe(self):
        notices.customer_result(self.path,"order",True)
        original=notices.tx
        @contextmanager
        def intervening_claim(path):
            with original(path) as db:
                db.execute("UPDATE purchase_admin_outbox SET state='attempting' WHERE payment_id='order'")
            with original(path) as db:
                yield db
        with patch.object(notices,"tx",intervening_claim):
            self.assertIsNone(notices.claim(self.path))

    def test_price_rechecks_after_probe(self):
        original=prices.tx
        @contextmanager
        def intervening_cancel(path):
            with original(path) as db:
                db.execute("UPDATE tariff_price_schedule_v23 SET state='cancelled'")
            with original(path) as db:
                yield db
        with patch.object(prices,"tx",intervening_cancel):
            self.assertEqual(prices.apply_due(self.path,now=100),0)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT price_rub FROM tariffs").fetchone(),(120,))

    def test_deferred_terminal_and_interrupted(self):
        with sqlite3.connect(self.path) as db:
            notices.enqueue_deferred(db,"order",1)
            db.execute("UPDATE deferred_payment_outbox SET customer_state='sent',admin_state='sent'")
        with patch.object(notices,"tx",side_effect=AssertionError("writer acquired")):
            self.assertIsNone(notices.claim_deferred(self.path))
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER)")
            db.execute("ALTER TABLE payment_processing ADD COLUMN last_error TEXT")
            db.execute("UPDATE deferred_payment_outbox SET admin_state='attempting',updated_at=datetime('now','-3 minutes')")
        self.assertIsNone(notices.claim_deferred(self.path))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT admin_state FROM deferred_payment_outbox").fetchone(),("unconfirmed",))

    def test_review_new_work_and_stale_claim(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payments SET status='pending'")
            db.execute("UPDATE payment_processing SET vpn_state='needs_review'")
        self.assertEqual(notices.claim_review(self.path)[0],"order")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_review_outbox SET updated_at=datetime('now','-3 minutes')")
        self.assertIsNone(notices.claim_review(self.path))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM payment_review_outbox").fetchone(),("unconfirmed",))
        with patch.object(notices,"tx",side_effect=AssertionError("writer acquired")):
            self.assertIsNone(notices.claim_review(self.path))


class OtherIdleQueues(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('admin_id','42'),('referral_accrual_enabled','true');
                CREATE TABLE referral_redemption_links(payment_id TEXT,request_id TEXT);
                CREATE TABLE referral_redemptions(request_id TEXT);
            """)
            from referral_notifications import enqueue
            enqueue(db,"order",False)
            db.execute("UPDATE referral_notification_outbox SET state='sent'")
        from system_monitor import claim_event
        self.assertIsNone(claim_event(self.path))

    def test_idle_referral_and_monitor_without_writer_lock(self):
        import referral_notifications as ref
        import system_monitor as monitor
        with sqlite3.connect(self.path) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch.dict("os.environ",{"VPN4US_SAFE_REFERRAL_ACCRUAL":"1"}), patch.object(ref,"transaction",side_effect=AssertionError("writer acquired")), patch.object(monitor,"transaction",side_effect=AssertionError("writer acquired")):
                self.assertIsNone(ref.claim(self.path))
                self.assertIsNone(monitor.claim_event(self.path))
            writer.rollback()

    def test_paused_referral_queue_does_not_acquire_writer(self):
        import referral_notifications as ref
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE referral_notification_outbox SET state='queued'")
            db.execute("UPDATE settings SET value='false' WHERE key='referral_accrual_enabled'")
        with patch.dict("os.environ",{"VPN4US_SAFE_REFERRAL_ACCRUAL":"1"}), patch.object(ref,"transaction",side_effect=AssertionError("writer acquired")):
            self.assertIsNone(ref.claim(self.path))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM referral_notification_outbox").fetchone(),("queued",))

    def test_monitor_new_event_and_recheck(self):
        import system_monitor as monitor
        monitor.record_cycle(self.path,{"disk":("Disk",90)},now=100)
        self.assertTrue(monitor.event_work(self.path))
        original=monitor.transaction
        @contextmanager
        def intervening_claim(path):
            with original(path) as db:
                db.execute("UPDATE system_monitor_events SET delivery='attempted'")
            with original(path) as db:
                yield db
        with patch.object(monitor,"transaction",intervening_claim):
            self.assertIsNone(monitor.claim_event(self.path))
        self.assertFalse(monitor.event_work(self.path))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT delivery FROM system_monitor_events").fetchone(),("attempted",))


class RetiredEntrypoints(unittest.TestCase):
    def test_retired_modules_have_no_import_or_worker_side_effects(self):
        import ast
        import runpy
        root=Path(__file__).resolve().parent
        path=root/"automation.py"
        tree=ast.parse(path.read_text(encoding="utf-8"))
        self.assertEqual(len(tree.body),2)
        self.assertIsInstance(tree.body[0],ast.Expr)
        self.assertIsInstance(tree.body[1],ast.If)
        self.assertFalse(any(isinstance(n,(ast.Import,ast.ImportFrom,ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)) for n in ast.walk(tree)))
        runpy.run_path(str(path),run_name="retired_import")
        with self.assertRaisesRegex(SystemExit,"Retired entry point"):
            runpy.run_path(str(path),run_name="__main__")

    def test_notification_manager_is_delivery_only(self):
        import runpy
        import asyncio
        path=Path(__file__).resolve().parent/"notification_manager.py"
        with patch.object(asyncio,"run") as run, patch.object(asyncio,"create_task") as task, patch.object(asyncio,"wait_for") as wait:
            namespace=runpy.run_path(str(path),run_name="retired_import")
            self.assertTrue(callable(namespace["deliver_once"]))
            with self.assertRaisesRegex(SystemExit,"Retired entry point"):
                runpy.run_path(str(path),run_name="__main__")
            run.assert_not_called()
            task.assert_not_called()
            wait.assert_not_called()


class PaymentAlertIdleTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"alerts.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('admin_id','42');
                CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,
                    telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT,origin TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,payment_state TEXT,
                    vpn_state TEXT,tax_state TEXT,refund_state TEXT,is_legacy INTEGER,updated_at TEXT);
                INSERT INTO payments VALUES(1,'order',10,1,120,'paid','native');
                INSERT INTO payment_processing VALUES('order','verified','done','done','none',0,CURRENT_TIMESTAMP);
            """)
        from payment_admin_alerts import claim_alerts
        self.assertEqual(claim_alerts(self.path),(42,[]))

    def test_idle_alerts_do_not_acquire_write_lock(self):
        import payment_admin_alerts as alerts
        with sqlite3.connect(self.path) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch.object(alerts,"transaction",side_effect=AssertionError("writer acquired")):
                self.assertFalse(alerts.alert_work(self.path))
                self.assertEqual(alerts.claim_alerts(self.path),(42,[]))
            writer.rollback()

    def test_categories_and_existing_claims(self):
        import payment_admin_alerts as alerts
        with sqlite3.connect(self.path) as db:
            db.execute("""UPDATE payment_processing SET payment_state='needs_review',
                vpn_state='processing',tax_state='queued',refund_state='full_processing',
                updated_at=datetime('now','-16 minutes')""")
        self.assertTrue(alerts.alert_work(self.path))
        self.assertEqual(alerts.claim_alerts(self.path),(42,[(1,"payment"),(1,"vpn"),(1,"tax"),(1,"refund")]))
        with patch.object(alerts,"transaction",side_effect=AssertionError("writer acquired")):
            self.assertEqual(alerts.claim_alerts(self.path),(42,[]))

    def test_claim_rechecks_after_read_probe(self):
        import payment_admin_alerts as alerts
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET tax_state='needs_review'")
        original=alerts.transaction
        @contextmanager
        def intervening_claim(path):
            with original(path) as db:
                db.execute("INSERT INTO payment_admin_alerts(order_id,category,state) VALUES(1,'tax','sent')")
            with original(path) as db:
                yield db
        with patch.object(alerts,"transaction",intervening_claim):
            self.assertEqual(alerts.claim_alerts(self.path),(42,[]))
        self.assertFalse(alerts.alert_work(self.path))

    def test_old_detailed_claim_backfill_and_skipped(self):
        import payment_admin_alerts as alerts
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE payment_review_outbox(payment_id TEXT PRIMARY KEY,state TEXT)")
            db.execute("INSERT INTO payment_review_outbox VALUES('order','unconfirmed')")
        self.assertTrue(alerts.alert_work(self.path))
        self.assertEqual(alerts.claim_alerts(self.path),(42,[]))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT category,state FROM payment_admin_alerts").fetchall(),[("vpn","unconfirmed")])
            db.execute("DELETE FROM payment_admin_alerts")
            db.execute("UPDATE payment_review_outbox SET state='skipped'")
        self.assertFalse(alerts.alert_work(self.path))

    def test_fresh_processing_and_missing_admin(self):
        import payment_admin_alerts as alerts
        with sqlite3.connect(self.path) as db:
            db.execute("""UPDATE payment_processing SET vpn_state='processing',tax_state='queued',
                refund_state='full_processing',updated_at=CURRENT_TIMESTAMP""")
        self.assertFalse(alerts.alert_work(self.path))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET tax_state='needs_review'")
            db.execute("DELETE FROM settings")
        with patch.object(alerts,"transaction",side_effect=AssertionError("writer acquired")):
            self.assertEqual(alerts.claim_alerts(self.path),(None,[]))
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO settings VALUES('admin_id','42')")
        self.assertEqual(alerts.claim_alerts(self.path),(42,[(1,"tax")]))

