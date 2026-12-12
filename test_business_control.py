import sqlite3
import unittest
from datetime import date
from business_control import sales,control,customer_rows,purchase_metrics,balance_rows,period_comparison


class BusinessControlTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,balance REAL,is_blocked INTEGER);
            INSERT INTO users VALUES(1,2.50,0),(2,0,0),(3,4,0);
            CREATE TABLE subscriptions(telegram_id INTEGER,is_active INTEGER,end_date TEXT);
            INSERT INTO subscriptions VALUES(1,1,'2099-12-01'),(2,1,'2000-01-01');
            CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,
                amount_rub REAL,status TEXT,created_at TEXT);
            INSERT INTO payments VALUES('new',1,1,100,'paid','2026-12-01 10:00:00'),
                ('renew',1,1,150,'paid','2026-12-01 11:00:00'),
                ('old',2,1,90,'paid','2026-12-01 12:00:00'),
                ('refund',2,1,120,'paid','2026-12-01 13:00:00'),
                ('deposit',1,0,50,'paid','2026-12-01 14:00:00'),
                ('pending',1,1,10,'pending','2026-12-01 15:00:00');
            CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,payment_state TEXT,
                vpn_state TEXT,is_legacy INTEGER,refund_state TEXT,subscription_id INTEGER,tax_state TEXT);
            INSERT INTO payment_processing VALUES('new','verified','done',0,'none',1,'done'),
                ('renew','verified','done',0,'none',1,'done'),('refund','verified','done',0,'partial_review',2,'done'),
                ('deposit','verified','done',0,'none',NULL,'skipped'),
                ('pending','verified','needs_review',0,'none',NULL,'needs_review');
            CREATE TABLE purchase_admin_outbox(payment_id TEXT PRIMARY KEY,owner INTEGER,tariff_id INTEGER,
                amount_kopecks INTEGER,action TEXT,subscription_id INTEGER);
            INSERT INTO purchase_admin_outbox VALUES('new',1,1,10000,'new_key',1),('renew',1,1,15000,'renew',1),
                ('refund',2,1,12000,'new_key',2);
            CREATE TABLE balance_deposit_orders(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,amount_kopecks INTEGER,refunded_kopecks INTEGER);
            INSERT INTO balance_deposit_orders VALUES('deposit',1,5000,0);
            CREATE TABLE balance_operations(operation_id TEXT PRIMARY KEY,telegram_id INTEGER,kind TEXT,
                before_kopecks INTEGER,delta_kopecks INTEGER,after_kopecks INTEGER);
            INSERT INTO balance_operations VALUES('a',1,'admin_credit',0,200,200),('b',2,'admin_credit',0,0,0);
        """)

    def test_sales_separate_unknown_and_deposits(self):
        r=sales(self.db,date(2026,12,1),date(2026,12,1))
        self.assertEqual((r["new_keys"],r["renewals"],r["unknown"]),(1,1,1))
        self.assertEqual((r["direct_rub"],r["historical_rub"],r["deposit_rub"]),(250,90,50))
        self.assertEqual((r["paid_users"],r["without_active_key"]),(2,1))

    def test_control_is_read_only(self):
        before=self.db.total_changes
        r=control(self.db)
        self.assertEqual((r["vpn_review"],r["tax_review"],r["refund_review"]),(1,1,1))
        self.assertEqual(r["balance_rub"],6.5)
        self.assertEqual((r["balance_mismatch"],r["balance_without_history"]),(1,1))
        self.assertEqual(self.db.total_changes,before)

    def test_customer_drilldown_matches_dashboard(self):
        r=sales(self.db,date(2026,12,1),date(2026,12,1))
        self.assertEqual(list(customer_rows(self.db)),[(1,1),(2,0)])
        self.assertEqual(list(customer_rows(self.db,True)),[(2,0)])
        self.assertEqual(len(list(customer_rows(self.db,True))),r["without_active_key"])
        from admin_broadcast import select_audience
        self.assertEqual(select_audience(self.db,"lost_no_refunds"),(2,))
        self.db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=2")
        self.assertEqual(list(customer_rows(self.db,True)),[])

    def test_repeat_and_average_exclude_deposits_and_refunds(self):
        self.db.execute("INSERT INTO payments VALUES('prior',1,1,100,'paid','2026-11-30 20:59:59')")
        r=purchase_metrics(self.db,date(2026,12,1),date(2026,12,1))
        self.assertEqual((r["order_count"],r["buyers"],r["repeat_buyers"]),(3,2,1))
        self.assertEqual((r["previous_buyers"],r["returning_buyers"],r["returning_share"]),(1,1,100))
        self.assertEqual(r["repeat_share"],50)
        self.assertEqual(str(r["average_rub"]),"113.3333333333333333333333333")
        empty=purchase_metrics(self.db,date(2026,12,2),date(2026,12,2))
        self.assertIsNone(empty["average_rub"])
        self.assertIsNone(empty["repeat_share"])

    def test_balance_drilldown_matches_control(self):
        rows=list(balance_rows(self.db))
        self.assertEqual(rows,[(1,250,200,"balance_mismatch"),(2,0,0,"ok"),(3,400,None,"balance_without_history")])
        self.db.execute("UPDATE balance_operations SET after_kopecks='broken' WHERE operation_id='b'")
        self.assertEqual(list(balance_rows(self.db))[1][-1],"balance_mismatch")

    def test_observed_retention_no_backfill_no_duplicate_and_no_gap_inference(self):
        from retention_history import capture,report
        from datetime import datetime,timezone
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"data.db"
            with sqlite3.connect(path) as db:
                self.db.backup(db)
            def stamp(day):
                return datetime(2026,12,day,0,tzinfo=timezone.utc)
            self.assertTrue(capture(path,now=stamp(1)))
            with sqlite3.connect(path) as db:
                db.execute("UPDATE subscriptions SET is_active=0 WHERE telegram_id=1")
                db.execute("UPDATE subscriptions SET end_date='2099-12-01' WHERE telegram_id=2")
            self.assertFalse(capture(path,now=stamp(1)))
            self.assertTrue(capture(path,now=stamp(2)))
            self.assertTrue(capture(path,now=stamp(4)))
            with sqlite3.connect(path) as db:
                rows=report(db,date(2026,12,1),date(2026,12,4))
                self.assertEqual([r["day"] for r in rows],["2026-12-01","2026-12-02","2026-12-04"])
                self.assertIsNone(rows[0]["lost"])
                self.assertEqual((rows[1]["lost"],rows[1]["reactivated"],rows[1]["rate"]),(1,1,100))
                self.assertIsNone(rows[2]["lost"])
                self.assertEqual(db.execute("SELECT count(*) FROM retention_observations").fetchone()[0],3)

    def test_missing_optional_history_not_guessed(self):
        self.db.execute("DROP TABLE purchase_admin_outbox")
        self.db.execute("DROP TABLE balance_deposit_orders")
        r=sales(self.db,date(2026,12,1),date(2026,12,1))
        self.assertEqual((r["new_keys"],r["renewals"],r["unknown"]),(0,0,3))
        self.assertIsNone(r["deposit_rub"])



    def test_comparison_equal_completed_days_and_valid_amounts(self):
        self.db.executemany("INSERT INTO payments VALUES(?,?,?,?,?,?)",[
            ("prior",1,1,170,"paid","2026-11-30 20:59:59"),
            ("today",3,1,500,"paid","2026-12-01 21:00:00"),
        ])
        before=self.db.total_changes
        r=period_comparison(self.db,date(2026,12,1),date(2026,12,2))
        self.assertEqual((r["days"],r["current_first"],r["current_last"],r["previous_first"],r["previous_last"]),
            (1,"2026-12-01","2026-12-01","2026-11-30","2026-11-30"))
        self.assertEqual([(x["current"],x["previous"]) for x in r["rows"][:3]],[(3,1),(2,1),(340,170)])
        self.assertEqual(r["rows"][2]["change"],100)
        self.assertEqual(self.db.total_changes,before)

    def test_comparison_no_completed_days_or_zero_baseline(self):
        r=period_comparison(self.db,date(2026,12,1),date(2026,12,1))
        self.assertEqual(r["days"],0)
        self.assertEqual(r["rows"],[])
        r=period_comparison(self.db,date(2026,12,1),date(2026,12,2))
        self.assertTrue(all(x["change"] is None for x in r["rows"]))
        self.assertIsNone(r["rows"][3]["previous"])

    def test_comparison_invalid_amount_suppresses_growth(self):
        self.db.execute("INSERT INTO payments VALUES('bad',1,1,1.001,'paid','2026-12-01')")
        self.db.execute("INSERT INTO payments VALUES('prior',1,1,100,'paid','2026-11-30')")
        r=period_comparison(self.db,date(2026,12,1),date(2026,12,2))
        self.assertEqual(r["invalid_current"],1)
        self.assertTrue(all(x["change"] is None for x in r["rows"]))


if __name__=="__main__":
    unittest.main()
