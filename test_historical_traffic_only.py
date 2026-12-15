"""Existing historical evidence does not authorize writes before explicit adoption."""
import sqlite3
import unittest
from unittest.mock import patch
import test_expired_key_archive as fixtures
from datetime import datetime, timezone
from historical_key_attestation import ensure_schema, attest, confirmed_target, traffic_only, candidate, identity_digest, adoption_preview, adopt_batch
from lifecycle_sync import reconcile_one
from missing_key_restore import ensure_schema as backup_schema, facts

import time
from subscription_expiry_evidence import record
DAY_MS=fixtures.DAY_MS

class HistoricalTrafficTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.ArchiveTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.path=self.f.path
        self.now=time.time_ns()//1000000
        self.expiry=self.now+DAY_MS*30
        self.f.client.update(enable=True,expiryTime=self.expiry,auth="legacy-auth",password="legacy-pass",group="legacy")
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            ensure_schema(db)
            backup_schema(db)
            db.execute("DELETE FROM vpn4us_issue_journal")
            db.execute("ALTER TABLE vpn4us_issue_journal ADD COLUMN tariff_id INTEGER")
            db.execute("ALTER TABLE vpn4us_issue_journal ADD COLUMN issue_code TEXT")
            db.execute("UPDATE subscriptions SET end_date=?",
                       (datetime.fromtimestamp(self.expiry/1000,timezone.utc).isoformat(),))
            end=datetime.fromtimestamp(self.expiry/1000,timezone.utc).isoformat()
            record(db,1,end,self.expiry,"fixture")
            key,ids=candidate(db,1,10)
            db.execute("INSERT INTO historical_traffic_attestations(subscription_id,identity_digest,confirmed_end,confirmed_expiry_ms) VALUES(?,?,?,?)",(1,identity_digest(db,key,ids),end,self.expiry))
        self.addCleanup(patch.stopall)
        patch("inbound_policy.select_for_server",return_value=[3,4]).start()
        patch("inbound_policy.select_for_restore",return_value=[3,4]).start()

    def preview(self):
        return adoption_preview(self.path,[1],self.f.factory)[0]

    def test_existing_proof_never_authorizes_unregistered_writes(self):
        p=self.preview()
        self.assertTrue(p["snapshot_restorable"])
        self.assertNotIn("legacy-pass",str(p))
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            self.assertTrue(traffic_only(db,1))
            self.assertEqual(db.execute("SELECT count(*) FROM historical_key_attestations").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM active_key_snapshots").fetchone()[0],0)
            with self.assertRaises(ValueError):
                confirmed_target(db,1,10)
            with self.assertRaises(ValueError):
                facts(db,1,10,self.now)
            key,ids=confirmed_target(db,1,10,allow_traffic_only=True)
            self.assertEqual(ids,(3,4))
        with self.assertRaises(ValueError):
            reconcile_one(self.path,1,10,self.f.factory,allow_repair=True,clock=lambda:self.now)
        with self.assertRaisesRegex(ValueError,"Legacy attestation retired"):
            attest(self.path,1,10,self.f.factory)
        self.assertFalse(self.f.posts())

    def test_unknown_options_block_adoption(self):
        self.assertTrue(self.preview()["snapshot_restorable"])
        self.f.client["unknownOption"]="no"
        with self.assertRaises(ValueError):
            adopt_batch(self.path,[1],self.f.factory)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM vpn4us_issue_journal").fetchone()[0],0)
        self.assertFalse(self.f.posts())

    def test_native_conflict_blocks(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO vpn4us_issue_journal(subscription_id,state,telegram_id,server_id,email,client_uuid,subid) VALUES(1,'verified',10,2,?,?,?)",
                       (self.f.client["email"],self.f.client["id"],self.f.client["subId"]))
        with self.assertRaises(ValueError):
            self.preview()

    def test_group_only(self):
        del self.f.client["auth"], self.f.client["password"]
        self.assertEqual(self.preview()["options"],["group"])
        self.assertFalse(self.f.posts())

if __name__=="__main__":
    unittest.main()
