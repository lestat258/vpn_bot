import base64
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,Mock

import device_limit_notices as n

NOW=1800000000
HEAD={"X-Hwid-Active":"true","X-Hwid-Max-Devices-Reached":"true"}
DUMMY=b"socks://192.0.2.1:1#Device%20limit%20reached\n"
ANN={"x-hwid-active":"true","announce":"base64:"+base64.b64encode(b"Device limit reached").decode()}

class NativeDenialTests(unittest.TestCase):
    def test_exact_native_denial(self):
        self.assertTrue(n.rejected(404,HEAD))
        self.assertTrue(n.rejected(200,ANN,DUMMY))
        self.assertTrue(n.rejected(200,ANN,base64.b64encode(DUMMY)))
        self.assertFalse(n.rejected(200,{"x-hwid-active":"true","x-hwid-limit":"true"}))
        self.assertFalse(n.rejected(404,{"x-hwid-active":"true","x-hwid-limit":"true"}))
        self.assertFalse(n.rejected(404,dict(HEAD,**{"X-Hwid-Blocked":"true"})))
        self.assertFalse(n.rejected(404,dict(HEAD,**{"X-Hwid-Not-Supported":"true"})))
        self.assertFalse(n.rejected(404,{}))
        self.assertFalse(n.rejected(200,ANN,b"normal-config"))
        self.assertFalse(n.rejected(200,ANN,DUMMY+b"vless://other"))
        self.assertFalse(n.rejected(200,ANN,b"!"*4097))
        self.assertFalse(n.rejected(503,HEAD))
        self.assertFalse(n.rejected(200,{"x-hwid-active":"true"},DUMMY))

class NoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/"db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('hwid_notices_enabled','1');
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,
                    xui_subid TEXT,is_active INTEGER,managed_by_vpn4us INTEGER,end_date TEXT);
                INSERT INTO subscriptions VALUES(1,11,2,'synthetic-subscription',1,1,'2030-01-01T00:00:00+00:00');
                CREATE TABLE users(telegram_id INTEGER,is_blocked INTEGER);
                INSERT INTO users VALUES(11,0);
                CREATE TABLE servers(id INTEGER,is_active INTEGER);
                INSERT INTO servers VALUES(2,1);
            """)

    def event(self,when=NOW,server=2,sub="synthetic-subscription"):
        return n.record_rejection(self.path,server,sub,404,HEAD,clock=lambda:when)

    def claim(self,when=NOW):
        return n.claim(self.path,clock=lambda:when)

    def test_dedup_and_identity_only(self):
        self.assertFalse(self.event(server=3))
        self.assertFalse(self.event(sub="wrong"))
        self.assertTrue(self.event())
        self.assertFalse(self.event(NOW+1))
        self.assertEqual(self.claim(),(1,1,11))
        self.assertIsNone(self.claim())
        n.finish(self.path,1,"sent",clock=lambda:NOW)
        self.assertFalse(self.event(NOW+3600))
        self.assertTrue(self.event(NOW+n.COOLDOWN))
        with sqlite3.connect(self.path) as db:
            rows=db.execute("SELECT * FROM device_limit_outbox").fetchall()
            self.assertNotIn("synthetic-subscription",str(rows))

    def test_stale_or_reassigned_event_not_delivered(self):
        self.assertTrue(self.event())
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET xui_subid='replacement'")
        self.assertEqual(self.claim(),(1,1,None))
        self.assertTrue(self.event(NOW+n.COOLDOWN,sub="replacement"))
        self.assertEqual(self.claim(NOW+n.COOLDOWN+n.MAX_AGE+1),(2,1,None))

    def test_duplicate_blocked_disabled_or_expired_fail_closed(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions VALUES(2,11,2,'synthetic-subscription',0,1,'')")
        self.assertFalse(self.event())
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM subscriptions WHERE id=2")
            db.execute("UPDATE users SET is_blocked=1")
        self.assertFalse(self.event())
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE users SET is_blocked=0")
            db.execute("UPDATE subscriptions SET end_date='2020-01-01T00:00:00+00:00'")
        self.assertFalse(self.event())
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET end_date='2030-01-01T00:00:00+00:00'")
            db.execute("UPDATE settings SET value='0'")
        self.assertFalse(self.event())

    async def test_send_once_and_notice_navigation(self):
        from unittest.mock import patch
        from callback_navigation import notice_button
        self.assertTrue(self.event())
        bot=Mock()
        bot.send_message=AsyncMock(side_effect=TimeoutError())
        original=n.claim
        with patch("device_limit_notices.claim",side_effect=lambda path:original(path,clock=lambda:NOW)):
            await n.drain(self.path,bot)
            await n.drain(self.path,bot)
        bot.send_message.assert_awaited_once()
        args=bot.send_message.await_args
        self.assertEqual(args.args[0],11)
        message=Mock(text=args.args[1],caption=None,reply_markup=args.kwargs["reply_markup"])
        self.assertTrue(notice_button(message,"hwid_notice_1"))
        self.assertFalse(notice_button(message,"hwid_notice_2"))
        self.assertFalse(notice_button(message,"hwconfirm_1_12_1234567890abcdef"))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM device_limit_outbox").fetchone()[0],"unconfirmed")
