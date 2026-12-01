import sqlite3
import tempfile
import unittest
from pathlib import Path
from refund_fulfillment import record_refund

class SkippedFiscalRefundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE payments(payment_id TEXT PRIMARY KEY, amount_rub REAL,
                tariff_id INTEGER, status TEXT, origin TEXT);
            CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,
                payment_state TEXT, vpn_state TEXT, tax_state TEXT,
                refund_state TEXT DEFAULT 'none', is_legacy INTEGER DEFAULT 0,
                receipt_uuid TEXT, receipt_url TEXT, updated_at TEXT);
            CREATE TABLE tax_receipts(payment_id TEXT);
            INSERT INTO payments VALUES ('p',150,1,'paid','native');
            INSERT INTO payment_processing(payment_id,payment_state,vpn_state,tax_state)
                VALUES ('p','verified','done','skipped');
            """)

    def change(self, sql):
        with sqlite3.connect(self.path) as db:
            db.execute(sql)

    def test_full_and_repeat(self):
        self.assertEqual(record_refund(self.path,'p',150),'full_done')
        self.assertEqual(record_refund(self.path,'p',150),'full_done')
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM payments").fetchone()[0],'paid')
            self.assertEqual(db.execute("SELECT tax_state FROM payment_processing").fetchone()[0],'skipped')

    def test_existing_review(self):
        self.change("UPDATE payment_processing SET refund_state='full_review'")
        self.assertEqual(record_refund(self.path,'p',150),'full_done')

    def test_partial(self):
        self.assertEqual(record_refund(self.path,'p',50),'partial_review')
        self.assertEqual(record_refund(self.path,'p',150),'full_review')

    def test_receipt_exists(self):
        self.change("INSERT INTO tax_receipts VALUES ('p')")
        self.assertEqual(record_refund(self.path,'p',150),'full_review')

    def test_uncertain_tax(self):
        self.change("UPDATE payment_processing SET tax_state='needs_review'")
        self.assertEqual(record_refund(self.path,'p',150),'full_review')

    def test_historical(self):
        self.change("UPDATE payments SET origin='historical'")
        self.assertEqual(record_refund(self.path,'p',150),'ignored')

    def test_unfinished_vpn(self):
        self.change("UPDATE payment_processing SET vpn_state='not_started'")
        self.assertEqual(record_refund(self.path,'p',150),'full_review')

if __name__ == '__main__':
    unittest.main()
