import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from payment_admin_view import load_journal, safe_receipt_link

class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT,created_at TEXT);
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,first_name TEXT);
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,payment_state TEXT,vpn_state TEXT,tax_state TEXT,refund_state TEXT,subscription_id INTEGER,receipt_uuid TEXT,receipt_url TEXT);
                INSERT INTO users VALUES (1,'<script>alert(1)</script>');
                INSERT INTO tariffs VALUES (1,'Test');
                INSERT INTO payments VALUES
                  (1,'old',1,1,1,'paid','2026-11-25 12:00:00'),
                  (8,'pending',1,1,1,'pending','2026-11-26 12:31:00'),
                  (9,'refund',1,1,1,'paid','2026-11-26 12:33:00'),
                  (10,'canceled',2,1,1,'canceled','2026-11-26 12:34:00'),
                  (11,'review',1,1,120,'paid','2026-11-26 12:35:00'),
                  (12,'trial:1',1,1,0,'paid','2026-11-26 12:36:00');
                ALTER TABLE payments ADD COLUMN origin TEXT DEFAULT 'native';
                UPDATE payments SET origin='historical' WHERE payment_id='old';
                INSERT INTO payment_processing VALUES
                  ('refund','verified','done','canceled','full_done',3,'receipt1','https://lknpd.nalog.ru/api/v1/receipt/123456789012/receipt1/print'),
                  ('review','verified','done','needs_review','none',4,NULL,NULL),
                  ('canceled','canceled','not_started','skipped','none',NULL,NULL,NULL);
            """)

    def test_all_rows_and_stats(self):
        data=load_journal(self.path)
        self.assertEqual([p["id"] for p in data["payments"]],[12,11,10,9,8,1])
        self.assertEqual(data["stats"],{"total":6,"gross":122.0,"completed_refunds":1.0,"pending":1,"canceled":1,"review":1})
        self.assertEqual(data["payments"][2]["customer"],None)
        self.assertEqual(data["paid_without_refunds"],121.0)

    def test_order_name_is_frozen_and_foreign_terms_are_not_used(self):
        from order_terms import ensure_schema
        with sqlite3.connect(self.path) as db:
            ensure_schema(db)
            db.execute("UPDATE tariffs SET name='New name'")
            db.executemany("INSERT INTO checkout_terms VALUES(?,?,?,?,?,?,?,?)",[
                ("a","review",1,1,"Original paid name",30,0,10),
                ("b","refund",2,1,"Wrong owner",30,0,10),
                ("c","pending",1,99,"Wrong tariff",30,0,10)])
        rows={r["id"]:r for r in load_journal(self.path)["payments"]}
        self.assertEqual(rows[11]["tariff"],"Original paid name")
        self.assertEqual(rows[9]["tariff"],"New name")
        self.assertEqual(rows[8]["tariff"],"New name")
        self.assertEqual(len(rows),6)

    def test_operation_labels_and_owned_key_names(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE purchase_admin_outbox(payment_id TEXT PRIMARY KEY,owner INTEGER,tariff_id INTEGER,subscription_id INTEGER,action TEXT);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,xui_email TEXT);
                INSERT INTO purchase_admin_outbox VALUES('refund',1,1,3,'new_key'),('review',1,1,4,'renew');
                INSERT INTO subscriptions VALUES(3,1,'user_key-three'),(4,2,'other-owner');
            """)
        rows={p["id"]:p for p in load_journal(self.path)["payments"]}
        self.assertEqual((rows[9]["operation_label"],rows[9]["key_name"]),("Покупка","user_key-three"))
        self.assertEqual((rows[11]["operation_label"],rows[11]["key_name"]),("Продление",None))
        for needle in ("key-three","user_key-three"):
            self.assertEqual([p["id"] for p in load_journal(self.path,query=needle)["payments"]],[9])
        self.assertEqual(rows[1]["operation_label"],"Тип не указан")
        self.assertEqual(rows[12]["operation_label"],"Пробный доступ")

    def test_filters(self):
        for key,ids in {"new":[11,10,9,8],"historical":[1],"trial":[12],"review":[11],"refund":[9],
                        "paid":[11,9,1],"canceled":[10],"pending":[8]}.items():
            self.assertEqual([p["id"] for p in load_journal(self.path,key)["payments"]],ids)
        self.assertEqual(load_journal(self.path,"' OR 1=1 --")["selected"],"all")

    def test_trial_is_a_free_issue_outside_yookassa(self):
        item, = load_journal(self.path, "trial")["payments"]
        self.assertEqual(item["payment_display"]["label"], "Бесплатно")
        self.assertEqual(item["vpn_display"]["label"], "Выдан")
        self.assertEqual(item["provider_display"]["label"], "Не применяется")
        self.assertEqual(item["tax_display"]["label"], "Не применяется")
        self.assertEqual(item["display_date"], "26.11.2026 15:36:00 МСК")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE payments SET payment_id='other-free' WHERE id=12")
        self.assertEqual(load_journal(self.path, "trial")["count"], 0)

    def test_filter_month_and_search_preserve_historical_dates(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE users SET first_name='Александр' WHERE telegram_id=1")
            db.execute("UPDATE payments SET created_at='2026-11-30 22:00:00' WHERE id IN (1,9)")
        returned = load_journal(self.path, "returned", month="2026-12", query="АЛЕКСАНДР")
        self.assertEqual([p["id"] for p in returned["payments"]], [9])
        self.assertIn("month=2026-12", returned["next_query"])
        self.assertEqual(load_journal(self.path, "returned", month="2026-11")["count"], 0)
        self.assertEqual(load_journal(self.path, "historical", month="2026-11", query="#1")["count"], 1)
        self.assertEqual(load_journal(self.path, month="2026-13")["month"], "")

    def test_partial_search_matches_order_buyer_provider_id_and_username(self):
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE users ADD COLUMN username TEXT")
            db.execute("UPDATE users SET username='PartialUser',telegram_id=835903009 WHERE telegram_id=1")
            db.execute("UPDATE payments SET telegram_id=835903009 WHERE id=9")
            db.execute("INSERT INTO payments VALUES (983009,'gateway-abc-def',835903009,1,1,'paid','2026-11-26 12:00:00','native')")
        for query in ("3009","@tialUSER","abc-def"):
            rows=load_journal(self.path,query=query)["payments"]
            self.assertIn(983009,[p["id"] for p in rows])
        self.assertEqual([p["id"] for p in load_journal(self.path,"returned",query="3009")["payments"]],[9])
        self.assertEqual(load_journal(self.path,query="30%9")["count"],0)
        self.assertEqual(load_journal(self.path,query="30_9")["count"],0)

    def test_summary_follows_combined_filters_and_empty_results(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE users SET first_name='Александр' WHERE telegram_id=1")
            db.execute("UPDATE payments SET created_at='2026-11-30 22:00:00' WHERE id IN (1,9)")
        stats = load_journal(self.path, "returned", month="2026-12", query="АЛЕКСАНДР")["stats"]
        self.assertEqual(stats, {"total":1,"gross":1.0,"completed_refunds":1.0,
                                 "pending":0,"canceled":0,"review":0})
        stats = load_journal(self.path, month="2026-11")["stats"]
        self.assertEqual(stats, {"total":5,"gross":121.0,"completed_refunds":0.0,
                                 "pending":1,"canceled":1,"review":1})
        stats = load_journal(self.path, "pending", query="#8")["stats"]
        self.assertEqual(stats, {"total":1,"gross":0.0,"completed_refunds":0.0,
                                 "pending":1,"canceled":0,"review":0})
        stats = load_journal(self.path, query="no-such-customer")["stats"]
        self.assertEqual(stats, dict.fromkeys(("total","gross","completed_refunds","pending","canceled","review"), 0))

    def test_summary_ignores_pagination(self):
        with sqlite3.connect(self.path) as db:
            db.executemany("INSERT INTO payments(id,payment_id,telegram_id,tariff_id,amount_rub,status,created_at) VALUES (?, ?,1,1,1,'pending','2026-11-26 12:40:00')",[(i,str(i)) for i in range(20,125)])
        first = load_journal(self.path, "pending", page=1)
        last = load_journal(self.path, "pending", page=3)
        self.assertEqual(first["stats"], last["stats"])
        self.assertEqual(first["stats"]["total"], 106)
        self.assertEqual(first["stats"]["pending"], 106)
        self.assertEqual(len(last["payments"]), 6)

    def test_pagination(self):
        with sqlite3.connect(self.path) as db:
            db.executemany("INSERT INTO payments(id,payment_id,telegram_id,tariff_id,amount_rub,status,created_at) VALUES (?, ?,1,1,1,'pending','2026-11-26 12:40:00')",[(i,str(i)) for i in range(20,125)])
        d=load_journal(self.path,page=2)
        self.assertEqual(d["pages"],3)
        self.assertEqual(len(d["payments"]),50)
        self.assertEqual(load_journal(self.path,page=999)["page"],3)
        self.assertEqual(load_journal(self.path,page="wrong")["page"],1)

    def test_paid_total_excludes_all_recorded_refunds_without_hiding_history(self):
        for state in ("partial_review","full_review","full_queued","full_processing","full_done"):
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE payment_processing SET refund_state=? WHERE payment_id='review'",(state,))
            for selected in ("all","paid","no_refund"):
                data=load_journal(self.path,selected,period="all")
                self.assertEqual(data["paid_without_refunds"],1)
                if selected=="all":
                    self.assertEqual(data["count"],6)
                    self.assertEqual(data["stats"]["completed_refunds"],121 if state=="full_done" else 1)
            refunds=load_journal(self.path,"refund",period="all")
            self.assertEqual(refunds["paid_without_refunds"],0)
            self.assertEqual(refunds["count"],2)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET refund_state='none' WHERE payment_id='review'")
        data=load_journal(self.path,"all",period="all")
        self.assertEqual(data["paid_without_refunds"],121)
        self.assertEqual(data["stats"]["completed_refunds"],1)
        self.assertEqual(load_journal(self.path,query="not-found")["paid_without_refunds"],0)

    def test_sections_exclude_other_states_even_with_wrong_filter(self):
        for section, ids in {"payments":[11,1],"invoices":[10,8],"refunds":[9]}.items():
            for selected in ("all","trial","bad"):
                data=load_journal(self.path,selected,section=section)
                self.assertEqual([p["id"] for p in data["payments"]],ids)
                self.assertEqual(data["count"],len(ids))
                self.assertIn("section="+section,data["export_query"])
                self.assertEqual([p["id"] for p in load_journal(self.path,section=section,all_rows=True)["payments"]],ids)
        self.assertEqual(load_journal(self.path,section="payments")["paid_without_refunds"],121)
        self.assertEqual(load_journal(self.path,section="refunds")["stats"]["completed_refunds"],1)
        self.assertEqual(load_journal(self.path,"trial")["count"],1)
        with self.assertRaises(ValueError):
            load_journal(self.path,section="invalid")

    def test_verified_pending_and_partial_refund_are_not_unpaid(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payment_processing VALUES ('pending','verified','needs_review','queued','none',NULL,NULL,NULL)")
            db.execute("UPDATE payment_processing SET refund_state='partial_review' WHERE payment_id='review'")
        data=load_journal(self.path,section="payments")
        self.assertEqual([p["id"] for p in data["payments"]],[8,1])
        self.assertEqual(data["section_stats"]["confirmed_pending"],1)
        self.assertEqual(data["paid_without_refunds"],1)
        self.assertEqual(load_journal(self.path,section="invoices")["count"],1)
        refunds=load_journal(self.path,section="refunds")
        self.assertEqual([p["id"] for p in refunds["payments"]],[11,9])
        self.assertEqual(refunds["section_stats"]["partial"],1)
        self.assertEqual(refunds["stats"]["completed_refunds"],1)

    def test_section_templates_preserve_actions_and_filter_paths(self):
        from types import SimpleNamespace
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from admin_number_format import register_number_filters
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        for section,path,title in (("payments","/payments","Оплаты"),("invoices","/invoices","Неоплаченные счета"),("refunds","/refunds","Возвраты")):
            data=load_journal(self.path,section=section)
            html=env.get_template("payments.html").render(**data,request=SimpleNamespace(url=SimpleNamespace(path=path),query_params={}),csrf="token",payment_mode="live")
            self.assertIn(title+"</h1>",html)
            self.assertIn('action="'+path+'" class="payment-filter"',html)
            self.assertIn('name="section" value="'+section+'"',html)
            self.assertIn('/export/payments?section='+section,html)
            self.assertIn('href="/payments/history"',html)
            self.assertIn('name="csrf" value="token"',html)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;',html)
            self.assertNotIn('<script>alert(1)</script>',html)

    def test_links_allowlist(self):
        good="https://lknpd.nalog.ru/api/v1/receipt/123456789012/receipt1/print"
        self.assertEqual(safe_receipt_link(good,"receipt1"),good)
        for bad in ("javascript:alert(1)",good+"?x=1",good.replace("nalog.ru","nalog.ru.evil.invalid"),good.replace("receipt1","other")):
            self.assertIsNone(safe_receipt_link(bad,"receipt1"))
        refund=load_journal(self.path,"refund")["payments"][0]
        self.assertEqual(refund["receipt_link"],good)
        self.assertNotIn("receipt_uuid",refund)

    def test_read_only(self):
        before=self.path.read_bytes()
        load_journal(self.path)
        self.assertEqual(before,self.path.read_bytes())


class JournalPagePeriodTests(unittest.IsolatedAsyncioTestCase):
    setUp=JournalTests.setUp

    async def test_default_current_month_and_explicit_all_time(self):
        import asyncio
        from datetime import date
        from types import SimpleNamespace
        from urllib.parse import parse_qs
        from unittest.mock import patch
        from admin_date_range import date_range
        from test_renewal_checkout import load_functions
        # This extracted-handler test supplies its own framework doubles.
        # The lightweight smoke runner intentionally has no FastAPI installed.
        class HTTPException(Exception):
            def __init__(self, status_code, detail=None, headers=None):
                super().__init__(detail)
                self.status_code, self.detail, self.headers = status_code, detail, headers

        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payments SET created_at='2026-11-30 21:00:00' WHERE id=11")
            db.execute("UPDATE payments SET created_at='2026-11-30 20:59:59' WHERE id=9")
            db.execute("UPDATE payments SET created_at='2026-12-03 12:00:00' WHERE id=8")
        env=load_functions("admin_modules/payments.py",{"render_journal","payments_page"},dict(
            Request=object,HTMLResponse=object,HTTPException=HTTPException,asyncio=asyncio,
            load_journal=load_journal,DB=self.path,mode=lambda:"test",csrf_token=lambda request:"csrf",
            check_auth=lambda request:True,
            templates=SimpleNamespace(TemplateResponse=lambda name,context:SimpleNamespace(context=context,headers={}))
        ))
        async def open_page(path="/payments/history",**query):
            request=SimpleNamespace(query_params=query,url=SimpleNamespace(path=path))
            return (await env["payments_page"](request)).context

        def fixed_range(*args,**kwargs):
            return date_range(*args,**kwargs,today=date(2026,12,3))

        with patch("payment_admin_view.date_range",side_effect=fixed_range):
            data=await open_page()
            self.assertEqual(data["period"],"month")
            self.assertEqual((data["start"],data["end"]),("2026-12-01","2026-12-31"))
            self.assertEqual([p["id"] for p in data["payments"]],[11,8])
            self.assertEqual(data["stats"]["total"],2)
            self.assertEqual(data["stats"]["gross"],120)
            self.assertEqual(data["stats"]["pending"],1)
            self.assertEqual(data["stats"]["completed_refunds"],0)
            for key in ("export_query","next_query","previous_query"):
                self.assertEqual(parse_qs(data[key])["period"],["month"])
            paid=await open_page(filter="paid")
            self.assertEqual([p["id"] for p in paid["payments"]],[11])
            self.assertEqual(paid["stats"]["gross"],120)
            all_time=await open_page(period="all")
            self.assertEqual(all_time["stats"]["total"],6)
            self.assertEqual(all_time["stats"]["gross"],122)
            self.assertEqual(all_time["paid_without_refunds"],121)
            self.assertEqual(all_time["stats"]["completed_refunds"],1)
            self.assertEqual(all_time["period"],"all")
            archive=await open_page(month="2026-11")
            self.assertEqual(archive["period"],"archive")
            self.assertEqual(archive["stats"]["total"],4)
            self.assertEqual(archive["stats"]["gross"],2)
            custom=await open_page(period="custom",start="2026-12-03",end="2026-12-03")
            self.assertEqual([p["id"] for p in custom["payments"]],[8])
        with patch("payment_admin_view.date_range",side_effect=fixed_range):
            for path,ids in (("/payments",[11,1]),("/invoices",[10,8]),("/refunds",[9])):
                data=await open_page(path,period="all")
                self.assertEqual([p["id"] for p in data["payments"]],ids)
                self.assertEqual(data["page_path"],path)
        # Preserve the data-layer default for full exports.
        self.assertEqual(load_journal(self.path,all_rows=True)["stats"]["total"],6)
