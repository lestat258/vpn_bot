import sqlite3
import unittest
from datetime import datetime,timezone
from unittest.mock import patch
import test_expired_key_archive as fixtures
from historical_key_attestation import ensure_schema,attest,confirmed_target
from missing_key_restore import ensure_schema as backup_schema,facts
from lifecycle_sync import eligible
from subscription_expiry_evidence import require_reference

class HistoricalTests(unittest.TestCase):
    def setUp(self):
        fixture=fixtures.ArchiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f=fixture
        self.path=fixture.path
        self.now=fixtures.NOW
        self.expiry=self.now+30*fixtures.DAY_MS
        self.end=datetime.fromtimestamp(self.expiry/1000,timezone.utc).replace(tzinfo=None).isoformat()
        fixture.client.update(enable=True,expiryTime=self.expiry)
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM vpn4us_issue_journal")
            db.execute("UPDATE subscriptions SET end_date=?",(self.end,))
            ensure_schema(db)
            backup_schema(db)
        p=patch("inbound_policy.select_for_server",return_value=[3,4])
        p.start()
        self.addCleanup(p.stop)

    def attest(self,expected=None):
        return attest(self.path,1,10,self.f.factory,expected=expected,clock=lambda:self.now)

    def test_preview_no_writes_then_confirm(self):
        receipt=self.attest()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM historical_key_attestations").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM active_key_snapshots").fetchone()[0],0)
        self.attest(receipt["fingerprint"])
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vpn4us_issue_journal").fetchone()[0],0)
            self.assertEqual(require_reference(db,1,self.end),self.expiry)
            self.assertEqual(confirmed_target(db,1,10)[1],(3,4))
            self.assertEqual(facts(db,1,10,self.now)[4],self.expiry)
            with self.assertRaises(ValueError):eligible(db,1,10)
        self.assertFalse(self.f.posts())

    def test_disabled_missing_and_unmanaged_blocked(self):
        self.f.client["enable"]=False
        with self.assertRaises(ValueError):self.attest()
        self.f.client["enable"]=True
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET managed_by_vpn4us=0")
        with self.assertRaises(ValueError):self.attest()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET managed_by_vpn4us=1")
        self.f.client=None
        with self.assertRaises(ValueError):self.attest()
        self.assertFalse(self.f.posts())

    def test_stale_and_conflicting_native_protected(self):
        receipt=self.attest()
        self.f.client["comment"]="changed"
        with self.assertRaises(ValueError):self.attest(receipt["fingerprint"])
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO vpn4us_issue_journal VALUES(1,'review',10,2,?,?,?)",
                       (fixtures.EMAIL,fixtures.UID,fixtures.SUB))
        with self.assertRaises(ValueError):self.attest()
        self.assertFalse(self.f.posts())

    def test_refund_blocked(self):
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE payment_processing ADD COLUMN subscription_id INTEGER")
            db.execute("INSERT INTO payment_processing(payment_id,refund_state,subscription_id) VALUES('p','full_done',1)")
        with self.assertRaises(ValueError):self.attest()
        self.assertFalse(self.f.posts())
