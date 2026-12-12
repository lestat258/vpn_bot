import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import date
from io import BytesIO
from admin_date_range import date_range
from admin_excel import payment_report,user_report,full_report,workbook,analytics_report
from payment_admin_view import load_journal
from openpyxl import load_workbook

class ExcelAndPeriods(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY,telegram_id INTEGER,username TEXT,first_name TEXT,referrer_id INTEGER,balance REAL,is_blocked INTEGER,created_at TEXT);
            INSERT INTO users VALUES(1,9000000000000000001,'qa','=1+2',0,0,0,'2026-11-02');
            CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER,created_at TEXT);
            INSERT INTO tariffs VALUES(1,'Month',120,30,20,10,1,'2026-11-01');
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,xui_email TEXT,start_date TEXT,end_date TEXT,traffic_used_gb REAL,is_active INTEGER,auto_renew INTEGER,server_id INTEGER,managed_by_vpn4us INTEGER,xui_client_uid TEXT,sub_url TEXT);
            INSERT INTO subscriptions VALUES(1,9000000000000000001,1,'label','2026-11-02','2099-12-01',0,1,0,1,1,'SECRET-UUID','https://secret.invalid');
            CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT,telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT,created_at TEXT,origin TEXT);
            CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER,payment_state TEXT,vpn_state TEXT,tax_state TEXT,refund_state TEXT,subscription_id INTEGER,receipt_uuid TEXT,receipt_url TEXT);
            CREATE TABLE settings(key TEXT,value TEXT);
            INSERT INTO settings VALUES('admin_password','SECRET-PASSWORD');
            CREATE TABLE servers(id INTEGER,api_token TEXT);
            INSERT INTO servers VALUES(1,'SECRET-TOKEN');
            """)
            for i,(status,refund,when,origin,amount) in enumerate([
                ("paid","none","2026-11-01 00:00:00","native",120),
                ("paid","full_done","2026-11-15 01:00:00","native",120),
                ("paid","partial_review","2026-11-15 01:00:00","native",120),
                ("paid","full_review","2026-11-15 01:00:00","native",120),
                ("pending","none","2026-11-15 01:00:00","native",120),
                ("paid","none","2026-11-30 21:00:00","native",120),
                ("paid","none","2026-11-30 21:00:00","historical",120),
                ("paid","none","2026-11-15 01:00:00","native",0),
                ("canceled","none","2026-11-15 01:00:00","native",120),
            ],1):
                db.execute("INSERT INTO payments VALUES(?,?,?,?,?,?,?,?)",(i,str(i),9000000000000000001,1,amount,status,when,origin))
                db.execute("INSERT INTO payment_processing VALUES(?,0,'verified','done','skipped',?,1,NULL,NULL)",(str(i),refund))
    def test_analytics_report_and_customer_detail(self):
        from business_reports import detail_data,balance_history
        with sqlite3.connect(self.path) as db:
            db.executescript("""
              CREATE TABLE balance_operations(operation_id TEXT PRIMARY KEY,telegram_id INTEGER,kind TEXT,
                before_kopecks INTEGER,delta_kopecks INTEGER,after_kopecks INTEGER,created_at TEXT);
              INSERT INTO balance_operations VALUES('a',9000000000000000001,'admin_credit',0,200,200,'2026-11-02');
              UPDATE subscriptions SET is_active=0;
            """)
        before=self.path.read_bytes()
        book=load_workbook(BytesIO(analytics_report(self.path,"month",today=date(2026,12,1))))
        rows=dict(book["Повторные покупки"].values)
        self.assertEqual(rows["Платные заказы подписок"],2)
        self.assertEqual(rows["Средний чек, руб."],120)
        from business_reports import analytics_data,telegram_summary
        summary=telegram_summary(analytics_data(self.path,"month",today=date(2026,12,1)))
        self.assertIn("Средний чек подписки: 120,00 ₽",summary)
        self.assertIn("Повторных покупателей: 1",summary)
        self.assertEqual(rows["Повторные покупатели"],1)
        self.assertEqual(len(detail_data(self.path,"without_active_key")["rows"]),1)
        self.assertEqual(detail_data(self.path,"balance_mismatch")["rows"][0]["owner"],9000000000000000001)
        hist=balance_history(self.path,9000000000000000001)
        self.assertEqual(hist["operations"][0]["delta"],2)
        self.assertEqual(before,self.path.read_bytes())
        for sheet in book:
            for row in sheet.values:
                self.assertFalse(any("SECRET-" in str(v) or "secret.invalid" in str(v) for v in row))

    def test_period_comparison_export_matches_web_data(self):
        from business_reports import analytics_data
        from admin_number_format import register_number_filters
        from date_display import display_date
        from jinja2 import Environment,FileSystemLoader,select_autoescape
        before=self.path.read_bytes()
        data=analytics_data(self.path,"month",today=date(2026,12,2))
        comparison=data["comparison"]
        self.assertEqual(comparison["days"],1)
        book=load_workbook(BytesIO(analytics_report(self.path,"month",today=date(2026,12,2))))
        rows={r[0]:r[1:] for r in book["Динамика продаж"].values}
        self.assertEqual(rows["Начало МСК"][:2],("2026-12-01","2026-11-30"))
        for r in comparison["rows"]:
            expected=tuple(float(v) if v is not None else None for v in (r["current"],r["previous"],r["change"]))
            self.assertEqual(rows[r["label"]],expected)
        # Render the exact block in isolation; base navigation needs a web request.
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        env.filters["display_date"]=display_date
        source=Path("templates/analytics.html").read_text()
        block=source.split("{% if comparison is defined %}",1)[1].split("{% if retention is defined %}",1)[0]
        html=env.from_string("{% if comparison is defined %}"+block).render(comparison=comparison)
        self.assertIn("Динамика продаж",html)
        self.assertIn("Платные заказы подписок",html)
        self.assertIn("240,00",html)
        self.assertEqual(before,self.path.read_bytes())

    def test_calendar(self):
        today=date(2026,12,1)
        for period,bounds in [("week",("2026-11-30","2026-12-06")),("month",("2026-12-01","2026-12-31")),("quarter",("2026-10-01","2026-12-31")),("year",("2026-01-01","2026-12-31"))]:
            self.assertEqual(date_range(period,today=today)[2:],bounds)
        self.assertEqual(date_range("archive","2024-02")[2:],("2024-02-01","2024-02-29"))
        with self.assertRaises(ValueError):date_range("custom",start="2026-12-02",end="2026-12-01")
    def test_no_refund_range(self):
        params=dict(selected="no_refund",period="custom",start="2026-11-01",end="2026-11-30")
        data=load_journal(self.path,**params)
        self.assertEqual([r["id"] for r in data["payments"]],[7,1])
        self.assertEqual(data["stats"]["gross"],240)
        self.assertIn("period=custom",data["next_query"])
        book=load_workbook(BytesIO(payment_report(self.path,**params)))
        self.assertEqual(book["Оплаты"].max_row,3)
        self.assertEqual(book["Оплаты"]["F2"].value,120)
        self.assertEqual(book["Оплаты"]["C2"].value,"9000000000000000001")
        self.assertEqual(book["Оплаты"]["D2"].data_type,"s")
        self.assertEqual(book["Оплаты"]["D2"].value,"=1+2")
    def test_export_all_not_current_page(self):
        with sqlite3.connect(self.path) as db:
            db.executemany("INSERT INTO payments VALUES(?,?,9000000000000000001,1,120,'paid','2026-11-02','historical')",[(i,str(i)) for i in range(10,80)])
        self.assertEqual(load_journal(self.path)["count"],79)
        self.assertEqual(load_workbook(BytesIO(payment_report(self.path)))["Оплаты"].max_row,80)
        book=load_workbook(BytesIO(user_report(self.path,query="qa")))
        self.assertEqual(book["Пользователи"].max_row,2)
        self.assertEqual(book["Подписки"].max_row,2)
        self.assertEqual(book["Пользователи"]["G2"].value,0)
        self.assertEqual(book["Пользователи"]["H2"].value,"0")
    def test_full_no_secrets(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
              CREATE TABLE referral_purchase_awards(payment_id TEXT,payer_id INTEGER,recipient_id INTEGER,subscription_id INTEGER,duration_days INTEGER,level_name TEXT,rate_percent INTEGER,centidays INTEGER,credited_centidays INTEGER,action TEXT,created_at TEXT);
              INSERT INTO referral_purchase_awards VALUES('1',2,3,1,30,'Level',15,450,500,'new_key','2026-11-01');
            """)
        book=load_workbook(BytesIO(full_report(self.path)))
        self.assertEqual(book["Реферальные начисления"]["H2"].value,5)
        self.assertIn("Оплаты",book.sheetnames)
        self.assertIn("Подписки",book.sheetnames)
        for sheet in book:
            for row in sheet.values:
                self.assertFalse(any("SECRET-" in str(v) or "secret.invalid" in str(v) for v in row))
        self.assertEqual(book["Пользователи"]["B2"].value,"9000000000000000001")
        self.assertEqual(book["Оплаты"].max_row,10)
