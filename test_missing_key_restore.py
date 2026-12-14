"""Simulated recovery preserves credentials and refuses uncertain entitlements."""
import os
import sqlite3
import unittest
from datetime import datetime,timezone
from unittest.mock import patch
import test_expired_key_archive as fixtures
NOW,DAY_MS=fixtures.NOW,fixtures.DAY_MS
from missing_key_restore import ensure_schema,capture,recover,blocked
from lifecycle_sync import eligible

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture=fixtures.ArchiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f=fixture
        self.path=fixture.path
        self.expiry=NOW+DAY_MS*30
        fixture.client.update(enable=True,expiryTime=self.expiry)
        self.client=dict(fixture.client)
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            ensure_schema(db)
            db.execute("UPDATE subscriptions SET end_date=?,traffic_used_gb=?",
                       (datetime.fromtimestamp(self.expiry/1000,timezone.utc).isoformat(),fixture.used/1024**3))
        self.addCleanup(patch.stopall)
        patch("missing_key_restore.select_for_restore",return_value=[3,4]).start()
        patch.dict(os.environ,{"VPN4US_MISSING_RESTORE_ACTIVATED":"1"}).start()
        self.posts=0
        self.fail=False
        request=fixture.request
        def call(method,endpoint,data=None,**kw):
            if method=="POST":
                self.posts+=1
                self.assertEqual(endpoint,"/panel/api/clients/add")
                self.assertEqual(kw,{"retries":1})
                # Journal is committed before the single API write.
                with sqlite3.connect(self.path) as db:
                    self.assertTrue(blocked(db,1))
                if self.fail:
                    return None
                fixture.client=dict(data["client"])
                return {"success":True}
            return request(method,endpoint,data,**kw)
        fixture.api._request.side_effect=call

    def save(self):
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            key,ids,limits,previous=eligible(db,1,10)
            self.assertTrue(capture(db,self.path,self.f.api,key,ids,limits,previous,self.expiry,NOW))
        self.f.client=None

    def preview(self):
        return recover(self.path,1,10,self.f.factory,preview=True,clock=lambda:NOW)

    def apply(self,receipt):
        return recover(self.path,1,10,self.f.factory,expected_preview=receipt,clock=lambda:NOW)

    def test_backup_uses_one_fresh_inbound_catalog(self):
        from missing_key_restore import read_backup
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            key,ids,limits,previous=eligible(db,1,10)
        self.f.api.get_inbounds.reset_mock()
        with patch("missing_key_restore.select_for_restore",return_value=[3,4]) as policy:
            result=read_backup(self.path,self.f.api,key,ids,limits,previous,self.expiry,NOW)
        self.assertIsNotNone(result)
        self.f.api.get_inbounds.assert_called_once_with(use_cache=False)
        self.assertEqual(policy.call_args.args[2],self.f.inventory())
        with patch("missing_key_restore.select_for_restore",return_value=[3]):
            self.assertIsNone(read_backup(self.path,self.f.api,key,ids,limits,previous,self.expiry,NOW))

    def test_roundtrip(self):
        self.save()
        p=self.preview()
        with patch.dict(os.environ,{"VPN4US_MISSING_RESTORE_ACTIVATED":"0"}):
            self.assertEqual(self.apply(p),"MISSING_RESTORE_DISABLED")
        self.assertEqual(self.posts,0)
        self.assertEqual(self.apply(p),"MISSING_RESTORED")
        self.assertEqual(self.f.client,self.client)
        self.assertEqual(self.posts,1)
        with self.assertRaises(ValueError):self.apply(p)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM missing_key_restores").fetchone(),("done",))
            self.assertEqual(db.execute("SELECT sub_url FROM subscriptions").fetchone(),("https://sub.invalid/old-sub",))

    def test_migrated_key_never_recreated_from_old_zero_limit_snapshot(self):
        self.save()
        p=self.preview()
        from device_rollout_apply import ensure_journal
        with sqlite3.connect(self.path) as db:
            ensure_journal(db)
            db.execute("""INSERT INTO device_rollout_journal(subscription_id,old_limit,new_limit,prior_count,state)
                VALUES(1,0,5,1,'done')""")
        with self.assertRaises(ValueError):
            self.apply(p)
        with self.assertRaises(ValueError):
            self.preview()
        self.assertEqual(self.posts,0)

    def test_dynamic_recovery_after_catalog_replacement(self):
        self.save()
        attached=[]
        def inventory():
            return [dict(id=i,enable=enabled,protocol="vless",excludeFromSub=hidden,
                         settings={"clients":[dict(self.f.other)]+([dict(self.f.client)] if self.f.client and i in attached else [])})
                    for i,enabled,hidden in ((4,True,False),(5,True,False),(6,True,True))]
        self.f.inventory=inventory
        def call(method,endpoint,data=None,**kw):
            if endpoint.endswith("/status"):
                return {"success":True,"obj":{"panelVersion":"3.12.0"}}
            if method=="GET":
                if self.f.client is None:
                    return {"success":False,"obj":None}
                return {"success":True,"obj":{"client":dict(self.f.client),
                    "inboundIds":attached,"usedTraffic":self.f.used}}
            self.assertEqual(endpoint,"/panel/api/clients/add")
            self.assertEqual(data["inboundIds"],[4,5])
            self.assertEqual(kw,{"retries":1})
            self.posts+=1
            attached.extend(data["inboundIds"])
            self.f.client=dict(data["client"])
            return {"success":True}
        self.f.api._request.side_effect=call
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            receipt=self.preview()
            self.assertEqual(receipt["inbounds"],[4,5])
            self.assertEqual(self.apply(receipt),"MISSING_RESTORED")
        self.assertEqual(self.f.client,self.client)
        with sqlite3.connect(self.path) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT inbound_id FROM subscription_inbound_memberships ORDER BY inbound_id")],[4,5])
        self.assertEqual(self.posts,1)

    def test_unlimited_roundtrip(self):
        self.expiry=0
        self.f.client["expiryTime"]=0
        self.client=dict(self.f.client)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET end_date=''")
        self.save()
        self.assertEqual(self.apply(self.preview()),"MISSING_RESTORED")
        self.assertEqual(self.f.client,self.client)

    def test_scheduled_restore_uses_snapshot_and_original_identity(self):
        from lifecycle_sync import run_cycle
        self.save()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('lifecycle_repair_enabled','true')")
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}),patch("lifecycle_sync.time.time_ns",return_value=NOW*1000000):
            report=run_cycle(self.path,self.f.factory,repair_cycle=True)
        self.assertEqual(self.posts,1)
        self.assertEqual(self.f.client,self.client)
        self.assertEqual(report["counts"],{"MISSING_RESTORED":1})

    def test_scheduled_restore_preserves_finite_quota(self):
        from lifecycle_sync import run_cycle
        self.f.client["totalGB"]=1024**3
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE manual_subscription_terms SET traffic_gb=1")
            db.execute("INSERT OR REPLACE INTO settings VALUES('lifecycle_repair_enabled','true')")
        self.save()
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}),patch("lifecycle_sync.time.time_ns",return_value=NOW*1000000):
            report=run_cycle(self.path,self.f.factory,repair_cycle=True)
        self.assertEqual(self.posts,0)
        self.assertEqual(report["counts"],{"RESTORE_QUOTA_REVIEW":1})

    def test_no_backup(self):
        self.f.client=None
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.posts,0)

    def test_changed_entitlement(self):
        self.save()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET is_active=0")
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.posts,0)

    def test_expired_or_quota_changed(self):
        self.save()
        with self.assertRaises(ValueError):
            recover(self.path,1,10,self.f.factory,preview=True,clock=lambda:self.expiry+1)
        with sqlite3.connect(self.path) as db:db.execute("UPDATE manual_subscription_terms SET ip_limit=9")
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.posts,0)

    def test_ambiguous_never_replay(self):
        self.save()
        self.fail=True
        self.assertEqual(self.apply(self.preview()),"MISSING_RESTORE_REVIEW")
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.posts,1)

    def test_existing_client_never_overwritten(self):
        self.save()
        self.f.client=dict(self.client)
        with self.assertRaises(ValueError):self.preview()
        self.assertEqual(self.posts,0)
