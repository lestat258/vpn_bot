import sqlite3
import time
import unittest
from datetime import datetime,timezone
from unittest.mock import patch
import test_expired_key_archive as fixtures
from historical_key_attestation import ensure_schema,attest,confirmed_target,candidate,identity_digest,adoption_preview,adopt_batch
from missing_key_restore import ensure_schema as backup_schema,facts
from lifecycle_sync import eligible
from subscription_expiry_evidence import record,require_reference


class HistoricalTests(unittest.TestCase):
    def setUp(self):
        fixture=fixtures.ArchiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f=fixture
        self.path=fixture.path
        self.now=time.time_ns()//1000000
        self.expiry=self.now+30*fixtures.DAY_MS
        self.end=datetime.fromtimestamp(self.expiry/1000,timezone.utc).isoformat()
        fixture.client.update(enable=True,expiryTime=self.expiry,auth="test-auth",password="test-password",group="example")
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            db.execute("DELETE FROM vpn4us_issue_journal")
            db.execute("ALTER TABLE vpn4us_issue_journal ADD COLUMN tariff_id INTEGER")
            db.execute("ALTER TABLE vpn4us_issue_journal ADD COLUMN issue_code TEXT")
            db.execute("UPDATE subscriptions SET end_date=?",(self.end,))
            ensure_schema(db)
            backup_schema(db)
            record(db,1,self.end,self.expiry,"fixture")
            key,ids=candidate(db,1,10)
            db.execute("""INSERT INTO historical_traffic_attestations
                (subscription_id,identity_digest,confirmed_end,confirmed_expiry_ms) VALUES(?,?,?,?)""",
                (1,identity_digest(db,key,ids),self.end,self.expiry))
        p=patch("inbound_policy.select_for_restore",return_value=[3,4])
        p.start()
        self.addCleanup(p.stop)

    def test_preview_then_adopt_without_panel_write(self):
        receipt=adoption_preview(self.path,[1],self.f.factory)[0]
        self.assertTrue(receipt["snapshot_restorable"])
        self.assertEqual(receipt["options"],["auth","group","password"])
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vpn4us_issue_journal").fetchone()[0],0)
            with self.assertRaises(ValueError):
                eligible(db,1,10)
        adopt_batch(self.path,[1],self.f.factory)
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(db.execute("SELECT issue_code FROM vpn4us_issue_journal").fetchone()[0],"adopted_yadrenovpn")
            self.assertEqual(require_reference(db,1,self.end),self.expiry)
            self.assertEqual(eligible(db,1,10)[1],(3,4))
            self.assertEqual(facts(db,1,10,self.now)[4],self.expiry)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM historical_traffic_attestations").fetchone()[0],1)
        with self.assertRaises(ValueError):
            adopt_batch(self.path,[1],self.f.factory)
        self.assertFalse(self.f.posts())

    def test_disabled_missing_and_unmanaged_blocked(self):
        self.f.client["enable"]=False
        with self.assertRaises(ValueError):adoption_preview(self.path,[1],self.f.factory)
        self.f.client["enable"]=True
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET managed_by_vpn4us=0")
        with self.assertRaises(ValueError):adoption_preview(self.path,[1],self.f.factory)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET managed_by_vpn4us=1")
        self.f.client=None
        with self.assertRaises(ValueError):adoption_preview(self.path,[1],self.f.factory)
        self.assertFalse(self.f.posts())

    def test_missing_proof_and_conflicting_registry_blocked(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM historical_traffic_attestations")
        with self.assertRaises(ValueError):adopt_batch(self.path,[1],self.f.factory)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO vpn4us_issue_journal(subscription_id,state,telegram_id,server_id,email,client_uuid,subid) VALUES(1,'review',10,2,?,?,?)",
                       (fixtures.EMAIL,fixtures.UID,fixtures.SUB))
        with self.assertRaises(ValueError):adopt_batch(self.path,[1],self.f.factory)
        self.assertFalse(self.f.posts())

    def test_refund_blocked(self):
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE payment_processing ADD COLUMN subscription_id INTEGER")
            db.execute("INSERT INTO payment_processing(payment_id,refund_state,subscription_id) VALUES('p','full_done',1)")
        with self.assertRaises(ValueError):adopt_batch(self.path,[1],self.f.factory)
        self.assertFalse(self.f.posts())

    def test_old_proof_writer_retired(self):
        with self.assertRaises(ValueError):attest(self.path,1,10,self.f.factory)
        self.assertFalse(self.f.posts())
