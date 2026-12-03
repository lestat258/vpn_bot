"""Restricted first-paid promotions, no real provider or bot calls."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from promo_first_purchase import configure_unused,first_paid_eligible,begin_ordinary,create_restricted,set_active,policy_for
from promo_reservations import reserve,save_manual_grant,ReservationBusy,attach,metadata_for,payable
from concurrent.futures import ThreadPoolExecutor


class FirstPurchaseTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE user_promocodes(id INTEGER PRIMARY KEY,user_id INTEGER,promocode_id INTEGER,
                    discount_percent INTEGER,discount_amount REAL,expires_at TEXT,is_used INTEGER,used_at TEXT);
                CREATE TABLE promocode_uses(promocode_id INTEGER,user_id INTEGER,source TEXT);
                CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT);
                CREATE TABLE promocodes(id INTEGER PRIMARY KEY,used_count INTEGER,trigger_type TEXT,code TEXT UNIQUE,discount_percent INTEGER,discount_amount REAL,valid_until TEXT,max_uses INTEGER,is_active INTEGER,trigger_params TEXT);
                INSERT INTO promocodes(id,used_count,trigger_type,code) VALUES(1,0,'manual','FIRST');
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,is_active INTEGER,traffic_gb REAL,ip_limit INTEGER);
                INSERT INTO tariffs VALUES(1,'Месяц',150,30,1,0,3),(2,'Второй',150,30,1,0,3);
                INSERT INTO settings VALUES('promocode_user_42','0|30');
            """)
            configure_unused(db,1,1)
            save_manual_grant(db,42,1,"0|30","2099-01-01")

    def eligible(self):
        with sqlite3.connect(self.path) as db:
            return first_paid_eligible(db,42)

    def test_rejection_reason_distinguishes_paid_and_pending(self):
        from promo_first_purchase import first_purchase_reason
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(first_purchase_reason(db,42))
            db.execute("INSERT INTO payments VALUES('pending-fixture',42,1,100,'pending')")
            self.assertEqual(first_purchase_reason(db,42),"pending")
            db.execute("UPDATE payments SET status='paid' WHERE payment_id='pending-fixture'")
            self.assertEqual(first_purchase_reason(db,42),"paid")

    def test_trial_and_deposit_do_not_count(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments VALUES('trial',42,1,0,'paid')")
            db.execute("INSERT INTO payments VALUES('deposit',42,0,500,'paid')")
        self.assertTrue(self.eligible())
        row,fresh=reserve(self.path,"new",42,1,150)
        self.assertTrue(fresh)
        self.assertEqual(payable(row),12000)

    def test_prior_paid_or_pending_blocks_restricted_discount(self):
        for state in ("pending","paid"):
            with sqlite3.connect(self.path) as db:
                db.execute("INSERT OR REPLACE INTO payments VALUES('prior',42,1,150,?)",(state,))
            self.assertFalse(self.eligible())
            self.assertEqual(reserve(self.path,"new"+state,42,1,150),(None,False))

    def test_ambiguous_full_price_checkout_blocks_discount(self):
        begin_ordinary(self.path,"unknown",42,1)
        self.assertFalse(self.eligible())
        self.assertEqual(reserve(self.path,"new",42,1,150),(None,False))

    def test_wrong_tariff_not_discounted(self):
        self.assertEqual(reserve(self.path,"new",42,2,150),(None,False))

    def test_concurrent_reservations_single_winner(self):
        def attempt(i):
            try:
                return reserve(self.path,str(i),42,1,150)[1]
            except ReservationBusy:
                return False
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(attempt,range(8))),1)


    def test_create_inactive_and_explicit_activation(self):
        from datetime import datetime,timedelta
        from broadcast_schedule import MSK
        deadline=(datetime.now(MSK)+timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
        pid=create_restricted(self.path,"new2027",1,0,"30",100,deadline)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT code,is_active FROM promocodes WHERE id=?",(pid,)).fetchone(),("NEW2027",0))
            self.assertEqual(policy_for(db,pid),1)
        set_active(self.path,pid,True)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT is_active FROM promocodes WHERE id=?",(pid,)).fetchone(),(1,))
        set_active(self.path,pid,False)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT is_active FROM promocodes WHERE id=?",(pid,)).fetchone(),(0,))
