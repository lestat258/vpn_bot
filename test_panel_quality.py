import sqlite3
import tempfile
import unittest
from pathlib import Path
from server_telemetry import save
from panel_quality import report


class QualityTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        self.row=dict(id=1,name="panel",url="https://panel.example",api_token="secret")
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE servers(id INTEGER PRIMARY KEY,name TEXT,url TEXT,api_token TEXT,is_active INTEGER)")
            db.execute("INSERT INTO servers VALUES(1,'panel','https://panel.example','secret',1)")

    def sample(self,now,state,elapsed=None,scheduled=True):
        return save(self.path,self.row,dict(cards=[],nodes_known=False,api_quality=dict(state=state,elapsed_ms=elapsed)),now,record_quality=scheduled)

    def test_scheduled_history_manual_excluded_and_minute_dedup(self):
        self.sample(6000,"ok",10)
        self.sample(6001,"failed")
        self.sample(6060,"ok",30)
        self.sample(6120,"failed")
        self.sample(6180,"unknown")
        self.sample(6240,"ok",1000,scheduled=False)
        row=report(self.path,now=6240)[0]
        self.assertEqual((row["hour"]["ok"],row["hour"]["failed"],row["hour"]["unknown"]),(2,1,1))
        self.assertEqual(row["hour"]["median_ms"],20)
        self.assertEqual(row["hour"]["p95_ms"],30)
        self.assertEqual(row["hour"]["success"],66.7)
        self.assertEqual(row["hour"]["observed"],4)
        self.assertNotIn("secret",str(row))
        self.assertTrue(row["fresh"])

    def test_missing_stale_identity_and_retention(self):
        self.assertIsNone(report(self.path,now=6000)[0]["hour"]["success"])
        self.sample(6000,"ok",0)
        self.assertFalse(report(self.path,now=6200)[0]["fresh"])
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE servers SET api_token='new'")
        self.assertEqual(report(self.path,now=6001)[0]["hour"]["observed"],0)
        self.row["api_token"]="new"
        self.sample(6000+8*86400,"ok",1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM panel_quality_samples").fetchone()[0],1)

    def test_report_read_only(self):
        self.sample(6000,"unknown")
        before=self.path.read_bytes()
        self.assertIsNone(report(self.path,now=6001)[0]["hour"]["success"])
        self.assertEqual(before,self.path.read_bytes())


    def test_traffic_rates_scope_reset_gap_and_manual_exclusion(self):
        from server_telemetry import snapshot
        def sample(t,counters,scheduled=True):
            result=dict(cards=[dict(id=0,state="API доступен")],nodes_known=True,
                api_quality=dict(state="ok",elapsed_ms=1),_counter_observation={"0":counters})
            save(self.path,self.row,result,t,record_quality=scheduled)
        sample(6000,{"1":[0,0],"2":[0,0]})
        sample(6060,{"1":[30000000,0],"2":[30000000,0]})
        card=snapshot(self.path,now=6060)[0]["cards"][0]
        self.assertEqual((card["up_mbps"],card["down_mbps"],card["rate_interval"]),(8,0,60))
        sample(6080,{"1":[0,0]},False)
        self.assertEqual(snapshot(self.path,now=6080)[0]["cards"][0]["up_mbps"],8)
        sample(6120,{"1":[0,0],"2":[90000000,0]})
        self.assertIsNone(snapshot(self.path,now=6120)[0]["cards"][0]["up_mbps"])
        sample(6180,{"1":[30000000,0]})
        self.assertIsNone(snapshot(self.path,now=6180)[0]["cards"][0]["up_mbps"])
        sample(6400,{"1":[60000000,0]})
        self.assertIsNone(snapshot(self.path,now=6400)[0]["cards"][0]["up_mbps"])
        sample(6460,{"1":[60000000,0]})
        self.assertEqual(snapshot(self.path,now=6460)[0]["cards"][0]["up_mbps"],0)
        self.assertNotIn("_counter_observation",str(snapshot(self.path,now=6460)))


    def test_key_diagnostic_no_secrets_and_no_false_membership(self):
        from key_diagnostics import evaluate
        key=dict(xui_email="secret-email",xui_client_uid="secret-uuid",xui_subid="secret-subid",end_date="")
        client=dict(email=key["xui_email"],id=key["xui_client_uid"],subId=key["xui_subid"],enable=True,expiryTime=0,totalGB=100)
        payload=dict(client=client,inboundIds=[7],usedTraffic=100)
        rows=[dict(id=7,protocol="vless",enable=True,excludeFromSub=False,settings=dict(clients=[client]))]
        r=evaluate(key,(7,),0,payload,rows,1000)
        self.assertEqual(r["state"],"observed")
        self.assertEqual(dict(r["checks"])["Лимит трафика не исчерпан"],"review")
        self.assertEqual(r["routes"][0]["state"],"visible")
        self.assertNotIn("secret",str(r))
        self.assertEqual(dict(evaluate(key,(8,),0,payload,rows,1000)["checks"])["Привязки совпадают с БД"],"review")
        self.assertEqual(evaluate(key,(7,),0,payload,[dict(rows[0],settings=dict(clients=[]))],1000)["state"],"review")
        self.assertEqual(evaluate(key,(7,),0,None,rows,1000)["state"],"unavailable")


    def test_canary_config_and_reference_failure(self):
        import asyncio
        from route_canary import configuration,sample
        env={"VPN4US_CANARY_URL":"https://example.invalid/health","VPN4US_CANARY_ROUTES":'[{"name":"DE","port":18081},{"name":"NL","port":18082}]'}
        self.assertEqual(configuration({}),(None,[]))
        calls=[]
        async def probe(url,port=None):
            calls.append(port)
            return ("ok",25) if port==18081 else ("failed",None)
        results=asyncio.run(sample(env=env,probe=probe))
        self.assertEqual(set(calls),{None,18081,18082})
        self.assertEqual([v[1] for v in results.values()],["HTTPS 204 · 25 мс","Не подтверждён"])
        async def direct_ok(url,port=None):
            return ("ok",10) if port is None else ("failed",None)
        self.assertEqual([v[1] for v in asyncio.run(sample(env=env,probe=direct_ok)).values()],["Проверка не прошла"]*2)
        for url in ("http://example.invalid/health","https://user:pass@example.invalid/","https://example.invalid/?secret=x"):
            with self.assertRaises(ValueError):
                configuration(dict(env,VPN4US_CANARY_URL=url))

    def test_canary_incident_debounce_and_removal(self):
        from system_monitor import record_cycle,history
        k="routecanary:abc"
        def cycle(t,v):
            record_cycle(self.path,{k:("Контрольный туннель · DE",v)},now=t,canary_keys={k})
        cycle(100,"Проверка не прошла")
        cycle(160,"Проверка не прошла")
        cycle(220,"Проверка не прошла")
        self.assertTrue(history(self.path,now=220)["states"][0]["active"])
        cycle(280,"Не подтверждён")
        cycle(340,"HTTPS 204 · 25 мс")
        self.assertTrue(history(self.path,now=340)["states"][0]["active"])
        cycle(400,"HTTPS 204 · 25 мс")
        self.assertFalse(history(self.path,now=400)["states"][0]["active"])
        record_cycle(self.path,{},now=460,canary_keys=set())
        self.assertEqual(history(self.path,now=460)["states"],[])


    def test_canary_slow_only_with_healthy_reference(self):
        import asyncio
        from route_canary import sample
        from system_monitor import classify
        env={"VPN4US_CANARY_URL":"https://example.invalid/health","VPN4US_CANARY_ROUTES":'[{"name":"DE","port":18081,"max_ms":500}]'}
        async def probe(url,port=None):
            return ("ok",800 if port else 50)
        rows=asyncio.run(sample(env=env,probe=probe))
        key,(label,value)=next(iter(rows.items()))
        self.assertEqual(classify(key,value),"bad")
        async def slow_both(url,port=None):
            return ("ok",800)
        rows=asyncio.run(sample(env=env,probe=slow_both))
        self.assertEqual(classify(key,rows[key][1]),"unknown")

    def test_capacity_never_interprets_unknown_as_zero(self):
        from capacity_review import review
        result=dict(cards=[dict(id=0,name="panel",state="API доступен",cpu=0,memory=None,disk=90,online=None,registered=1)],nodes_known=True)
        save(self.path,self.row,result,6000)
        row=review(self.path,now=6000)[0]
        self.assertEqual(row["alerts"],["disk"])
        self.assertEqual(row["unknown"],["memory"])
        self.assertEqual(row["cpu"],0)
        self.assertIsNone(row["online"])
        self.assertEqual(review(self.path,now=6200)[0]["status"],"unknown")
