"""V17 regressions with isolated SQLite, no live Telegram or VPN."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from admin_broadcast import select_audience, Previews, validate_message
from test_renewal_checkout import load_functions
from jinja2 import Environment, FileSystemLoader, select_autoescape
from admin_number_format import register_number_filters
from date_display import display_date,display_utc_msk

class AdminV17(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER,referrer_id INTEGER);
                INSERT INTO users VALUES(1,0,0),(2,0,1),(3,0,1),(4,0,0),(5,1,1),(6,0,0);
                ALTER TABLE users ADD COLUMN created_at TEXT;
                UPDATE users SET created_at=CURRENT_TIMESTAMP;
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,is_active INTEGER,end_date TEXT,tariff_id INTEGER);
                INSERT INTO subscriptions VALUES(1,1,1,'2099-01-01',1),(2,1,0,'2000-01-01',1),
                    (3,3,0,'2000-01-01',1),(4,5,1,'2099-01-01',1),(5,6,1,datetime('now','+1 day'),2);
                CREATE TABLE payments(telegram_id INTEGER,status TEXT,tariff_id INTEGER,amount_rub REAL,created_at TEXT);
                INSERT INTO payments VALUES(1,'paid',1,120,CURRENT_TIMESTAMP),(2,'paid',1,120,CURRENT_TIMESTAMP),
                    (3,'paid',1,120,'2000-01-01'),(4,'paid',0,120,CURRENT_TIMESTAMP),(5,'paid',1,120,CURRENT_TIMESTAMP),
                    (6,'paid',2,0,CURRENT_TIMESTAMP),(4,'pending',1,120,CURRENT_TIMESTAMP);
                CREATE TABLE tariffs(id INTEGER,name TEXT);
                INSERT INTO tariffs VALUES(1,'Paid'),(2,'Trial');
                CREATE TABLE broadcasts(id INTEGER PRIMARY KEY,message TEXT,filter TEXT,status TEXT,total_sent INTEGER DEFAULT 0,created_at TEXT DEFAULT CURRENT_TIMESTAMP,sent_at TEXT);
            """)
    def test_audiences_and_fail_closed(self):
        with sqlite3.connect(self.path) as db:
            expected={"active":(1,6),"all":(1,2,3,4,6),"expired":(3,),"lost":(2,3),"never":(4,6),"ending":(6,),"referral":(2,3)}
            for kind,ids in expected.items():
                self.assertEqual(select_audience(db,kind),ids)
            self.assertEqual(select_audience(db,"individual","1,5 1 4"),(1,4))
            for kind,ids in [("bad",""),("individual",""),("individual","1 OR 1=1")]:
                with self.assertRaises(ValueError):
                    select_audience(db,kind,ids)
    def test_preview_session_single_use_expiry(self):
        clock=[0]
        p=Previews(lambda:clock[0])
        token=p.create("one","<b>Hello</b>","active","",(1,6))
        self.assertTrue(p.check("one",p.csrf("one")))
        self.assertFalse(p.check("two",p.csrf("one")))
        with self.assertRaises(ValueError):
            p.take("two",token)
        self.assertEqual(p.take("one",token),("<b>Hello</b>","active","",(1,6)))
        with self.assertRaises(ValueError):
            p.take("one",token)
        token=p.create("one","Hello","all","",(1,))
        clock[0]=301
        with self.assertRaises(ValueError):
            p.take("one",token)
        self.assertEqual(validate_message("<b>Hello &amp; world</b>"),"Hello & world")
        for value in ("<script>alert(1)</script>","<b>Unclosed","x"*4097):
            with self.assertRaises(ValueError):
                validate_message(value)
    def test_analytics_current_and_period(self):
        from marketing_analytics import acquisition
        env=load_functions("admin_modules/analytics.py",{"analytics_data"},
            dict(sqlite3=sqlite3,closing=closing,datetime=datetime,timezone=timezone,timedelta=timedelta,PERIODS={"7":7,"30":30,"90":90},acquisition=acquisition))
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE payments ADD COLUMN payment_id TEXT")
            db.execute("UPDATE payments SET payment_id=CAST(rowid AS TEXT)")
            db.execute("CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,refund_state TEXT)")
        data=env["analytics_data"](self.path,"30")
        self.assertEqual(data["active_users"],2)
        self.assertEqual(data["unblocked_users"],5)
        self.assertEqual(data["total_users"],6)
        self.assertEqual(len(data["payments_daily"]),30)
        self.assertEqual(data["total_revenue"],480)
        self.assertEqual(data["total_payments"],4)
        self.assertEqual(data["free_activations"],1)
        self.assertEqual(data["marketing"]["registered"],6)
        self.assertEqual(data["marketing"]["first_buyers"],3)
        self.assertIsNone(data["marketing"]["trials"])
        today=datetime.now(timezone(timedelta(hours=3))).date()
        self.assertEqual(len(env["analytics_data"](self.path,"bad",today=today)["payments_daily"]),today.day)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payment_processing VALUES('1','full_done'),('2','partial_review')")
        data=env["analytics_data"](self.path,today=today)
        self.assertEqual(data["period"],"month")
        self.assertEqual(data["total_revenue"],240)
        self.assertEqual(data["total_refunds"],120)
        self.assertEqual(data["total_payments"],2)
        self.assertEqual(sum(v for _,v in data["payments_daily"]),240)
        self.assertEqual(data["active_keys"],3)
        self.assertEqual(data["payments_daily"][-1][0],today.isoformat())
    def test_delivery_counters(self):
        env=load_functions("broadcast_delivery.py",{"create_broadcast","record_delivery"},
            dict(sqlite3=sqlite3,closing=closing,DB_PATH=self.path))
        load_functions("admin_modules/broadcast.py",{"history"},env)
        bid=env["create_broadcast"]("Hi","active",(1,6))
        env["record_delivery"](bid,True)
        env["record_delivery"](bid,False)
        row=env["history"]()[0]
        self.assertEqual((row[4],row[6],row[7]),(1,2,1))
    def test_mobile_templates_and_escaped_preview(self):
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        env.filters["display_date"]=display_date
        env.filters["display_utc_msk"]=display_utc_msk
        from broadcast_schedule import schedule_label
        env.filters["schedule_label"]=schedule_label
        req=SimpleNamespace(url=SimpleNamespace(path="/broadcast"),query_params={})
        html=env.get_template("broadcast.html").render(request=req,broadcasts=[(1,"test","active","partial",1,"2026-12-01",2,1)],
            audiences={"active":"Активные"},message="test",kind="active",ids="",csrf="test",
            preview={"token":"token","text":"<script>alert(1)</script>","label":"Активные","count":2})
        self.assertIn("mobile-records",html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",html)
        self.assertIn("Частично",html)
        self.assertNotIn("← Вернуться",html)
    def test_health_timestamp(self):
        import asyncio
        env=load_functions("admin_modules/auth.py",{"health_check"},dict(datetime=datetime,timezone=timezone))
        now=datetime.now(timezone.utc)
        data=asyncio.run(env["health_check"]())
        self.assertEqual(data["status"],"ok")
        self.assertLess(abs((datetime.fromisoformat(data["timestamp"])-now).total_seconds()),5)
