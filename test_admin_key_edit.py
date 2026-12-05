import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from datetime import datetime
from admin_key_edit import ensure_schema, read, prepare, apply, blocked
from manual_key_terms import ensure_schema as terms_schema

class EditTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,end_date TEXT,tariff_id INTEGER,is_active INTEGER,auto_renew INTEGER,managed_by_vpn4us INTEGER);
            INSERT INTO subscriptions VALUES(1,10,2,'owned','uid','sub','',1,1,1,1);
            CREATE TABLE users(telegram_id INTEGER,is_blocked INTEGER);
            INSERT INTO users VALUES(10,0),(11,0);
            CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
            INSERT INTO servers VALUES(2,'https://panel.invalid','fake',1);
            CREATE TABLE vpn4us_issue_journal(subscription_id INTEGER,state TEXT,telegram_id INTEGER,server_id INTEGER,email TEXT,client_uuid TEXT,subid TEXT);
            INSERT INTO vpn4us_issue_journal VALUES(1,'verified',10,2,'owned','uid','sub');
            CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
            INSERT INTO subscription_inbound_memberships VALUES(1,2,3),(1,2,4);
            CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,status TEXT);
            CREATE TABLE payment_processing(payment_id TEXT,vpn_state TEXT);
            """)
            ensure_schema(db)
            terms_schema(db)
        self.client=dict(email="owned",id="uid",subId="sub",enable=True,expiryTime=0,totalGB=10*1024**3,limitIp=3,flow="vision",limitHwid=8)
        self.other=dict(email="family",id="other",subId="other")
        self.version="3.12.0"
        self.fail=False
        self.api=Mock()
        self.api.get_inbounds.side_effect=lambda **kw:[dict(id=i,protocol="vless",settings={"clients":[dict(self.client),dict(self.other)]}) for i in (3,4)]
        self.api._request.side_effect=self.request
        self.factory=Mock(return_value=self.api)

    def request(self,method,endpoint,data=None,**kwargs):
        if endpoint.endswith("/status"):
            return {"success":True,"obj":{"panelVersion":self.version}}
        if method=="GET":
            return {"success":True,"obj":{"client":dict(self.client),"inboundIds":[3,4],"usedTraffic":1024}}
        with sqlite3.connect(self.path) as db:
            self.assertTrue(blocked(db,1))
        self.assertEqual(endpoint,"/panel/api/clients/update/owned?inboundIds=3,4")
        self.assertEqual(kwargs,{"retries":1})
        self.assertEqual(set(data),{"expiryTime","totalGB","limitIp"})
        self.client.update(data)
        return {"success":not self.fail}

    def plan(self):
        return prepare(read(self.path,1,10,self.factory),"0","0","0")

    def posts(self):
        return [c for c in self.api._request.call_args_list if c.args[0]=="POST"]

    def test_exact_zero_and_identity_preserved(self):
        self.assertEqual(apply(self.path,self.plan(),self.factory),"done")
        self.assertEqual((self.client["id"],self.client["subId"],self.client["limitHwid"]),("uid","sub",8))
        self.assertEqual(self.client["limitIp"],0)
        self.assertEqual(self.client["totalGB"],0)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms").fetchone(),(0.0,0))
            self.assertEqual(db.execute("SELECT auto_renew FROM subscriptions").fetchone(),(0,))
            self.assertFalse(blocked(db,1))

    def test_older_version_and_wrong_owner(self):
        self.version="3.11.0"
        with self.assertRaises(ValueError):self.plan()
        with self.assertRaises(ValueError):read(self.path,1,11,self.factory)
        self.assertFalse(self.posts())

    def test_stale_preview(self):
        plan=self.plan()
        self.client["limitIp"]=4
        with self.assertRaises(ValueError):apply(self.path,plan,self.factory)
        self.assertFalse(self.posts())

    def test_uncertain_write_blocks_retry_and_renewal(self):
        plan=self.plan()
        self.fail=True
        self.assertEqual(apply(self.path,plan,self.factory),"review")
        with self.assertRaises(ValueError):apply(self.path,plan,self.factory)
        self.assertEqual(len(self.posts()),1)
        with sqlite3.connect(self.path) as db:
            from refund_access import blocks_renewal
            self.assertTrue(blocks_renewal(db,1))
            self.assertEqual(db.execute("SELECT state FROM admin_key_edits").fetchone(),("review",))

    def test_skip_preserves_exact_expiry_and_limits(self):
        snap=read(self.path,1,10,self.factory)
        plan=prepare(snap,"/skip","/skip","/skip")
        self.assertEqual(apply(self.path,plan,self.factory),"unchanged")
        self.assertFalse(self.posts())

    def test_imported_disabled_key_can_be_edited_without_enabling(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM vpn4us_issue_journal")
            db.execute("UPDATE subscriptions SET is_active=0,managed_by_vpn4us=0")
        self.client["enable"]=False
        self.assertEqual(apply(self.path,self.plan(),self.factory),"done")
        self.assertFalse(self.client["enable"])
        self.assertEqual(self.client["limitIp"],0)

    def test_consumed_traffic_rejected(self):
        snap=read(self.path,1,10,self.factory)
        with self.assertRaises(ValueError):prepare(snap,"/skip","0.0000001","/skip")

if __name__=="__main__":
    unittest.main()


    def test_completed_refund_does_not_authorize_edit(self):
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE payment_processing ADD COLUMN subscription_id INTEGER")
            db.execute("ALTER TABLE payment_processing ADD COLUMN refund_state TEXT")
            db.execute("INSERT INTO payments VALUES('refunded',10,1,'paid')")
            db.execute("INSERT INTO payment_processing VALUES('refunded','done',1,'full_done')")
        with self.assertRaises(ValueError):
            read(self.path,1,10,self.factory)
        self.factory.assert_not_called()
