"""Explicit marketing cohorts, no fabricated legacy dates or deposits."""
import sqlite3
import unittest
from datetime import date
from marketing_analytics import acquisition


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE users(telegram_id INTEGER,created_at TEXT);
          INSERT INTO users VALUES(1,'2026-11-30 21:00:00'),(2,'2026-12-01 10:00:00'),
             (3,'2026-11-30 20:59:59'),(4,'2026-12-02 12:00:00');
          CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,
             amount_rub REAL,status TEXT,created_at TEXT);
          INSERT INTO payments VALUES
             ('trial:1',1,2,0,'paid','2026-12-01 10:00:00'),
             ('trial:2',2,2,0,'paid','2026-12-01 11:00:00'),
             ('trial:3',3,2,0,'paid','2026-12-01 12:00:00'),
             ('trial:4',4,2,0,'paid','2026-12-02 12:00:00'),
             ('trial:5',5,2,0,'paid','2026-12-02 12:00:00'),
             ('trial:6',6,2,0,'paid','2026-12-02 12:00:00'),
             ('deposit',2,0,500,'paid','2026-12-02 12:00:00'),
             ('purchase',1,1,120,'paid','2026-12-02 11:00:00'),
             ('renew',1,1,120,'paid','2026-12-03 12:00:00'),
             ('pending',2,1,120,'pending','2026-12-03 12:00:00'),
             ('prior',3,1,120,'paid','2026-11-01 11:00:00'),
             ('later',5,1,120,'paid','2026-12-04 11:00:00'),
             ('same',6,1,120,'paid','2026-12-02 12:00:00');
        """)
        self.first=date(2026,12,1)
        self.last=date(2026,12,3)

    def test_missing_trial_history_unknown(self):
        got=acquisition(self.db,self.first,self.last)
        self.assertEqual(got["registered"],3)
        self.assertEqual(got["first_buyers"],2)
        self.assertIsNone(got["trials"])

    def test_confirmed_cohort_and_no_double_count(self):
        self.db.executescript("""
          CREATE TABLE trial_claims(telegram_id INTEGER,tariff_id INTEGER,state TEXT);
          INSERT INTO trial_claims VALUES(1,2,'done'),(2,2,'done'),(3,2,'done'),
             (4,2,'historical'),(5,2,'done'),(6,2,'done'),(7,2,'reserved');
        """)
        got=acquisition(self.db,self.first,self.last)
        self.assertEqual(got,dict(registered=3,first_buyers=2,trials=3,converted=1,conversion=33.3))
        self.assertEqual(acquisition(self.db,date(2027,1,1),date(2027,1,2))["conversion"],None)
