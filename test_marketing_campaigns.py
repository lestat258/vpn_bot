"""Isolated draft and source tests; no actual payments or Telegram."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
from jinja2 import Environment,FileSystemLoader,select_autoescape
from fastapi.responses import PlainTextResponse,RedirectResponse
from admin_broadcast import Previews
from test_renewal_checkout import load_functions
from marketing_campaigns import create,add_source,overview,terms,AUDIENCES,SOURCES

class CampaignTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.db) as db:
            db.executescript("""
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,is_active INTEGER);
                INSERT INTO tariffs VALUES(1,'Месяц',120,30,1),(2,'Пробный',0,3,1),(3,'Архив',120,30,0);
                CREATE TABLE payments(id INTEGER PRIMARY KEY);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY);
            """)
        self.fields=dict(title="Месяц в подарок",description="Новый год",start="2026-12-01",
                         end="2026-12-31",tariff_id="1",bonus_days="30",audience="all",max_uses="")
    def draft(self,**changes):
        return create(self.db,**(self.fields|changes))
    def test_read_only_and_snapshot(self):
        tariffs,campaigns=overview(self.db)
        self.assertEqual([x["id"] for x in tariffs],[1])
        self.assertEqual(campaigns,[])
        with sqlite3.connect(self.db) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='marketing_campaigns'").fetchone())
        ident=self.draft()
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE tariffs SET price_rub=200 WHERE id=1")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM payments").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0],0)
        c=overview(self.db)[1][0]
        self.assertEqual((c["id"],c["state"],c["paid_days"],c["bonus_days"],c["price_kopecks"]),
                         (ident,"draft",30,30,12000))
        self.assertEqual((c["start_display"],c["end_display"]),("01.12.2026","31.12.2026"))
        self.assertEqual(terms("2026-12-01","2026-12-31"),
                        ("2026-11-30T21:00:00+00:00","2026-12-31T21:00:00+00:00"))
    def test_invalid_terms_fail_closed(self):
        for fields in ({"tariff_id":"2"},{"tariff_id":"3"},{"bonus_days":"0"},{"bonus_days":"1.5"},
                       {"max_uses":"0"},{"audience":"all OR 1=1"},{"end":"2026-11-30"},
                       {"start":"2026-02-30"},{"title":" "},{"title":"two\nlines"}):
            with self.assertRaises(ValueError,msg=str(fields)):
                self.draft(**fields)
        self.assertEqual(overview(self.db)[1],[])
    def test_unique_sources_and_no_active_creation(self):
        ident=self.draft()
        a=add_source(self.db,ident,"story","Истории")
        b=add_source(self.db,ident,"post","Пост")
        self.assertRegex(a,r"^m_[a-f0-9]{24}$")
        self.assertNotEqual(a,b)
        with self.assertRaises(ValueError):
            add_source(self.db,ident,"story","Истории")
        with self.assertRaises(ValueError):
            add_source(self.db,999,"story","Истории")
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE marketing_campaigns SET state='active' WHERE id=?",(ident,))
        with self.assertRaises(ValueError):
            add_source(self.db,ident,"story","Другой")
    def test_template_escapes_and_labels_drafts(self):
        ident=self.draft(title="<script>bad</script>")
        code=add_source(self.db,ident,"story","История")
        tariffs,campaigns=overview(self.db)
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        from admin_number_format import register_number_filters
        register_number_filters(env)
        html=env.get_template("campaigns.html").render(request=SimpleNamespace(url=SimpleNamespace(path="/campaigns"),query_params={}),
            tariffs=tariffs,campaigns=campaigns,audiences=AUDIENCES,sources=SOURCES,csrf="secret",error=None,form={})
        self.assertIn("&lt;script&gt;bad&lt;/script&gt;",html)
        self.assertIn("Черновик",html)
        self.assertIn("120,00 ₽",html)
        self.assertIn("не активирован",html)
        self.assertIn(code,html)
        self.assertNotIn("/campaigns/activate",html)

class CampaignRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth_csrf_and_create_draft(self):
        auth=Mock(return_value=False)
        create_mock=Mock(return_value=4)
        csrf=Previews()
        req=SimpleNamespace(cookies={"session_id":"abc"},form=AsyncMock(return_value={}))
        env=load_functions("admin_modules/campaigns.py",{"create_campaign"},
            dict(Request=object,check_auth=auth,RedirectResponse=RedirectResponse,PlainTextResponse=PlainTextResponse,
                 csrf=csrf,create=create_mock,DB_PATH="test.db",log_admin_action=Mock(),page=Mock()))
        response=await env["create_campaign"](req)
        self.assertEqual(response.status_code,303)
        req.form.assert_not_awaited()
        auth.return_value=True
        response=await env["create_campaign"](req)
        self.assertEqual(response.status_code,403)
        create_mock.assert_not_called()
        req.form.return_value={"csrf":csrf.csrf("abc"),"title":"Черновик"}
        response=await env["create_campaign"](req)
        self.assertEqual(response.status_code,303)
        create_mock.assert_called_once()
