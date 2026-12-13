import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from expiry_reminders import run_cycle, status, stage


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"data.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
            CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER);
            CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT);
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,end_date TEXT,is_active INTEGER,xui_email TEXT);
            CREATE TABLE notifications(subscription_id INTEGER,type TEXT);
            INSERT INTO users VALUES(1,0),(2,1);
            INSERT INTO tariffs VALUES(1,'<VPN>');
            INSERT INTO subscriptions VALUES(1,1,1,'2026-12-03T15:00:00',1,'user<&>'),
              (2,1,1,'',1,'lifetime'),(3,2,1,'2026-12-03',1,'blocked'),(4,1,1,'2026-12-03',0,'inactive'),
              (5,1,1,'invalid',1,'invalid');
            """)
        self.sender=AsyncMock()

    def clock(self, value):
        return lambda: datetime.fromisoformat(value).replace(tzinfo=timezone.utc)

    async def test_daily_stages_and_no_duplicates(self):
        self.assertEqual((await run_cycle(self.db,self.sender,clock=self.clock("2026-11-30T07:00:00")))["sent"],0)
        for day in ("2026-12-01","2026-12-02","2026-12-03"):
            clock=self.clock(day+"T07:00:00")
            self.assertEqual((await run_cycle(self.db,self.sender,clock=clock))["sent"],1)
            self.assertEqual((await run_cycle(self.db,self.sender,clock=clock))["sent"],0)
        self.assertEqual(self.sender.await_count,3)
        counts,heartbeat=status(self.db)
        self.assertEqual([counts[k] for k in ("expiring_2days","expiring_1day","expiring_today")],[1,1,1])
        self.assertIn("&lt;VPN&gt;",self.sender.await_args.args[1])
        for call in self.sender.await_args_list:
            self.assertIn("user&lt;&amp;&gt;",call.args[1])
            self.assertNotIn("Ключ №1",call.args[1])
            self.assertEqual(call.args[2],1)
        self.assertEqual((await run_cycle(self.db,self.sender,clock=self.clock("2026-12-04T07:00:00")))["sent"],0)

    async def test_renewal_creates_new_cycle(self):
        await run_cycle(self.db,self.sender,clock=self.clock("2026-12-01T07:00:00"))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE subscriptions SET end_date='2027-01-03T15:00:00' WHERE id=1")
        self.assertEqual((await run_cycle(self.db,self.sender,clock=self.clock("2026-12-01T07:00:00")))["sent"],0)
        self.assertEqual((await run_cycle(self.db,self.sender,clock=self.clock("2027-01-01T07:00:00")))["sent"],1)

    async def test_ambiguous_delivery_is_not_replayed(self):
        self.sender.side_effect=TimeoutError()
        clock=self.clock("2026-12-01T07:00:00")
        self.assertEqual((await run_cycle(self.db,self.sender,clock=clock))["unconfirmed"],1)
        self.assertEqual((await run_cycle(self.db,self.sender,clock=clock))["unconfirmed"],0)
        self.assertEqual(self.sender.await_count,1)
        self.assertEqual(status(self.db)[0]["unconfirmed"],1)

    def test_reminder_renew_button(self):
        from expiry_reminders import renewal_keyboard
        button=renewal_keyboard().inline_keyboard[0][0]
        self.assertEqual((button.text,button.callback_data),("🔄 Продлить","expiry_renew_select"))
        for sid in (1, 42, 9223372036854775807):
            button=renewal_keyboard(sid).inline_keyboard[0][0]
            self.assertEqual(button.callback_data,f"expiry_renew_key_{sid}")
            self.assertLessEqual(len(button.callback_data.encode()),64)
        for invalid in (0,-1,True,"42",9223372036854775808):
            with self.assertRaises(ValueError):
                renewal_keyboard(invalid)

    def test_calendar_boundary(self):
        now=datetime.fromisoformat("2026-11-30T22:00:00+00:00")
        self.assertEqual(stage("2026-12-03T15:00:00",now),2)
        self.assertEqual(stage("2026-12-03T22:00:00+00:00",now),3)
