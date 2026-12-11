import sqlite3
import unittest
from marketing_renewal_target import bind, metadata_target, verify_live_target, TargetConflict


class MarketingRenewalTargetTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
        CREATE TABLE marketing_claims(checkout_id TEXT PRIMARY KEY,telegram_id INTEGER,state TEXT);
        CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER);
        CREATE TABLE servers(id INTEGER PRIMARY KEY,is_active INTEGER);
        CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,
          xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,is_active INTEGER,managed_by_vpn4us INTEGER,end_date TEXT);
        INSERT INTO marketing_claims VALUES('claim',10,'reserved');
        INSERT INTO users VALUES(10,0),(20,0);
        INSERT INTO servers VALUES(1,1);
        INSERT INTO subscriptions VALUES(1,10,1,'key1','uid1','sub1',1,1,'2027-01-10'),
          (2,10,1,'key2','uid2','sub2',1,1,'2027-01-10'),
          (3,20,1,'key3','uid3','sub3',1,1,'2027-01-10');
        """)

    def test_legacy_read_does_not_create_schema(self):
        self.assertEqual(metadata_target(self.db,'claim',10),{'action':'new_key','subscription_id':''})
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='marketing_renewal_targets'").fetchone())

    def test_bound_key_is_immutable(self):
        bind(self.db,'claim',10,1)
        bind(self.db,'claim',10,1)
        self.assertEqual(metadata_target(self.db,'claim',10),{'action':'renew','subscription_id':'1'})
        with self.assertRaises(TargetConflict):
            bind(self.db,'claim',10,2)
        self.assertEqual(verify_live_target(self.db,'claim',10),1)

    def test_other_owner_rejected(self):
        with self.assertRaises(TargetConflict):
            bind(self.db,'claim',10,3)
        bind(self.db,'claim',10,1)
        with self.assertRaises(TargetConflict):
            metadata_target(self.db,'claim',20)

    def test_expiry_change_does_not_change_identity(self):
        bind(self.db,'claim',10,1)
        self.db.execute("UPDATE subscriptions SET end_date='2027-02-10' WHERE id=1")
        self.assertEqual(verify_live_target(self.db,'claim',10),1)

    def test_removed_or_replaced_key_fails_closed(self):
        bind(self.db,'claim',10,1)
        self.db.execute("UPDATE subscriptions SET xui_client_uid='different' WHERE id=1")
        with self.assertRaises(TargetConflict):
            verify_live_target(self.db,'claim',10)
        self.db.execute("DELETE FROM subscriptions WHERE id=1")
        with self.assertRaises(TargetConflict):
            verify_live_target(self.db,'claim',10)
        self.assertEqual(metadata_target(self.db,'claim',10)['subscription_id'],'1')

    def test_blocked_owner_rejected(self):
        bind(self.db,'claim',10,1)
        self.db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=10")
        with self.assertRaises(TargetConflict):
            verify_live_target(self.db,'claim',10)

    def test_nonreserved_claim_rejected(self):
        self.db.execute("UPDATE marketing_claims SET state='attached'")
        with self.assertRaises(TargetConflict):
            bind(self.db,'claim',10,1)


if __name__=='__main__':
    unittest.main()
