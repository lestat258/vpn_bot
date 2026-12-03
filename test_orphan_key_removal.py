import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
from key_inventory import label
from orphan_key_removal import preview,remove,candidate_list

UID="12345678-1234-4234-8234-123456789abc"
FAMILY="87654321-1234-4234-8234-123456789abc"

class OrphanTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT);
            CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
            INSERT INTO servers VALUES(2,'https://panel.invalid','fake',1);
            CREATE TABLE vpn4us_issue_journal(state TEXT,email TEXT,client_uuid TEXT,subid TEXT);
            """)
        self.key=("user_lab",UID,"sub")
        self.fp=label(2,self.key)
        self.client=dict(email=self.key[0],id=UID,subId="sub",enable=True,expiryTime=0,totalGB=0,limitIp=0)
        self.family=dict(email="family",id=FAMILY,subId="family-sub",enable=True,expiryTime=0,totalGB=0)
        self.api=Mock()
        self.api.get_inbounds.side_effect=lambda **kw:self.rows()
        self.api.get_inbound.side_effect=lambda iid:self.rows()[0]
        self.api._request.side_effect=self.request
        self.factory=Mock(return_value=self.api)
        self.posts=0
        self.fail=False

    def rows(self):
        return [dict(id=1,protocol="vless",settings={"clients":[dict(self.family)]+([dict(self.client)] if self.client else [])})]

    def request(self,method,endpoint,data=None,**kw):
        if endpoint.endswith("/status"):
            return {"success":True,"obj":{"panelVersion":"3.12.0"}}
        if method=="GET":
            if self.client:
                return {"success":True,"obj":{"client":dict(self.client),"inboundIds":[1],"usedTraffic":13}}
            return {"success":False,"obj":None}
        self.posts+=1
        self.assertEqual(endpoint,"/panel/api/clients/del/user_lab?keepTraffic=1")
        self.assertEqual(kw,{"retries":1})
        if self.fail:
            return None
        self.client=None
        return {"success":True}

    def plan(self):
        return preview(self.path,self.fp,self.factory)

    def test_live_list_excludes_personal_and_known_history(self):
        self.assertEqual(candidate_list(self.path,self.factory),[{"server_id":2,"email":"user_lab","fingerprint":self.fp,"inbounds":[1]}])
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions VALUES(1,'USER_LAB','different','other')")
        self.assertEqual(candidate_list(self.path,self.factory),[])
        with self.assertRaises(ValueError):self.plan()
        self.assertEqual(self.posts,0)

    def test_scoped_removal_and_gate(self):
        plan=self.plan()
        with patch.dict(os.environ,{"VPN4US_ORPHAN_REMOVE_ACTIVATED":"0"}):
            self.assertEqual(remove(self.path,plan,self.factory),"ORPHAN_REMOVE_DISABLED")
        self.assertEqual(self.posts,0)
        with patch.dict(os.environ,{"VPN4US_ORPHAN_REMOVE_ACTIVATED":"1"}):
            self.assertEqual(remove(self.path,plan,self.factory),"ORPHAN_REMOVED")
            with self.assertRaises(ValueError):remove(self.path,plan,self.factory)
        self.assertEqual(self.posts,1)
        self.assertEqual(self.rows()[0]["settings"]["clients"],[self.family])

    def test_personal_key_not_candidate(self):
        with self.assertRaises(ValueError):
            preview(self.path,label(2,("family",FAMILY,"family-sub")),self.factory)
        self.assertEqual(self.posts,0)

    def test_database_history_and_alias_protected(self):
        for row in (("other",UID,"other"),("user_lab","other","other"),("other","other","sub")):
            with sqlite3.connect(self.path) as db:
                db.execute("INSERT INTO subscriptions VALUES(1,?,?,?)",row)
            with self.assertRaises(ValueError):self.plan()
            with sqlite3.connect(self.path) as db:db.execute("DELETE FROM subscriptions")
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO vpn4us_issue_journal VALUES('verified','other',?,'other')",(UID,))
        with self.assertRaises(ValueError):self.plan()
        self.assertEqual(self.posts,0)

    def test_unresolved_issue_protected(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO vpn4us_issue_journal VALUES('prepared','new',NULL,NULL)")
        with self.assertRaises(ValueError):self.plan()

    def test_stale_preview_and_failed_delete_held(self):
        plan=self.plan()
        self.client["expiryTime"]=1800000000000
        with patch.dict(os.environ,{"VPN4US_ORPHAN_REMOVE_ACTIVATED":"1"}):
            with self.assertRaises(ValueError):remove(self.path,plan,self.factory)
            self.assertEqual(self.posts,0)
            plan=self.plan()
            self.fail=True
            self.assertEqual(remove(self.path,plan,self.factory),"ORPHAN_REMOVE_REVIEW")
            with self.assertRaises(ValueError):self.plan()
        self.assertEqual(self.posts,1)

    def test_other_panel_unavailable(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO servers VALUES(3,'https://other.invalid','fake',0)")
        other=Mock()
        other.get_inbounds.return_value=None
        self.factory.side_effect=[self.api,other]
        with self.assertRaises(ValueError):self.plan()
        self.assertEqual(self.posts,0)
