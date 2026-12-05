import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
from admin_key_removal import preview,remove,status,verify_memberships

class KeyRemoval(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,end_date TEXT,tariff_id INTEGER,is_active INTEGER,auto_renew INTEGER,managed_by_vpn4us INTEGER);
            INSERT INTO subscriptions VALUES(1,10,2,'owned','uid','sub','2027-01-01',1,1,1,1);
            CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
            INSERT INTO servers VALUES(2,'https://panel.invalid','fake',1);
            CREATE TABLE vpn4us_issue_journal(subscription_id INTEGER,state TEXT,telegram_id INTEGER,server_id INTEGER,email TEXT,client_uuid TEXT,subid TEXT);
            INSERT INTO vpn4us_issue_journal VALUES(1,'verified',10,2,'owned','uid','sub');
            CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
            INSERT INTO subscription_inbound_memberships VALUES(1,2,3);
            CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,status TEXT);
            CREATE TABLE payment_processing(payment_id TEXT,vpn_state TEXT);
            """)
        self.addCleanup(patch.stopall)
        patch("auto_renewal.pending",return_value=False).start()
        patch("referral_redemption.pending",return_value=False).start()
        self.client={"email":"owned","id":"uid","subId":"sub","enable":True,"expiryTime":1798761600000,"totalGB":0}
        self.other={"email":"other","id":"otheruid","subId":"othersub"}
        self.api=Mock()
        self.api._request.return_value={"success":True,"obj":{"client":self.client,"inboundIds":[3]}}
        self.api.get_inbounds.side_effect=[self.inventory(self.client,self.other),self.inventory(self.other)]
        self.factory=Mock(return_value=self.api)
    def inventory(self,*clients):
        return [{"id":3,"protocol":"vless","settings":{"clients":list(clients)}}]
    def test_scoped_removal_and_no_repeat(self):
        expected=preview(self.path,1,10)
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"done")
        self.assertEqual(status(self.path,1),"done")
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"held")
        posts=[x for x in self.api._request.call_args_list if x.args[0]=="POST"]
        self.assertEqual(len(posts),1)
        self.assertEqual(posts[0].args,("POST","/panel/api/clients/del/owned"))
        self.assertEqual(posts[0].kwargs,{"retries":1})
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT is_active,auto_renew FROM subscriptions").fetchone(),(0,0))
    def test_unknown_owner_and_unbound_pending_payment(self):
        with self.assertRaises(ValueError):preview(self.path,1,11)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments VALUES('p',10,1,'pending')")
        expected=preview(self.path,1,10)
        self.factory.assert_not_called()
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"done")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM payments WHERE payment_id='p'").fetchone(),("pending",))
    def test_uncertain_result_is_held(self):
        expected=preview(self.path,1,10)
        self.api.get_inbounds.side_effect=[self.inventory(self.client),self.inventory(self.client)]
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"review")
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"held")
    def test_duplicate_identity_refuses_write(self):
        expected=preview(self.path,1,10)
        self.api.get_inbounds.side_effect=[self.inventory(self.client,{"email":"other","id":"uid","subId":"else"})]
        with self.assertRaises(ValueError):remove(self.path,1,10,expected,self.factory)
        self.assertIsNone(status(self.path,1))
        self.assertFalse(any(c.args[0]=="POST" for c in self.api._request.call_args_list))

    def absent_inventory(self):
        self.api._request.return_value={"success":False,"obj":None}
        self.api.get_inbounds.side_effect=None
        self.api.get_inbounds.return_value=self.inventory(self.other)
        self.api.get_inbound.return_value=self.inventory(self.other)[0]
    def test_absent_closes_local_only_and_preserves_history(self):
        self.absent_inventory()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments VALUES('history',10,1,'paid')")
        expected=preview(self.path,1,10)
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"absent")
        self.assertEqual(status(self.path,1),"done")
        self.assertFalse(any(c.args[0]=="POST" for c in self.api._request.call_args_list))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT is_active,auto_renew FROM subscriptions").fetchone(),(0,0))
            self.assertEqual(db.execute("SELECT method FROM admin_key_removals").fetchone(),("local_absent",))
            self.assertEqual(db.execute("SELECT status FROM payments WHERE payment_id='history'").fetchone(),("paid",))
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"held")
    def test_absent_transport_failure_refuses(self):
        self.absent_inventory()
        self.api._request.return_value=None
        with self.assertRaises(ValueError):remove(self.path,1,10,preview(self.path,1,10),self.factory)
        self.assertIsNone(status(self.path,1))
    def test_absent_direct_inbound_has_uuid_alias_refuses(self):
        self.absent_inventory()
        self.api.get_inbound.return_value=self.inventory({"email":"renamed","uuid":"uid","subId":"different"})[0]
        with self.assertRaises(ValueError):remove(self.path,1,10,preview(self.path,1,10),self.factory)
        self.assertIsNone(status(self.path,1))
    def test_absent_other_configured_panel_refuses(self):
        self.absent_inventory()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO servers VALUES(3,'https://other.invalid','fake',0)")
        other=Mock()
        other._request.return_value={"success":True,"obj":{"client":self.client}}
        self.factory.side_effect=[self.api,other]
        with self.assertRaises(ValueError):remove(self.path,1,10,preview(self.path,1,10),self.factory)
        self.assertIsNone(status(self.path,1))
    def test_absent_missing_membership_refuses(self):
        self.absent_inventory()
        self.api.get_inbounds.return_value=[{"id":4,"protocol":"vless","settings":{"clients":[]}}]
        with self.assertRaises(ValueError):remove(self.path,1,10,preview(self.path,1,10),self.factory)
        self.assertIsNone(status(self.path,1))
    def test_absent_second_inventory_changed_refuses(self):
        self.absent_inventory()
        self.api.get_inbounds.side_effect=[self.inventory(self.other),self.inventory(self.client)]
        with self.assertRaises(ValueError):remove(self.path,1,10,preview(self.path,1,10),self.factory)
        self.assertIsNone(status(self.path,1))


    def test_imported_key_without_native_journal_or_memberships(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM vpn4us_issue_journal")
            db.execute("DELETE FROM subscription_inbound_memberships")
            db.execute("UPDATE subscriptions SET managed_by_vpn4us=0")
        expected=preview(self.path,1,10)
        self.assertEqual(remove(self.path,1,10,expected,self.factory),"done")
        self.api.session.close.assert_called_once()

    def test_imported_absent_key_without_memberships(self):
        self.absent_inventory()
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM vpn4us_issue_journal")
            db.execute("DELETE FROM subscription_inbound_memberships")
        self.assertEqual(remove(self.path,1,10,preview(self.path,1,10),self.factory),"absent")
        self.assertFalse(any(c.args[0]=="POST" for c in self.api._request.call_args_list))

    def test_related_and_unrelated_renewal_orders(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE manual_renewal_attempts(checkout_id TEXT,telegram_id INTEGER,subscription_id INTEGER,state TEXT);
            CREATE TABLE checkout_terms(checkout_id TEXT,payment_id TEXT);
            INSERT INTO payments VALUES('p',10,1,'pending');
            INSERT INTO manual_renewal_attempts VALUES('c',10,2,'registered');
            INSERT INTO checkout_terms VALUES('c','p');
            """)
        preview(self.path,1,10)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE manual_renewal_attempts SET subscription_id=1")
        preview(self.path,1,10)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payment_processing VALUES('p','processing')")
        with self.assertRaises(ValueError):
            preview(self.path,1,10)

    def test_duplicate_local_identity_is_not_deleted(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions SELECT 2,11,server_id,xui_email,xui_client_uid,xui_subid,end_date,tariff_id,1,0,0 FROM subscriptions")
        with self.assertRaises(ValueError):
            preview(self.path,1,10)
        self.factory.assert_not_called()

    def test_visible_clause_hides_only_completed_removal(self):
        from admin_key_removal import visible_clause
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT id FROM subscriptions s WHERE "+visible_clause(db)).fetchall(),[(1,)])
        self.assertEqual(remove(self.path,1,10,preview(self.path,1,10),self.factory),"done")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT id FROM subscriptions s WHERE "+visible_clause(db)).fetchall(),[])
            self.assertEqual(db.execute("SELECT id FROM subscriptions").fetchall(),[(1,)])
