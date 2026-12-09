import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from dashboard_metrics import dashboard_data, local_metrics, cpu_percent, probe_panel, token_clear


class DashboardTests(unittest.TestCase):
    def test_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"data.db"
            with sqlite3.connect(path) as db:
                db.executescript("""
                CREATE TABLE users(created_at TEXT);
                INSERT INTO users VALUES ('2026-11-25 22:00:00');
                CREATE TABLE subscriptions(tariff_id INT,is_active INT,end_date TEXT);
                INSERT INTO subscriptions VALUES(1,1,'2026-12-01'),(1,1,'2026-11-01');
                CREATE TABLE tariffs(id INT,name TEXT);
                INSERT INTO tariffs VALUES(1,'Test');
                CREATE TABLE servers(is_active INT);
                INSERT INTO servers VALUES(1),(0);
                CREATE TABLE payments(id INT,payment_id TEXT,status TEXT,amount_rub REAL,created_at TEXT);
                INSERT INTO payments VALUES(7,'old','paid',5,'2026-11-25 22:00:00'),
                    (8,'new','paid',2,'2026-11-26 13:00:00'),
                    (9,'free','paid',0,'2026-11-26 13:00:00'),
                    (10,'pending','pending',3,'2026-11-26 13:00:00');
                CREATE TABLE payment_processing(payment_id TEXT,is_legacy INT,refund_state TEXT,created_at TEXT);
                INSERT INTO payment_processing(payment_id,is_legacy,refund_state) VALUES('old',1,'full_done'),('new',0,'full_done');
                """)
            now=datetime(2026,11,26,15,tzinfo=timezone.utc)
            out=dashboard_data(path,now)
            self.assertEqual(out["payments_count"],0)
            self.assertEqual(out["active_subs"],1)
            self.assertEqual(out["enabled_servers"],1)
            self.assertEqual(out["servers_count"],2)
            self.assertEqual(out["new_users_today"],1)

    def test_cpu(self):
        self.assertEqual(cpu_percent((100,50),(200,75)),75)
        self.assertIsNone(cpu_percent((100,50),(100,50)))

    def test_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            (p/"meminfo").write_text("MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n")
            (p/"uptime").write_text("90061.0 0")
            with patch("dashboard_metrics.cpu_ticks",side_effect=[(100,50),(200,75)]):
                data=local_metrics(p,tmp)
            self.assertIn("75.0%",data["cpu"])
            self.assertEqual(data["memory"],"0.50 / 1.00 ГиБ (50%)")
            self.assertEqual(data["uptime"],"1 д. 1 ч. 1 мин.")
            self.assertNotEqual(data["disk"],"Нет данных")
            self.assertEqual(data["percent"]["cpu"],75.0)
            self.assertEqual(data["percent"]["memory"],50.0)
            self.assertTrue(0 <= data["percent"]["disk"] <= 100)
            self.assertRegex(data["sampled_at"],r"^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2} МСК$")

    def test_missing_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"missing"
            data=local_metrics(path,path)
            self.assertEqual(data["percent"],{"cpu":None,"memory":None,"disk":None})
            self.assertEqual(data["uptime"],"Нет данных")

    def test_dashboard_template(self):
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from types import SimpleNamespace
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        from date_display import display_date
        env.filters["display_date"]=display_date
        from admin_number_format import register_number_filters
        register_number_filters(env)
        html=env.get_template("dashboard.html").render(
            request=SimpleNamespace(url=SimpleNamespace(path="/dashboard")),
            metrics={"cpu":"90%","memory":"75%","disk":"Нет данных","uptime":"1 д.",
                     "percent":{"cpu":90,"memory":75,"disk":None},"sampled_at":"TEST MSK"},
            finance=[],payments_daily=[{"date":"2026-11-26","count":2,"height":100}],
            top_tariffs=[{"name":str(n),"count":n} for n in (1,2,5,11,21,22)])
        self.assertIn('data-level="danger"',html)
        self.assertIn('data-level="warning"',html)
        self.assertIn('data-level="unknown"',html)
        self.assertIn('href="/analytics"',html)
        self.assertIn('Замер: TEST MSK',html)

    def test_token(self):
        import base64
        from cryptography.fernet import Fernet
        k=Fernet.generate_key()
        stored=base64.urlsafe_b64encode(Fernet(k).encrypt(b"abc")).decode()
        self.assertEqual(token_clear(stored,base64.urlsafe_b64encode(k).decode()),"abc")
        with self.assertRaises(Exception):
            token_clear(stored,None)


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe(self):
        import httpx
        async def handler(request):
            self.assertEqual(request.headers["authorization"],"Bearer abc")
            return httpx.Response(200,json={"success":True,"obj":[]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=False) as client:
            self.assertEqual(await probe_panel(client,{"url":"https://example.org/panel","api_token":"abc"},None),"API доступен")
            self.assertEqual(await probe_panel(client,{"url":"http://example.org","api_token":"abc"},None),"Не проверен")

    async def test_redirect_not_success(self):
        import httpx
        async def handler(request):
            return httpx.Response(302,headers={"location":"https://other.example"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=False) as client:
            self.assertEqual(await probe_panel(client,{"url":"https://example.org","api_token":"abc"},None),"Не подтверждён")


    async def test_literal_loopback_http_and_external_https_only(self):
        from dashboard_metrics import panel_url_allowed,probe_panel_metrics,probe_linked_nodes
        import httpx
        for url in ("http://127.0.0.1:18253/test","http://[::1]:18253/test","https://example.org/panel"):
            self.assertTrue(panel_url_allowed(url),url)
        for url in ("http://localhost:18253/test","http://127.0.0.1.evil.example",
                    "http://127.0.0.1@evil.example","http://127.1:18253",
                    "http://2130706433:18253","http://0.0.0.0:18253",
                    "http://127.0.0.1:18253/a?x=y","http://127.0.0.1:18253/a#x",
                    "http://127.0.0.1:18253\\@evil.example","http://192.168.1.1",
                    "https://user@example.org","http://127.0.0.1:99999"," http://127.0.0.1"):
            self.assertFalse(panel_url_allowed(url),url)
        calls=[]
        async def handler(request):
            calls.append(request)
            self.assertEqual(request.url.host,"127.0.0.1")
            self.assertEqual(request.headers["Authorization"],"Bearer abc")
            if request.url.path.endswith("/server/status"):
                return httpx.Response(200,json={"success":True,"obj":{"cpu":12,"mem":{"current":25,"total":100},"disk":{"current":1,"total":4}}})
            return httpx.Response(200,json={"success":True,"obj":[]})
        row={"url":"http://127.0.0.1:18253/custom","api_token":"abc"}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=False,trust_env=False) as client:
            self.assertEqual(await probe_panel(client,row,None),"API доступен")
            self.assertEqual(await probe_panel_metrics(client,row,None),{"cpu":12,"memory":25,"disk":25})
            self.assertEqual(await probe_linked_nodes(client,row,None),[])
            self.assertEqual(len(calls),3)
            row["url"]="http://127.0.0.1.evil.example"
            self.assertEqual(await probe_panel(client,row,None),"Не проверен")
            self.assertIsNone(await probe_linked_nodes(client,row,None))
            self.assertIsNone((await probe_panel_metrics(client,row,None))["cpu"])
            self.assertEqual(len(calls),3)


    async def test_shared_transport_rejects_bad_envelopes_and_oversize(self):
        import httpx
        from dashboard_metrics import fetch_panel_object,probe_panel_metrics,probe_linked_nodes
        row={"url":"https://example.org","api_token":"abc"}
        responses=[
            httpx.Response(200,json={"success":False,"obj":[]}),
            httpx.Response(200,content=b"not json"),
            httpx.Response(200,json={"success":True,"obj":[{"id":"invalid"}]}),
            httpx.Response(200,content=b"x"*129),
            httpx.Response(200,json={"success":True,"obj":{"cpu":10**500}}),
        ]
        async def handler(request):
            return responses.pop(0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                     follow_redirects=False,trust_env=False) as client:
            self.assertEqual(await probe_panel(client,row,None),"Не подтверждён")
            self.assertEqual(await probe_panel(client,row,None),"Не подтверждён")
            self.assertIsNone(await probe_linked_nodes(client,row,None))
            diagnostics={}
            self.assertIsNone(await fetch_panel_object(client,row,None,"GET","inbounds/list",
                                                       max_bytes=128,diagnostics=diagnostics))
            self.assertEqual(diagnostics["inbounds/list"],"Ответ API слишком большой")
            self.assertEqual(await probe_panel_metrics(client,row,None),dict.fromkeys(("cpu","memory","disk")))
