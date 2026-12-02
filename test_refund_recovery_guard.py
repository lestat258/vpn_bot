import sqlite3
import unittest
from refund_access import DDL,blocks_renewal,access_refund_hold

class RefundRecoveryGuard(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE payment_processing(
            payment_id TEXT PRIMARY KEY, subscription_id INTEGER, refund_state TEXT)""")

    def test_full_refund_without_access_journal(self):
        self.db.execute("INSERT INTO payment_processing VALUES('p',22,'full_done')")
        self.assertTrue(blocks_renewal(self.db,22))
        self.assertFalse(blocks_renewal(self.db,23))

    def test_refund_review_and_pending_fiscal_cancellation(self):
        for state in ("partial_review","full_review","full_queued","full_processing"):
            with self.subTest(state=state):
                self.db.execute("DELETE FROM payment_processing")
                self.db.execute("INSERT INTO payment_processing VALUES('p',22,?)",(state,))
                self.assertTrue(blocks_renewal(self.db,22))

    def test_normal_payment_not_held(self):
        self.db.execute("INSERT INTO payment_processing VALUES('p',22,'none')")
        self.assertFalse(blocks_renewal(self.db,22))

    def test_access_review_without_payment_row(self):
        self.db.execute(DDL)
        self.db.execute("INSERT INTO refunded_subscription_access VALUES('p',22,'2027-01-01','review')")
        self.assertTrue(access_refund_hold(self.db,22))

    def test_later_payment_does_not_clear_unreconciled_refund(self):
        self.db.execute("INSERT INTO payment_processing VALUES('p',22,'full_done')")
        self.db.execute("INSERT INTO payment_processing VALUES('p2',22,'none')")
        self.assertTrue(access_refund_hold(self.db,22))
