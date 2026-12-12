import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
from route_canary import collect,configuration,request
from route_quality import record,report


ENV={"VPN4US_CANARY_URL":"https://example.invalid/health",
     "VPN4US_CANARY_ROUTES":'[{"name":"DE","port":18081,"max_ms":500},{"name":"NL","port":18082}]'}


class RouteQualityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path):
            pass

    async def observe(self,now,reference,route_a,route_b,env=ENV):
        async def probe(url,port=None):
            value={None:reference,18081:route_a,18082:route_b}[port]
            if isinstance(value,Exception):
                raise value
            return value
        batch=await collect(env=env,probe=probe)
        record(self.path,batch,now=now)
        return batch

    async def test_success_and_slow_are_separate_from_failures(self):
        await self.observe(6000,("ok",20),("ok",800),("failed",None))
        await self.observe(6060,("failed",None),("ok",900),("failed",None))
        await self.observe(6120,("ok",20),("ok",100),("ok",0))
        data=report(self.path,now=6120)
        a,b=data["routes"]
        self.assertEqual((a["hour"]["ok"],a["hour"]["slow"],a["hour"]["slow_unknown"]),(3,1,1))
        self.assertEqual((a["hour"]["median_ms"],a["hour"]["p95_ms"]),(800,900))
        self.assertEqual(a["hour"]["success"],100)
        self.assertEqual((b["hour"]["ok"],b["hour"]["failed"],b["hour"]["unknown"]),(1,1,1))
        self.assertEqual(b["hour"]["success"],50)
        self.assertEqual(b["hour"]["missing"],57)
        self.assertEqual(b["hour"]["reference_unknown"],1)
        self.assertEqual(b["current"]["elapsed_ms"],0)
        self.assertNotIn("example.invalid",str(data))
        self.assertNotIn("18081",str(data))

    async def test_disabled_invalid_stale_and_read_only(self):
        self.assertEqual(report(self.path,now=6000)["configuration"],"unobserved")
        await self.observe(6000,("ok",20),("ok",20),("ok",20))
        before=self.path.read_bytes()
        result=report(self.path,now=6200)
        self.assertFalse(result["fresh"])
        self.assertIsNone(result["routes"][0]["current"])
        self.assertIsNone(result["reference"])
        self.assertEqual(before,self.path.read_bytes())
        await self.observe(6200,("ok",20),("ok",20),("ok",20),env={})
        self.assertEqual(report(self.path,now=6200)["configuration"],"disabled")
        self.assertEqual(report(self.path,now=6200)["routes"],[])
        record(self.path,dict(configuration="invalid",routes=[],reference=None),now=6260)
        self.assertEqual(report(self.path,now=6260)["configuration"],"invalid")

    async def test_minute_dedup_profile_change_and_retention(self):
        await self.observe(6000,("ok",20),("ok",20),("ok",20))
        await self.observe(6001,("ok",20),("failed",None),("ok",20))
        self.assertEqual(report(self.path,now=6001)["routes"][0]["hour"]["ok"],1)
        env=dict(ENV,VPN4US_CANARY_ROUTES='[{"name":"DE","port":18081,"max_ms":500,"profile":"r2"}]')
        await self.observe(6060,("ok",20),("ok",30),("ok",20),env=env)
        self.assertEqual(report(self.path,now=6060)["routes"][0]["hour"]["observed"],1)
        self.assertEqual(report(self.path,now=6060)["routes"][0]["hour"]["median_ms"],30)
        await self.observe(6000+8*86400,("ok",20),("ok",40),("ok",20),env=env)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM route_quality_samples").fetchone()[0],1)

    async def test_probe_exception_does_not_hide_other_routes(self):
        batch=await self.observe(6000,("ok",20),RuntimeError("secret"),("ok",30))
        self.assertEqual([r["state"] for r in batch["routes"]],["unknown","ok"])
        self.assertNotIn("secret",str(batch))
        self.assertEqual(report(self.path,now=6000)["routes"][0]["hour"]["unknown"],1)

    async def test_request_uses_socks_dns_tls_and_no_direct_fallback(self):
        from types import SimpleNamespace
        proc=SimpleNamespace(returncode=0,communicate=AsyncMock(return_value=(b"204 0.125",None)))
        with patch("route_canary.asyncio.create_subprocess_exec",new_callable=AsyncMock,return_value=proc) as call:
            self.assertEqual(await request("https://example.invalid/health",18081),("ok",125))
        args=call.await_args.args
        self.assertEqual(args[args.index("--proxy")+1],"socks5h://127.0.0.1:18081")
        self.assertEqual(args[args.index("--noproxy")+1],"")
        self.assertIn("--disable",args)
        self.assertNotIn("--insecure",args)
        self.assertNotIn("--location",args)
        self.assertEqual(call.await_args.kwargs["env"],{"PATH":"/usr/bin:/bin","LANG":"C"})
        proc.returncode=7
        with patch("route_canary.asyncio.create_subprocess_exec",new_callable=AsyncMock,return_value=proc) as call:
            self.assertEqual(await request("https://example.invalid/health",18081),("failed",None))
            call.assert_awaited_once()

    async def test_html_report_renders_current_and_disabled(self):
        from jinja2 import Environment,FileSystemLoader,select_autoescape
        from admin_number_format import register_number_filters
        from date_display import display_date
        from types import SimpleNamespace
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        env.filters["display_date"]=display_date
        template=env.get_template("route_quality.html")
        req=SimpleNamespace(url=SimpleNamespace(path="/monitoring/routes"))
        html=template.render(request=req,quality=report(self.path,now=6000))
        self.assertIn("ещё не записал",html)
        await self.observe(6000,("ok",20),("ok",800),("failed",None))
        html=template.render(request=req,quality=report(self.path,now=6000))
        self.assertIn("Подтверждена задержка",html)
        self.assertIn("800 мс",html)
        self.assertIn("Пропущенные минуты",html)
        self.assertNotIn("example.invalid",html)
        await self.observe(6060,("ok",20),("ok",20),("ok",20),env={})
        html=template.render(request=req,quality=report(self.path,now=6060))
        self.assertIn("Контрольные подключения не настроены",html)

    def test_bad_profile_is_rejected(self):
        env=dict(ENV,VPN4US_CANARY_ROUTES='[{"name":"DE","port":18081,"profile":"bad / secret"}]')
        with self.assertRaises(ValueError):
            configuration(env)
