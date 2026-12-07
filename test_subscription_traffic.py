import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
import httpx
import subscription_traffic as traffic


class TrafficTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE users(telegram_id INTEGER,is_blocked INTEGER);
                CREATE TABLE subscriptions(id INTEGER,telegram_id INTEGER,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,server_id INTEGER,managed_by_vpn4us INTEGER);
                CREATE TABLE servers(id INTEGER,url TEXT,api_token TEXT,is_active INTEGER);
                CREATE TABLE settings(key TEXT,value TEXT);
                INSERT INTO users VALUES(42,0),(43,0);
                INSERT INTO servers VALUES(1,'https://panel.example/base','token-one',1),(2,'https://other.example','token-two',1);
                INSERT INTO subscriptions VALUES(1,42,'client+one','uuid-one','sub-one',1,1),
                    (2,43,'other','uuid-other','sub-other',2,1),(3,42,'legacy','uuid-old',NULL,NULL,0);
            """)

    def test_owner_and_assigned_panel_only(self):
        self.assertEqual(traffic.target(self.path,1,42),
                         ("client+one","uuid-one","sub-one","https://panel.example/base","token-one"))
        self.assertIsNone(traffic.target(self.path,1,43))
        self.assertIsNone(traffic.target(self.path,3,42))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE servers SET url='http://panel.example' WHERE id=1")
        self.assertIsNone(traffic.target(self.path,1,42))

    def test_imported_key_works_without_promoting_ownership(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET managed_by_vpn4us=0 WHERE id=1")
        self.assertEqual(traffic.target(self.path,1,42),
                         ("client+one","uuid-one","sub-one","https://panel.example/base","token-one"))
        self.assertIsNone(traffic.target(self.path,1,43))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT managed_by_vpn4us FROM subscriptions WHERE id=1").fetchone(),(0,))
            db.execute("UPDATE subscriptions SET xui_subid='sub-one' WHERE id=2")
        self.assertIsNone(traffic.target(self.path,1,42))

    def test_removed_key_not_read(self):
        from admin_key_removal import ensure_removal_schema
        with sqlite3.connect(self.path) as db:
            ensure_removal_schema(db)
            db.execute("INSERT INTO admin_key_removals(subscription_id,telegram_id,server_id,state) VALUES(1,42,1,'done')")
        self.assertIsNone(traffic.target(self.path,1,42))

    def test_http_test_exception_is_exact_and_test_only(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE servers SET url='http://127.0.0.1:18253/vpn4us-lab' WHERE id=1")
        with patch.dict("os.environ", {"VPN4US_PAYMENT_MODE":"test"}):
            self.assertIsNone(traffic.target(self.path,1,42))
            lab="/var/lib/vpn4us-test/data/data.db"
            url="http://127.0.0.1:18253/vpn4us-lab"
            self.assertTrue(traffic.lab_http_allowed(lab,url))
            self.assertFalse(traffic.lab_http_allowed(lab,"http://127.0.0.1:18254/vpn4us-lab"))
            self.assertFalse(traffic.lab_http_allowed(lab,"http://panel.example"))
        with patch.dict("os.environ", {"VPN4US_PAYMENT_MODE":"live"}):
            self.assertFalse(traffic.lab_http_allowed(lab,url))

    @staticmethod
    def reply(used):
        return {"success":True,"obj":{"client":{"email":"client+one","uuid":"uuid-one","subId":"sub-one"},
                                      "inboundIds":[1,2,3],"usedTraffic":used}}

    def test_single_authoritative_counter_and_identity(self):
        for value in (0,1024**3,3*1024**3):
            self.assertEqual(traffic.verified_usage(self.reply(value),"client+one","uuid-one","sub-one"),value)
        for value in (None,True,-1,1.2,"0",2**63):
            self.assertIsNone(traffic.verified_usage(self.reply(value),"client+one","uuid-one","sub-one"))
        self.assertIsNone(traffic.verified_usage(self.reply(1),"client+one","different","sub-one"))
        self.assertIsNone(traffic.verified_usage(self.reply(1),"client+one","uuid-one","different"))

    async def test_only_one_get_even_for_three_inbounds(self):
        requests=[]
        async def handler(request):
            requests.append(request)
            self.assertEqual(request.method,"GET")
            self.assertEqual(request.url.host,"panel.example")
            self.assertTrue(request.url.raw_path.endswith(b"/clients/get/client%2Bone"))
            self.assertEqual(request.headers["authorization"],"Bearer token-one")
            return httpx.Response(200,json=self.reply(2*1024**3))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=False) as client:
            self.assertEqual(await traffic.read_usage(client,traffic.target(self.path,1,42)),2*1024**3)
        self.assertEqual(len(requests),1)

    async def test_unavailable_never_shown_as_zero(self):
        with patch.object(traffic,"read_usage",AsyncMock(side_effect=TimeoutError)):
            self.assertIsNone(await traffic.usage(self.path,1,42))
        self.assertEqual(traffic.usage_label(None),"Не удалось получить данные")
        self.assertEqual(traffic.usage_label(0),"0,00 ГБ")
        self.assertEqual(traffic.usage_label(1),"менее 0,01 ГБ")
        self.assertEqual(traffic.usage_label(3*1024**3),"3,00 ГБ")
