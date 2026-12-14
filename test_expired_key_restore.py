import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from expired_key_restore import ensure_schema,restore,state_for,blocks_membership_sync
from subscription_renewal import DAY_MS

NOW=1800000000000
UID="12345678-1234-4234-8234-123456789abc"
EMAIL="user_test"
SUB="old-sub"

class RestoreTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        self.old=NOW-8*DAY_MS
        self.end=datetime.fromtimestamp(self.old/1000,timezone.utc).isoformat()
        self.saved=dict(email=EMAIL,id=UID,subId=SUB,enable=False,expiryTime=self.old,
                        totalGB=1000000,limitIp=0,flow="",security="auto",tgId=0,
                        comment="",group="",reset=0,limitHwid=0)
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,end_date TEXT,tariff_id INTEGER,is_active INTEGER,auto_renew INTEGER,managed_by_vpn4us INTEGER,sub_url TEXT);
            CREATE TABLE users(telegram_id INTEGER,is_blocked INTEGER);
            INSERT INTO users VALUES(10,0),(11,0);
            CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
            INSERT INTO servers VALUES(2,'https://panel.invalid','fake',1);
            CREATE TABLE vpn4us_issue_journal(subscription_id INTEGER,state TEXT,telegram_id INTEGER,server_id INTEGER,email TEXT,client_uuid TEXT,subid TEXT);
            CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
            INSERT INTO subscription_inbound_memberships VALUES(1,2,3),(1,2,4);
            CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,status TEXT,amount_rub REAL,origin TEXT);
            INSERT INTO payments VALUES('pay',10,2,'pending',120,'native');
            CREATE TABLE payment_processing(payment_id TEXT,vpn_state TEXT,payment_state TEXT,refund_state TEXT,is_legacy INTEGER);
            INSERT INTO payment_processing VALUES('pay','processing','verified','none',0);
            CREATE TABLE tariffs(id INTEGER,name TEXT,duration_days INTEGER,price_rub REAL);
            INSERT INTO tariffs VALUES(2,'Paid',30,120);
            """)
            db.execute("INSERT INTO subscriptions VALUES(1,10,2,?,?,?,?,1,1,0,1,'https://sub.invalid/old-sub')",(EMAIL,UID,SUB,self.end))
            db.execute("INSERT INTO vpn4us_issue_journal VALUES(1,'verified',10,2,?,?,?)",(EMAIL,UID,SUB))
            from order_terms import ensure_schema as ensure_order_terms
            ensure_order_terms(db)
            from manual_key_terms import ensure_schema as ensure_manual_terms
            ensure_manual_terms(db)
            db.execute("INSERT INTO manual_subscription_terms VALUES(1,?,0,30)",(1000000/1024**3,))
            db.execute("INSERT INTO checkout_terms VALUES('checkout','pay',10,2,'Paid',30,0,3)")
            ensure_schema(db)
            db.execute("""INSERT INTO expired_key_archives(subscription_id,telegram_id,server_id,original_end,
                client_json,inbound_ids_json,used_bytes,state) VALUES(1,10,2,?,?,?,123,'archived')""",
                (self.end,json.dumps(self.saved),json.dumps([3,4])))
        self.client=None
        self.used=123
        self.fail_response=False
        self.version="3.12.0"
        self.api=Mock()
        self.api._request.side_effect=self.request
        self.api.get_inbounds.side_effect=lambda **kw:self.inventory()
        self.api.get_inbound.side_effect=lambda iid:next(r for r in self.inventory() if r["id"]==iid)
        self.factory=Mock(return_value=self.api)
        policy=patch("expired_key_restore.select_for_restore",return_value=[3,4])
        self.policy=policy.start()
        self.addCleanup(policy.stop)

    def inventory(self):
        return [dict(id=i,enable=True,protocol="vless",settings={"clients":[dict(self.client)] if self.client else []}) for i in (3,4)]

    def request(self,method,endpoint,data=None,**kw):
        if endpoint.endswith("/status"):
            return {"success":True,"obj":{"panelVersion":self.version}}
        if method=="GET":
            return {"success":True,"obj":{"client":dict(self.client),"inboundIds":[3,4],"usedTraffic":self.used}} if self.client else {"success":False,"obj":None}
        self.assertEqual(endpoint,"/panel/api/clients/add")
        self.assertEqual(kw,{"retries":1})
        self.assertEqual(state_for(self.path,1),"restoring")
        self.assertEqual(data["inboundIds"],[3,4])
        self.client=dict(data["client"])
        return {"success":not self.fail_response}

    def run_restore(self):
        return restore(self.path,1,10,"pay",2,30,self.factory,clock=lambda:NOW)

    def posts(self):
        return [c for c in self.api._request.call_args_list if c.args[0]=="POST"]

    def test_paid_restore_preserves_identity_link_and_terms(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE tariffs SET duration_days=7 WHERE id=2")
        end=self.run_restore()
        self.assertEqual(int(end.timestamp()*1000),NOW+30*DAY_MS)
        self.assertEqual((self.client["id"],self.client["subId"],self.client["limitIp"],self.client["totalGB"]),(UID,SUB,3,0))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT id,sub_url,tariff_id FROM subscriptions").fetchone(),(1,"https://sub.invalid/old-sub",2))
            self.assertFalse(blocks_membership_sync(db,1))
            self.assertEqual(db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms WHERE subscription_id=1").fetchone(),(0,3))
        self.assertEqual(state_for(self.path,1),"restored")
        with self.assertRaises(ValueError):self.run_restore()
        self.assertEqual(len(self.posts()),1)


    def hwid_policy_fixture(self, *, evidence="paid", original_name="Old ordinary"):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('hwid_new_keys','5');
                ALTER TABLE vpn4us_issue_journal ADD COLUMN tariff_id INTEGER;
                UPDATE vpn4us_issue_journal SET tariff_id=1;
                ALTER TABLE payment_processing ADD COLUMN subscription_id INTEGER;
                CREATE TABLE trial_claims(telegram_id INTEGER,tariff_id INTEGER,state TEXT,subscription_id INTEGER);
            """)
            db.execute("INSERT INTO tariffs VALUES(1,?,30,120)",(original_name,))
            if evidence=="paid":
                db.execute("INSERT INTO payments VALUES('prior',10,1,'paid',120,'native')")
                db.execute("INSERT INTO payment_processing VALUES('prior','done','verified','none',0,1)")
            elif evidence=="trial":
                db.execute("INSERT INTO trial_claims VALUES(10,1,'done',1)")
            elif evidence=="unlinked":
                db.execute("INSERT INTO payments VALUES('prior',10,1,'paid',120,'native')")
                db.execute("INSERT INTO payment_processing VALUES('prior','done','verified','none',0,99)")
            elif evidence=="refunded":
                db.execute("INSERT INTO payments VALUES('prior',10,1,'paid',120,'native')")
                db.execute("INSERT INTO payment_processing VALUES('prior','done','verified','refunded',0,1)")

    def test_paid_archive_applies_hwid_without_changing_original_snapshot(self):
        self.hwid_policy_fixture()
        self.run_restore()
        self.assertEqual(self.client["limitHwid"],5)
        self.assertEqual((self.client["id"],self.client["subId"],self.client["limitIp"],self.client["totalGB"]),(UID,SUB,3,0))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(json.loads(db.execute("SELECT client_json FROM expired_key_archives").fetchone()[0])["limitHwid"],0)
            self.assertEqual(db.execute("SELECT sub_url FROM subscriptions").fetchone()[0],"https://sub.invalid/old-sub")

    def test_trial_archive_applies_hwid_after_paid_renewal(self):
        self.hwid_policy_fixture(evidence="trial")
        self.run_restore()
        self.assertEqual(self.client["limitHwid"],5)

    def test_unlinked_history_preserves_old_limit(self):
        self.hwid_policy_fixture(evidence="unlinked")
        self.run_restore()
        self.assertEqual(self.client["limitHwid"],0)

    def test_refunded_history_does_not_authorize_restore(self):
        self.hwid_policy_fixture(evidence="refunded")
        with self.assertRaises(ValueError):
            self.run_restore()
        self.assertEqual(self.posts(),[])
        self.assertEqual(state_for(self.path,1),"archived")

    def test_manual_archive_preserves_old_limit(self):
        self.hwid_policy_fixture(original_name="Admin Tariff")
        self.run_restore()
        self.assertEqual(self.client["limitHwid"],0)

    def test_hidden_manual_tariff_preserves_old_limit(self):
        self.hwid_policy_fixture()
        from tariff_visibility import save_special
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE tariffs ADD COLUMN is_active INTEGER DEFAULT 1")
            db.execute("UPDATE tariffs SET is_active=0 WHERE id=1")
            save_special(db,1,"manual",0)
        self.run_restore()
        self.assertEqual(self.client["limitHwid"],0)

    def test_flag_disabled_preserves_old_limit(self):
        self.hwid_policy_fixture()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='0' WHERE key='hwid_new_keys'")
        self.run_restore()
        self.assertEqual(self.client["limitHwid"],0)

    def test_restore_invalidates_legacy_active_snapshot(self):
        self.hwid_policy_fixture()
        with sqlite3.connect(self.path) as db:
            from missing_key_restore import ensure_schema
            ensure_schema(db)
            db.execute("INSERT INTO active_key_snapshots VALUES(1,'old','{}','[]',0,1)")
        self.run_restore()
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM active_key_snapshots WHERE subscription_id=1").fetchone())

    def test_dynamic_paid_restore_after_old_inbound_deleted(self):
        import os
        attached=[]
        def inventory():
            return [dict(id=i,enable=enabled,protocol="vless",excludeFromSub=hidden,
                         settings={"clients":[dict(self.client)] if self.client and i in attached else []})
                    for i,enabled,hidden in ((4,True,False),(5,True,False),(6,True,True),(7,False,False))]
        self.inventory=inventory
        def request(method,endpoint,data=None,**kw):
            if endpoint.endswith("/status"):
                return {"success":True,"obj":{"panelVersion":self.version}}
            if method=="GET":
                if endpoint.endswith("/inbounds/list"):
                    return {"success":True,"obj":self.inventory()}
                return {"success":True,"obj":{"client":dict(self.client),
                    "inboundIds":attached,"usedTraffic":self.used}} if self.client else {"success":False,"obj":None}
            self.assertEqual(endpoint,"/panel/api/clients/add")
            self.assertEqual(kw,{"retries":1})
            self.assertEqual(state_for(self.path,1),"restoring")
            self.assertEqual(data["inboundIds"],[4,5])
            attached.extend(data["inboundIds"])
            self.client=dict(data["client"])
            return {"success":True}
        self.api._request.side_effect=request
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            end=self.run_restore()
        self.assertEqual(int(end.timestamp()*1000),NOW+30*DAY_MS)
        self.assertEqual((self.client["id"],self.client["subId"],self.client["limitIp"],self.client["totalGB"]),(UID,SUB,3,0))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT id,sub_url FROM subscriptions").fetchone(),(1,"https://sub.invalid/old-sub"))
            self.assertEqual([r[0] for r in db.execute("SELECT inbound_id FROM subscription_inbound_memberships ORDER BY inbound_id")],[4,5])
        self.assertEqual(state_for(self.path,1),"restored")
        self.assertEqual(len(self.posts()),1)

    def test_dynamic_restore_without_visible_routes_keeps_archive(self):
        import os
        self.inventory=lambda:[dict(id=4,enable=True,protocol="vless",excludeFromSub=True,settings={"clients":[]})]
        old_request=self.api._request.side_effect
        self.api._request.side_effect=lambda method,endpoint,*a,**kw: ({"success":True,"obj":self.inventory()} if endpoint.endswith("/inbounds/list") else old_request(method,endpoint,*a,**kw))
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            with self.assertRaises(ValueError):
                self.run_restore()
        self.assertEqual(state_for(self.path,1),"archived")
        self.assertFalse(self.posts())

    def test_missing_archive_is_not_permission(self):
        with sqlite3.connect(self.path) as db:db.execute("DELETE FROM expired_key_archives")
        with self.assertRaises(ValueError):self.run_restore()
        self.assertFalse(self.posts())

    def test_unverified_payment_refused(self):
        with sqlite3.connect(self.path) as db:db.execute("UPDATE payment_processing SET payment_state='pending'")
        with self.assertRaises(ValueError):self.run_restore()
        self.assertFalse(self.posts())

    def test_identity_conflict_refused(self):
        self.client=dict(self.saved)
        with self.assertRaises(ValueError):self.run_restore()
        self.assertFalse(self.posts())

    def test_ambiguous_write_held(self):
        self.fail_response=True
        with self.assertRaises(ValueError):self.run_restore()
        self.assertEqual(state_for(self.path,1),"review")
        with self.assertRaises(ValueError):self.run_restore()
        self.assertEqual(len(self.posts()),1)

    def test_traffic_loss_held(self):
        self.used=0
        with self.assertRaises(ValueError):self.run_restore()
        self.assertEqual(state_for(self.path,1),"review")

    def test_version_or_policy_mismatch_no_write(self):
        self.version="3.11.0"
        with self.assertRaises(ValueError):self.run_restore()
        self.version="3.12.0"
        self.policy.return_value=[3]
        with self.assertRaises(ValueError):self.run_restore()
        self.assertFalse(self.posts())

    def test_admin_removed_refused(self):
        from admin_key_removal import ensure_removal_schema
        with sqlite3.connect(self.path) as db:
            ensure_removal_schema(db)
            db.execute("INSERT INTO admin_key_removals(subscription_id,telegram_id,server_id,state) VALUES(1,10,2,'done')")
        with self.assertRaises(ValueError):self.run_restore()
        self.assertFalse(self.posts())

if __name__=="__main__":
    unittest.main()
