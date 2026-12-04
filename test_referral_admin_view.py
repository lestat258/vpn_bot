import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from decimal import Decimal
from jinja2 import Environment, FileSystemLoader, select_autoescape
from admin_number_format import register_number_filters
from referral_admin_view import load_referrals


class ReferralAdminTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT,value TEXT);
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,username TEXT,first_name TEXT,is_blocked INTEGER,referrer_id INTEGER,created_at TEXT);
                INSERT INTO users VALUES(1,'owner','Owner <safe>',0,0,'2026-10-01'),(2,'friend1','A',0,1,'2026-10-01'),
                    (3,'friend2','B',0,1,'2026-10-02'),(4,'other','Other',0,0,'2026-10-03'),
                    (5,'otherfriend','C',0,4,'2026-10-04');
                CREATE TABLE referral_legacy_qualified(recipient_id INTEGER,payer_id INTEGER,historical_payment_count INTEGER,source TEXT);
                INSERT INTO referral_legacy_qualified VALUES(1,2,5,'yadreno-cutover'),(1,3,1,'yadreno-cutover');
                CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER,payment_state TEXT,vpn_state TEXT,refund_state TEXT);
            """)
    def add_awards(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE referral_purchase_awards(payment_id TEXT PRIMARY KEY,payer_id INTEGER,recipient_id INTEGER,
                    action TEXT,rate_percent INTEGER,duration_days INTEGER,centidays INTEGER,created_at TEXT,credited_centidays INTEGER);
                INSERT INTO payments VALUES('one',2,1,120,'paid'),('two',3,1,120,'paid'),('three',5,1,120,'paid');
                INSERT INTO payment_processing VALUES('one',0,'verified','done','none'),('two',0,'verified','done','full_done'),('three',0,'verified','done','none');
                INSERT INTO referral_purchase_awards VALUES('one',2,1,'renew',10,30,300,'2026-11-30 22:30:00',300),
                    ('two',3,1,'new_key',10,30,300,'2026-12-01 11:00:00',300),
                    ('three',5,4,'renew',10,30,300,'2026-11-30 20:00:00',300);
                CREATE TABLE referral_redemptions(request_id TEXT,owner INTEGER,subscription_id INTEGER,state TEXT,centidays INTEGER,updated_at TEXT);
                INSERT INTO referral_redemptions VALUES('r1',1,7,'done',200,'2026-12-02 12:00:00'),
                    ('r2',1,7,'reserved',100,'2026-12-02 13:00:00');
            """)
    def test_empty_ledger_legacy_status_and_read_only(self):
        before=self.path.read_bytes()
        v=load_referrals(self.path,owner="1")
        self.assertEqual(v["rows"][0]["paid"],2)
        self.assertEqual(v["rows"][0]["invited"],2)
        self.assertEqual(v["rows"][0]["legacy"],2)
        self.assertEqual(v["rows"][0]["earned"],0)
        self.assertEqual(v["event_count"],0)
        self.assertEqual(self.path.read_bytes(),before)
    def test_month_moscow_filters_and_full_totals(self):
        self.add_awards()
        v=load_referrals(self.path,month="2026-12",page_size=1)
        self.assertEqual(v["totals"]["owners"],2)
        self.assertEqual(v["totals"]["period_earned"],3)
        self.assertEqual(v["totals"]["earned"],6)
        self.assertEqual(v["totals"]["period_applied"],2)
        self.assertEqual(v["totals"]["pending"],1)
        self.assertEqual(v["totals"]["invalid"],1)
        self.assertEqual(v["rows"][0]["paid"],2)
        self.assertEqual(v["rows"][0]["available"],0)
        self.assertEqual(v["pages"],2)
        self.assertEqual(v["event_count"],4)
        self.assertEqual(load_referrals(self.path,month="2026-11",status="activity")["totals"]["owners"],1)
        self.assertEqual(load_referrals(self.path,month="2026-12",status="review")["totals"]["owners"],1)
        self.assertEqual(load_referrals(self.path,query="@other",level="1")["totals"]["owners"],1)
    def test_referral_owner_id_substring(self):
        with sqlite3.connect(self.path) as db,db:
            db.execute("INSERT INTO users VALUES(835903009,'partial','Имя',0,0,'2026-11-01')")
            db.execute("INSERT INTO users VALUES(900,'child','Friend',0,835903009,'2026-11-01')")
        data=load_referrals(self.path,query="3009")
        self.assertEqual([r["id"] for r in data["rows"]],[835903009])
        self.assertEqual(load_referrals(self.path,query="30%9")["totals"]["owners"],0)

    def test_active_tier_separates_history_and_current_clients(self):
        self.add_awards()
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                INSERT INTO settings VALUES('referral_active_tiers_enabled','true');
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,price_rub REAL);
                INSERT INTO tariffs VALUES(1,120);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,
                    tariff_id INTEGER,is_active INTEGER,end_date TEXT);
                INSERT INTO subscriptions VALUES(10,2,1,1,'2099-12-01'),
                    (11,3,1,1,'2000-01-01');
                ALTER TABLE referral_purchase_awards ADD COLUMN subscription_id INTEGER;
                UPDATE referral_purchase_awards SET subscription_id=10 WHERE payer_id=2;
            """)
        v=load_referrals(self.path,owner="1")
        self.assertEqual(v["totals"]["paid"],1)
        self.assertEqual(v["totals"]["historical"],2)
        self.assertEqual(v["totals"]["legacy"],2)
        self.assertEqual(v["totals"]["earned"],3)
        self.assertEqual([(c["paid"],c["historical"]) for c in v["rows"][0]["children"]],
                         [(True,True),(False,True)])

    def test_template_and_no_exposed_payment_identifiers(self):
        self.add_awards()
        v=load_referrals(self.path,owner="1")
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        html=env.get_template("referrals.html").render(request=SimpleNamespace(url=SimpleNamespace(path="/referrals")),**v)
        for label in ("Owner &lt;safe&gt;","Исторически платящий","Применение бонусов","01.12.2026 01:30","Требует"):
            if label=="Требует":
                self.assertIn("сверки",html)
            else:
                self.assertIn(label,html)
        self.assertNotIn("otherfriend",html)
        self.assertNotIn("request_id",html)
