import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import Mock,patch

from expired_key_archive import ensure_schema, archive_one, run_cycle, grace_days
from expired_key_restore import ensure_schema as restore_schema,state_for,restore
from subscription_renewal import DAY_MS

NOW=1800000000000
UID="12345678-1234-4234-8234-123456789abc"
EMAIL="user_test"
SUB="old-sub"

class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        self.old=NOW-8*DAY_MS
        self.end=datetime.fromtimestamp(self.old/1000,timezone.utc).isoformat()
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,end_date TEXT,tariff_id INTEGER,is_active INTEGER,auto_renew INTEGER,managed_by_vpn4us INTEGER,sub_url TEXT,traffic_used_gb REAL);
            CREATE TABLE users(telegram_id INTEGER,is_blocked INTEGER);
            INSERT INTO users VALUES(10,0),(11,0);
            CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
            INSERT INTO servers VALUES(2,'https://panel.invalid','fake',1);
            CREATE TABLE vpn4us_issue_journal(subscription_id INTEGER,state TEXT,telegram_id INTEGER,server_id INTEGER,email TEXT,client_uuid TEXT,subid TEXT);
            CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
            INSERT INTO subscription_inbound_memberships VALUES(1,2,3),(1,2,4);
            CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,status TEXT,amount_rub REAL,origin TEXT);
            CREATE TABLE payment_processing(payment_id TEXT,vpn_state TEXT,payment_state TEXT,refund_state TEXT,is_legacy INTEGER);
            CREATE TABLE tariffs(id INTEGER,name TEXT,duration_days INTEGER,price_rub REAL,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
            INSERT INTO tariffs VALUES(1,'Paid',30,120,0,3,1);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
            INSERT INTO settings VALUES('expired_archive_enabled','true');
            CREATE TABLE manual_subscription_terms(subscription_id INTEGER PRIMARY KEY,traffic_gb REAL,ip_limit INTEGER,issued_days INTEGER);
            INSERT INTO manual_subscription_terms VALUES(1,0,0,30);
            """)
            db.execute("INSERT INTO subscriptions VALUES(1,10,2,?,?,?,?,1,1,0,1,'https://sub.invalid/old-sub',0)",(EMAIL,UID,SUB,self.end))
            db.execute("INSERT INTO vpn4us_issue_journal VALUES(1,'verified',10,2,?,?,?)",(EMAIL,UID,SUB))
            ensure_schema(db)
            restore_schema(db)
        self.client=dict(email=EMAIL,id=UID,subId=SUB,enable=False,expiryTime=self.old,
                        totalGB=0,limitIp=0,flow="",security="auto",tgId=0,
                        comment="",group="",reset=0,limitHwid=0)
        self.other=dict(email="family",id="other",subId="family-sub")
        self.used=123
        self.version="3.12.0"
        self.fail=False
        self.api=Mock()
        self.api._request.side_effect=self.request
        self.api.get_inbounds.side_effect=lambda **kw:self.inventory()
        self.api.get_inbound.side_effect=lambda iid:next(r for r in self.inventory() if r["id"]==iid)
        self.factory=Mock(return_value=self.api)
        self.addCleanup(patch.stopall)
        patch("expired_key_archive.select_for_restore",return_value=[3,4]).start()
        patch("expired_key_restore.select_for_restore",return_value=[3,4]).start()
        patch.dict(os.environ,{"VPN4US_LIFECYCLE_ARCHIVE_ACTIVATED":"1"}).start()

    def inventory(self):
        return [dict(id=i,enable=True,protocol="vless",settings={"clients":[dict(self.other)]+([dict(self.client)] if self.client else [])}) for i in (3,4)]

    def request(self,method,endpoint,data=None,**kw):
        if endpoint.endswith("/status"):
            return {"success":True,"obj":{"panelVersion":self.version}}
        if method=="GET":
            if not self.client:return {"success":False,"obj":None}
            raw=dict(self.client)
            raw["uuid"]=raw.pop("id")
            raw["id"]=17
            raw["updatedAt"]=max(self.old,raw["expiryTime"])
            raw["trafficReset"]="never"
            raw["trafficResetDay"]=1
            return {"success":True,"obj":{"client":raw,"inboundIds":[3,4],"usedTraffic":self.used,
                       "externalLinks":[],"tunnelAllowedIPs":{}}}
        if endpoint.endswith("?keepTraffic=1"):
            self.assertEqual(endpoint,"/panel/api/clients/del/user_test?keepTraffic=1")
            self.assertEqual(kw,{"retries":1})
            self.assertEqual(state_for(self.path,1),"archiving")
            self.client=None
            return {"success":not self.fail}
        self.assertEqual(endpoint,"/panel/api/clients/add")
        self.assertEqual(state_for(self.path,1),"restoring")
        self.client=dict(data["client"])
        return {"success":True}

    def one(self,apply=True,now=NOW):
        return archive_one(self.path,1,10,self.factory,apply=apply,clock=lambda:now)

    def posts(self):
        return [c for c in self.api._request.call_args_list if c.args[0]=="POST"]

    def test_checkout_preflight_live_and_archived_keys(self):
        from subscription_renewal import checkout_preflight
        def preflight(owner=10):
            return checkout_preflight(self.path,1,owner,1,120,
                api_factory=self.factory,clock=lambda:NOW)
        expected=(10,1,"Paid",30,0,3)
        with patch("inbound_policy.dynamic_enabled",return_value=False):
            self.assertEqual(preflight(),expected)
            self.assertFalse(self.posts())
            with self.assertRaises(ValueError):
                preflight(11)
            self.assertEqual(self.one(),"ARCHIVED")
            self.assertEqual(len(self.posts()),1)
            with patch("inbound_policy.select_for_restore",return_value=[3,4]):
                self.assertEqual(preflight(),expected)
            self.assertEqual(len(self.posts()),1)

    def test_checkout_preflight_refuses_identity_mismatch_and_disabled_live_key(self):
        from subscription_renewal import checkout_preflight
        def preflight():
            return checkout_preflight(self.path,1,10,1,120,
                api_factory=self.factory,clock=lambda:NOW)
        with patch("inbound_policy.dynamic_enabled",return_value=False):
            self.client["subId"]="wrong"
            with self.assertRaises(ValueError):
                preflight()
            self.client["subId"]=SUB
            expiry=NOW+DAY_MS
            self.client["expiryTime"]=expiry
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE subscriptions SET end_date=? WHERE id=1",
                    (datetime.fromtimestamp(expiry/1000,timezone.utc).isoformat(),))
            with self.assertRaises(ValueError):
                preflight()
            self.assertFalse(self.posts())

    def test_preview_and_double_gate(self):
        self.assertEqual(self.one(False),"WOULD_ARCHIVE")
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_ARCHIVE_ACTIVATED":"0"}):
            self.assertEqual(self.one(),"WOULD_ARCHIVE")
        with sqlite3.connect(self.path) as db:db.execute("UPDATE settings SET value='false' WHERE key='expired_archive_enabled'")
        self.assertEqual(self.one(),"WOULD_ARCHIVE")
        self.assertFalse(self.posts())
        self.assertIsNone(state_for(self.path,1))

    def test_grace_and_unlimited_protected(self):
        with self.assertRaises(ValueError):self.one(now=self.old+6*DAY_MS)
        with sqlite3.connect(self.path) as db:db.execute("UPDATE subscriptions SET end_date=''")
        with self.assertRaises(ValueError):self.one()
        self.assertFalse(self.posts())

    def test_legacy_expiry_without_evidence_is_protected(self):
        end=datetime.fromtimestamp(self.old/1000,timezone.utc).replace(tzinfo=None).isoformat()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET end_date=?",(end,))
        with self.assertRaises(ValueError):self.one()
        self.assertEqual(run_cycle(self.path,self.factory,clock=lambda:NOW)["counts"],{"EXPIRY_TIME_UNVERIFIED":1})
        self.assertFalse(self.posts())

    def test_archive_and_paid_restore_roundtrip(self):
        self.client["totalGB"]=20*1024**3
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE manual_subscription_terms SET traffic_gb=20")
        self.assertEqual(self.one(),"ARCHIVED")
        self.assertEqual(state_for(self.path,1),"archived")
        self.assertIsNone(self.client)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT id,is_active,sub_url,end_date FROM subscriptions").fetchone(),
                             (1,1,"https://sub.invalid/old-sub",self.end))
            from order_terms import ensure_schema as ensure_order_terms
            ensure_order_terms(db)
            db.execute("INSERT INTO checkout_terms VALUES('checkout','pay',10,1,'Paid',30,0,3)")
            db.execute("INSERT INTO payments VALUES('pay',10,1,'pending',120,'native')")
            db.execute("INSERT INTO payment_processing VALUES('pay','processing','verified','none',0)")
        end=restore(self.path,1,10,"pay",1,30,self.factory,clock=lambda:NOW)
        self.assertEqual(int(end.timestamp()*1000),NOW+30*DAY_MS)
        self.assertEqual(self.client["id"],UID)
        self.assertEqual(self.client["subId"],SUB)
        self.assertEqual((self.client["totalGB"],self.client["limitIp"]),(0,3))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms").fetchone(),(0,3))
        self.assertEqual(state_for(self.path,1),"restored")
        self.assertEqual(len(self.posts()),2)
        self.assertEqual(self.used,123)
        self.assertEqual(self.other["email"],"family")

    def test_shared_options_roundtrip(self):
        from expired_key_archive import read_snapshot
        from expired_key_restore import snapshot_payload,verify_restored
        from admin_key_removal import target
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            key,ids=target(db,1,10)
        self.client.update(group="test-group",auth="test-auth",password="test-password")
        saved=read_snapshot(self.api,key,ids,(0,0),0,self.old)
        payload=snapshot_payload(key,saved,ids,self.old)
        for field in ("group","auth","password"):
            self.assertEqual(payload[field],self.client[field])
        self.client=dict(payload,enable=True)
        verify_restored(self.api,key,ids,self.client,self.used)
        expected=dict(self.client)
        self.client["password"]="changed"
        with self.assertRaises(ValueError):
            verify_restored(self.api,key,ids,expected,self.used)
        self.assertFalse(self.posts())

    def test_inconsistent_inbound_options_block_archive(self):
        self.client.update(auth="test-auth",password="test-password",group="test-group")
        original=self.inventory
        def conflicting_inventory():
            rows=original()
            rows[0]["settings"]["clients"][-1]["password"]="different"
            return rows
        self.api.get_inbounds.side_effect=lambda **kw:conflicting_inventory()
        with self.assertRaises(ValueError):
            self.one()
        self.assertFalse(self.posts())

    def test_archive_restore_with_shared_options(self):
        options=dict(group="test-group",auth="test-auth",password="test-password")
        self.client.update(options)
        self.test_archive_and_paid_restore_roundtrip()
        self.assertEqual({field:self.client[field] for field in options},options)

    def test_ambiguous_delete_not_replayed(self):
        self.fail=True
        self.assertEqual(self.one(),"ARCHIVE_REVIEW")
        with self.assertRaises(ValueError):self.one()
        self.assertEqual(len(self.posts()),1)
        self.assertEqual(state_for(self.path,1),"review")

    def test_pending_order_or_autorenew_protected(self):
        with sqlite3.connect(self.path) as db:db.execute("UPDATE subscriptions SET auto_renew=1")
        with self.assertRaises(ValueError):self.one()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET auto_renew=0")
            db.execute("INSERT INTO payments VALUES('p',10,1,'pending',120,'native')")
        with self.assertRaises(ValueError):self.one()
        self.assertFalse(self.posts())

    def test_expired_limited_key_is_archived_and_restored_with_same_limit(self):
        self.client["limitHwid"]=1
        self.test_archive_and_paid_restore_roundtrip()
        self.assertEqual(self.client["limitHwid"],1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(json.loads(db.execute("SELECT client_json FROM expired_key_archives").fetchone()[0])["limitHwid"],1)

    def test_five_device_key_archived_and_renewed(self):
        self.client["limitHwid"]=5
        self.test_archive_and_paid_restore_roundtrip()
        self.assertEqual(self.client["limitHwid"],5)

    def test_active_limited_key_not_captured_as_restorable_snapshot(self):
        from expired_key_archive import read_snapshot
        from admin_key_removal import target
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            key,ids=target(db,1,10)
        self.client.update(limitHwid=5,enable=True)
        with self.assertRaises(ValueError):
            read_snapshot(self.api,key,ids,(0,0),0,self.old,enabled=True)
        self.assertFalse(self.posts())

    def test_conflict_or_special_settings_protected(self):
        self.client["reset"]=1
        with self.assertRaises(ValueError):self.one()
        self.client["reset"]=0
        self.client["enable"]=True
        with self.assertRaises(ValueError):self.one()
        self.client["enable"]=False
        self.version="3.11.0"
        with self.assertRaises(ValueError):self.one()
        self.assertFalse(self.posts())

    def test_configured_delay_and_preview_report(self):
        with sqlite3.connect(self.path) as db:
            self.assertEqual(grace_days(db),7)
            db.execute("INSERT INTO settings VALUES('expired_archive_delay_days','10')")
        self.assertEqual(run_cycle(self.path,self.factory,clock=lambda:NOW)["counts"],{})
        with sqlite3.connect(self.path) as db:db.execute("UPDATE settings SET value='5' WHERE key='expired_archive_delay_days'")
        report=run_cycle(self.path,self.factory,clock=lambda:NOW)
        self.assertEqual(report["counts"],{"WOULD_ARCHIVE":1})
        self.assertNotIn(UID,json.dumps(report))
        self.assertFalse(self.posts())

if __name__=="__main__":
    unittest.main()
