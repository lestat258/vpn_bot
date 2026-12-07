"""V30 historical proof is traffic-only and never grants recovery rights."""
import sqlite3
import unittest
from unittest.mock import patch
import test_expired_key_archive as fixtures
from datetime import datetime, timezone
from historical_key_attestation import ensure_schema, attest, confirmed_target, traffic_only
from lifecycle_sync import reconcile_one
from missing_key_restore import ensure_schema as backup_schema, facts
from expired_key_archive import read_snapshot

NOW,DAY_MS=fixtures.NOW,fixtures.DAY_MS

class HistoricalTrafficTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.ArchiveTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.path=self.f.path
        self.expiry=NOW+DAY_MS*30
        self.f.client.update(enable=True,expiryTime=self.expiry,auth="legacy-auth",password="legacy-pass",group="legacy")
        with sqlite3.connect(self.path) as db:
            ensure_schema(db)
            backup_schema(db)
            db.execute("DELETE FROM vpn4us_issue_journal")
            db.execute("UPDATE subscriptions SET end_date=?",
                       (datetime.fromtimestamp(self.expiry/1000,timezone.utc).isoformat(),))
        self.addCleanup(patch.stopall)
        patch("inbound_policy.select_for_server",return_value=[3,4]).start()
        patch("inbound_policy.select_for_restore",return_value=[3,4]).start()

    def preview(self):
        return attest(self.path,1,10,self.f.factory,clock=lambda:NOW)

    def confirm(self,p):
        return attest(self.path,1,10,self.f.factory,expected=p["fingerprint"],clock=lambda:NOW)

    def test_traffic_only_proof_and_reconciliation(self):
        p=self.preview()
        self.assertEqual(p["scope"],"traffic_only")
        self.assertNotIn("legacy-pass",str(p))
        with sqlite3.connect(self.path) as db:
            self.assertFalse(traffic_only(db,1))
        self.confirm(p)
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            self.assertTrue(traffic_only(db,1))
            self.assertEqual(db.execute("SELECT count(*) FROM historical_key_attestations").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM active_key_snapshots").fetchone()[0],0)
            with self.assertRaises(ValueError):
                confirmed_target(db,1,10)
            with self.assertRaises(ValueError):
                facts(db,1,10,NOW)
            key,ids=confirmed_target(db,1,10,allow_traffic_only=True)
            with self.assertRaises(ValueError):
                read_snapshot(self.f.api,key,ids,(0,0),0,self.expiry,enabled=True)
        self.f.used+=1024**3
        self.assertEqual(reconcile_one(self.path,1,10,self.f.factory,allow_repair=True,
                         clock=lambda:NOW),"MATCH_HISTORICAL_TRAFFIC_ONLY")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT traffic_used_gb FROM subscriptions").fetchone()[0],self.f.used/1024**3)
            self.assertEqual(db.execute("SELECT count(*) FROM active_key_snapshots").fetchone()[0],0)
        self.assertFalse(self.f.posts())

    def test_stale_options_and_unknown_options_block(self):
        p=self.preview()
        self.f.client["password"]="changed"
        with self.assertRaises(ValueError):
            self.confirm(p)
        self.f.client["unknownOption"]="no"
        with self.assertRaises(ValueError):
            self.preview()
        self.assertFalse(self.f.posts())

    def test_native_conflict_blocks(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO vpn4us_issue_journal VALUES(1,'verified',10,2,?,?,?)",
                       (self.f.client["email"],self.f.client["id"],self.f.client["subId"]))
        with self.assertRaises(ValueError):
            self.preview()

    def test_group_only(self):
        del self.f.client["auth"], self.f.client["password"]
        self.assertEqual(self.preview()["scope"],"traffic_only")

if __name__=="__main__":
    unittest.main()
