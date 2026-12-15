import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace
import tariff_device_limits as d
import order_terms
from catalog_admin import create_tariff,update_tariff,tariff_snapshot,CatalogConflict
from web_key_issue import prepare,issue,GrantConflict


class TermsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('hwid_new_keys','5');
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER);
                INSERT INTO users VALUES(42,0);
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,
                    duration_days INTEGER,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
                INSERT INTO tariffs VALUES(1,'Month',150,30,0,3,1),(2,'Admin Tariff',0,0,0,0,0);
                CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER);""")

    def test_existing_defaults_and_explicit_zero(self):
        self.assertEqual(d.read(self.path,1),5)
        self.assertEqual(d.read(self.path,2,manual=True),0)
        tid=create_tariff(self.path,"New",100,30,0,3,device_limit=10)
        self.assertEqual(d.read(self.path,tid),10)
        old=tariff_snapshot(self.path,tid)
        update_tariff(self.path,tid,"New",100,30,0,3,expected=old,device_limit=0,expected_device_limit=10)
        self.assertEqual(d.read(self.path,tid),0)
        self.assertEqual(tariff_snapshot(self.path,tid),old)
        with self.assertRaises(CatalogConflict):
            update_tariff(self.path,tid,"New",100,30,0,3,expected=old,device_limit=5,expected_device_limit=10)
        self.assertEqual(d.read(self.path,tid),0)

    def test_frozen_checkout_and_legacy_no_retroactive_snapshot(self):
        with sqlite3.connect(self.path) as db:
            order_terms.ensure_schema(db)
            db.execute("INSERT INTO checkout_terms VALUES('legacy','p0',42,1,'Month',30,0,3)")
            order_terms.capture(db,"new",42,1,15000)
            order_terms.bind(db,"new","p1")
            d.put(db,1,10)
            order_terms.capture(db,"legacy",42,1,15000)
            order_terms.capture(db,"next",42,1,15000)
            self.assertEqual(db.execute("SELECT checkout_id,device_limit FROM checkout_device_limits ORDER BY checkout_id").fetchall(),
                             [("new",5),("next",10)])
            from tariff_schedule import PriceChanged
            with self.assertRaises(PriceChanged):
                order_terms.capture(db,"new",42,1,15000)

    async def test_manual_explicit_and_tariff_snapshot(self):
        with sqlite3.connect(self.path) as db:
            d.put(db,2,4)
        plan=prepare(self.path,42,2,"0","0","0",devices="/skip")
        self.assertEqual(plan[2],(0,0.0,0,4))
        vpn=SimpleNamespace(create_subscription=AsyncMock(return_value={"success":True}))
        await issue(self.path,plan,vpn)
        self.assertEqual(vpn.create_subscription.await_args.kwargs["device_limit"],4)
        zero=prepare(self.path,42,2,"0","0","0",devices="0")
        await issue(self.path,zero,vpn)
        self.assertEqual(vpn.create_subscription.await_args.kwargs["device_limit"],0)
        with sqlite3.connect(self.path) as db:
            d.put(db,2,7)
        with self.assertRaises(GrantConflict):
            await issue(self.path,plan,vpn)
        self.assertEqual(vpn.create_subscription.await_count,2)

    def test_limit_validation(self):
        for v in (None,False,True,"",101,-1,"5.0","-1",5.5,"1e2"):
            with self.assertRaises(ValueError):
                d.validate(v)

    def test_same_default_for_paid_and_manual_issue(self):
        self.assertEqual(d.read(self.path,1),5)
        self.assertEqual(d.read(self.path,1,manual=True),5)
        self.assertEqual(prepare(self.path,42,1,"/skip","/skip","/skip",devices="/skip")[2],(30,0.0,3,5))
        self.assertEqual(d.read(self.path,2),0)
        tid=create_tariff(self.path,"Gift",100,30,0,3,scope="manual")
        self.assertEqual(d.read(self.path,tid,manual=True),5)
        self.assertEqual(prepare(self.path,42,tid,"/skip","/skip","/skip",devices="/skip")[2][-1],5)
        with sqlite3.connect(self.path) as db:
            d.put(db,1,0)
        self.assertEqual(prepare(self.path,42,1,"/skip","/skip","/skip",devices="/skip")[2][-1],0)
