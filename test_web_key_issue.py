import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace
from web_key_issue import prepare, IssuePreviews, revalidate, issue
from admin_broadcast import Previews


class WebGrantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER);
            INSERT INTO users VALUES(43,0),(44,1);
            CREATE TABLE tariffs(id INTEGER,name TEXT,price_rub REAL,duration_days INTEGER,
                traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
            INSERT INTO tariffs VALUES(1,'Admin Tariff',0,0,0,0,0),
                (2,'Paid',120,30,50,3,1),(3,'Old',120,30,50,3,0);""")

    def test_preview_explicit_zero(self):
        plan=prepare(self.path,43,1,"0","0","0")
        self.assertEqual(plan[2],(0,0.0,0))
        self.assertEqual(prepare(self.path,43,2,"/skip","/skip","/skip")[2],(30,50.0,3))

    def test_blank_blocked_and_inactive_rejected(self):
        for args in ((43,1,"","0","0"),(44,1,"0","0","0"),(43,3,"0","0","0")):
            with self.assertRaises(ValueError):
                prepare(self.path,*args)

    def test_csrf_and_single_use_session_binding(self):
        previews=IssuePreviews()
        plan=prepare(self.path,43,1,"0","0","0")
        token=previews.create("first",plan)
        self.assertTrue(previews.check("first",previews.csrf("first")))
        self.assertFalse(previews.check("second",previews.csrf("first")))
        with self.assertRaises(ValueError):
            previews.take("second",token,43)
        self.assertEqual(previews.take("first",token,43),plan)
        with self.assertRaises(ValueError):
            previews.take("first",token,43)

    def test_expired_confirmation_and_wrong_recipient(self):
        now=[0]
        previews=IssuePreviews(store=Previews(clock=lambda: now[0]))
        plan=prepare(self.path,43,1,"0","0","0")
        token=previews.create("first",plan)
        now[0]=301
        with self.assertRaises(ValueError):
            previews.take("first",token,43)
        token=previews.create("first",plan)
        with self.assertRaises(ValueError):
            previews.take("first",token,44)

    async def test_issue_exactly_confirmed_parameters(self):
        plan=prepare(self.path,43,2,"0","2,5","0")
        vpn=SimpleNamespace(create_subscription=AsyncMock(return_value={"success":True}))
        self.assertTrue((await issue(self.path,plan,vpn))["success"])
        vpn.create_subscription.assert_awaited_once_with(telegram_id=43,tariff_id=2,
            days=0,traffic_gb=2.5,ip_limit=0,allow_additional_key=True,manual_issue=True)

    async def test_changed_tariff_never_calls_panel(self):
        plan=prepare(self.path,43,2,"0","0","0")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE tariffs SET ip_limit=5 WHERE id=2")
        vpn=SimpleNamespace(create_subscription=AsyncMock())
        with self.assertRaises(ValueError):
            await issue(self.path,plan,vpn)
        vpn.create_subscription.assert_not_awaited()


if __name__=="__main__":
    unittest.main()
