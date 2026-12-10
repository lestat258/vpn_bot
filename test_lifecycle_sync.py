import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import Mock,patch
from lifecycle_sync import ensure_schema,run_cycle,reconcile_one,blocked

NOW=1800000000000
END=NOW+86400000*20
UID="12345678-1234-4234-8234-123456789abc"

class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        self.end=datetime.fromtimestamp(END/1000,timezone.utc).isoformat()
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,end_date TEXT,tariff_id INTEGER,is_active INTEGER,auto_renew INTEGER,managed_by_vpn4us INTEGER,traffic_used_gb REAL);
            CREATE TABLE users(telegram_id INTEGER,is_blocked INTEGER);
            INSERT INTO users VALUES(10,0),(11,0);
            CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
            INSERT INTO servers VALUES(2,'https://panel.invalid','fake',1);
            CREATE TABLE vpn4us_issue_journal(subscription_id INTEGER,state TEXT,telegram_id INTEGER,server_id INTEGER,email TEXT,client_uuid TEXT,subid TEXT);
            CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
            INSERT INTO subscription_inbound_memberships VALUES(1,2,3),(1,2,4);
            CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,status TEXT);
            CREATE TABLE payment_processing(payment_id TEXT,vpn_state TEXT);
            CREATE TABLE tariffs(id INTEGER,name TEXT,traffic_gb REAL,ip_limit INTEGER);
            INSERT INTO tariffs VALUES(1,'Paid',5,3);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
            INSERT INTO settings VALUES('lifecycle_repair_enabled','true');
            CREATE TABLE manual_subscription_terms(subscription_id INTEGER,traffic_gb REAL,ip_limit INTEGER,issued_days INTEGER);
            INSERT INTO manual_subscription_terms VALUES(1,0,0,30);
            """)
            db.execute("INSERT INTO subscriptions VALUES(1,10,2,'user_test',?,'sub',?,1,1,0,1,0)",(UID,self.end))
            db.execute("INSERT INTO vpn4us_issue_journal VALUES(1,'verified',10,2,'user_test',?,'sub')",(UID,))
            ensure_schema(db)
        self.client=dict(email="user_test",id=UID,subId="sub",enable=True,expiryTime=END,totalGB=0,limitIp=0,flow="vision")
        self.other=dict(email="family",id="87654321-1234-4234-8234-123456789abc",subId="family-sub")
        self.api=Mock()
        self.api.get_inbounds.side_effect=lambda **kw:[dict(id=i,protocol="vless",settings={"clients":[dict(self.client),dict(self.other)]}) for i in (3,4)]
        self.api._request.side_effect=self.request
        self.factory=Mock(return_value=self.api)
        self.used=2*1024**3
        self.fail=False

    def request(self,method,endpoint,data=None,**kw):
        if endpoint.endswith("/status"):
            return {"success":True,"obj":{"panelVersion":"3.12.0"}}
        if method=="GET":
            return {"success":True,"obj":{"client":dict(self.client),"inboundIds":[3,4],"usedTraffic":self.used}}
        self.assertEqual(endpoint,"/panel/api/clients/update/user_test?inboundIds=3,4")
        self.assertTrue(data)
        self.assertTrue(set(data)<={"expiryTime","totalGB","limitIp"})
        for field,value in data.items():
            self.assertEqual(value,{"expiryTime":END,"totalGB":0,"limitIp":0}[field])
        self.assertEqual(kw,{"retries":1})
        with sqlite3.connect(self.path) as db:self.assertTrue(blocked(db,1))
        self.client.update(data)
        return {"success":not self.fail}

    def posts(self):
        return [c for c in self.api._request.call_args_list if c.args[0]=="POST"]

    def one(self,repair=False):
        return reconcile_one(self.path,1,10,self.factory,allow_repair=repair,clock=lambda:NOW)

    def test_traffic_and_individual_limits(self):
        self.assertEqual(self.one(),"MATCH")
        with sqlite3.connect(self.path) as db:self.assertEqual(db.execute("SELECT traffic_used_gb FROM subscriptions").fetchone(),(2.0,))
        self.assertFalse(self.posts())

    def test_legacy_naive_utc_or_moscow_never_auto_repaired(self):
        from datetime import timedelta
        for offset in (0,3):
            naive=(datetime.fromtimestamp(END/1000,timezone.utc)+timedelta(hours=offset)).replace(tzinfo=None).isoformat()
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE subscriptions SET end_date=? WHERE id=1",(naive,))
            self.client["expiryTime"]=END
            with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}):
                self.assertEqual(self.one(True),"LEGACY_EXPIRY_MATCH")
                with self.assertRaises(ValueError):
                    reconcile_one(self.path,1,10,self.factory,preview=True,clock=lambda:NOW)
                self.client["expiryTime"]=END+86400000
                self.assertEqual(self.one(True),"EXPIRY_TIME_UNVERIFIED")
        self.assertFalse(self.posts())

    def test_confirmed_legacy_epoch_repairs_only_real_difference(self):
        from subscription_expiry_evidence import record
        end=datetime.fromtimestamp(END/1000,timezone.utc).replace(tzinfo=None).isoformat()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET end_date=? WHERE id=1",(end,))
            record(db,1,end,END,"issue")
        self.assertEqual(self.one(),"MATCH")
        self.client["expiryTime"]+=86400000
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}):
            self.assertEqual(self.one(True),"EXPIRY_REPAIRED")
        self.assertEqual(len(self.posts()),1)

    def test_disabled_gate_reports_only(self):
        self.client["expiryTime"]+=86400000
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"0"}):
            self.assertEqual(self.one(True),"EXPIRY_DIFFERS")
        self.assertFalse(self.posts())

    def test_repair_only_expiry(self):
        self.client["expiryTime"]+=86400000
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}):
            self.assertEqual(self.one(True),"EXPIRY_REPAIRED")
        self.assertEqual(self.client["limitIp"],0)
        self.assertEqual(self.client["subId"],"sub")
        self.assertEqual(len(self.posts()),1)
        with sqlite3.connect(self.path) as db:self.assertFalse(blocked(db,1))

    def test_confirmed_terms_are_repaired_only_with_gate(self):
        self.client["expiryTime"]=0
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"0"}):
            self.assertEqual(self.one(True),"TERMS_DIFFER")
        self.assertFalse(self.posts())
        self.client.update(expiryTime=END,limitIp=3)
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}):
            self.assertEqual(self.one(True),"TERMS_REPAIRED")
        self.assertEqual(self.client["limitIp"],0)
        self.assertEqual(self.client["id"],UID)
        self.assertEqual(len(self.posts()),1)

    def test_unrecorded_legacy_limits_never_overwritten(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM manual_subscription_terms")
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}):
            self.assertEqual(self.one(True),"LIMITS_DIFFER")
        self.assertFalse(self.posts())

    def test_ambiguous_write_held(self):
        self.client["expiryTime"]+=86400000
        self.fail=True
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}):
            self.assertEqual(self.one(True),"REPAIR_REVIEW")
            with self.assertRaises(ValueError):self.one(True)
        self.assertEqual(len(self.posts()),1)
        with sqlite3.connect(self.path) as db:
            from refund_access import blocks_renewal
            self.assertTrue(blocks_renewal(db,1))

    def test_counter_decrease(self):
        self.assertEqual(self.one(),"MATCH")
        self.used=0
        self.assertEqual(self.one(),"TRAFFIC_COUNTER_DECREASED")

    def test_inventory_protects_manual_key_and_no_secrets_in_report(self):
        report=run_cycle(self.path,self.factory)
        self.assertEqual(report["unlinked_counts"],{"UNLINKED_OTHER_PREFIX_PROTECT":1})
        self.assertNotIn(UID,json.dumps(report))
        self.assertNotIn("family-sub",json.dumps(report))
        self.assertFalse(self.posts())

    def test_missing_server_reference_marks_partial_and_blocks_scheduled_repair(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions VALUES(2,11,99,'user_missing',?,'other-sub',?,1,1,0,1,0)",
                       ("12345678-4321-4234-8234-123456789abc",self.end))
        self.client["expiryTime"]+=86400000
        with patch.dict(os.environ,{"VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}):
            report=run_cycle(self.path,self.factory,repair_cycle=True)
        self.assertEqual(report["status"],"PARTIAL")
        self.assertEqual(report["unconfigured_server_ids"],[99])
        self.assertFalse(report["repair_enabled"])
        self.assertEqual(report["counts"].get("SERVER_UNVERIFIED"),1)
        self.assertFalse(self.posts())

    def test_tombstones_are_ignored_and_manual_scan_works_when_disabled(self):
        from admin_key_removal import ensure_removal_schema
        with sqlite3.connect(self.path) as db:
            ensure_removal_schema(db)
            db.execute("INSERT INTO admin_key_removals(subscription_id,telegram_id,server_id,state) VALUES(1,10,2,'done')")
            db.execute("UPDATE subscriptions SET is_active=0 WHERE id=1")
            db.execute("INSERT INTO settings VALUES('lifecycle_sync_enabled','false')")
        self.assertEqual(run_cycle(self.path,self.factory)["status"],"DISABLED")
        report=run_cycle(self.path,self.factory,manual=True)
        self.assertEqual(report["subscriptions"],[])
        self.assertFalse(self.posts())

    def test_hold_classification_uses_one_connection(self):
        from lifecycle_sync import local_hold_status
        from expired_key_restore import ensure_schema as ensure_archive
        with sqlite3.connect(self.path) as db:
            ensure_archive(db)
            db.execute("""INSERT INTO expired_key_archives
                (subscription_id,telegram_id,server_id,original_end,client_json,inbound_ids_json,used_bytes,state)
                VALUES(1,10,2,?,'{}','[]',0,'archived')""",(self.end,))
        with patch("lifecycle_sync.sqlite3.connect",wraps=sqlite3.connect) as connect:
            self.assertEqual(local_hold_status(self.path,1,"MATCH_MANAGED"),"EXPIRED_ARCHIVED")
            self.assertEqual(connect.call_count,1)
        for state,expected in (("archiving","ARCHIVE_IN_PROGRESS"),("restoring","RESTORE_IN_PROGRESS"),
                               ("review","ARCHIVE_REVIEW"),("restored","MATCH_MANAGED")):
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE expired_key_archives SET state=?",(state,))
            self.assertEqual(local_hold_status(self.path,1,"MATCH_MANAGED"),expected)

    def test_refund_hold_precedes_archive_and_blocks_cycle(self):
        from lifecycle_sync import local_hold_status
        from expired_key_restore import ensure_schema as ensure_archive
        from refund_access import DDL
        with sqlite3.connect(self.path) as db:
            ensure_archive(db)
            db.execute("""INSERT INTO expired_key_archives
                (subscription_id,telegram_id,server_id,original_end,client_json,inbound_ids_json,used_bytes,state)
                VALUES(1,10,2,?,'{}','[]',0,'archived')""",(self.end,))
            db.execute(DDL)
            db.execute("INSERT INTO refunded_subscription_access VALUES('refund',1,?,'done')",(self.end,))
        self.assertEqual(local_hold_status(self.path,1,"MATCH_MANAGED"),"REFUND_HELD")
        report=run_cycle(self.path,self.factory)
        self.assertEqual(report["counts"],{"REFUND_HELD":1})
        self.assertFalse(self.posts())
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM refunded_subscription_access")
            db.execute("ALTER TABLE payment_processing ADD COLUMN subscription_id INTEGER")
            db.execute("ALTER TABLE payment_processing ADD COLUMN refund_state TEXT")
            db.execute("INSERT INTO payment_processing(payment_id,vpn_state,subscription_id,refund_state) VALUES('refund','done',1,'full_done')")
        self.assertEqual(local_hold_status(self.path,1,"MATCH_MANAGED"),"REFUND_HELD")

    def test_pending_payment_blocks(self):
        with sqlite3.connect(self.path) as db:db.execute("INSERT INTO payments VALUES('p',10,1,'pending')")
        with self.assertRaises(ValueError):self.one(True)
        self.assertFalse(self.posts())

if __name__=="__main__":
    unittest.main()
