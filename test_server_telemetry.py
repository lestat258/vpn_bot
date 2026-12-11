import sqlite3,tempfile,unittest
from pathlib import Path
from server_telemetry import make_cards,inbound_scope,save,snapshot,fetch


def inbound(i,node,clients,up=0,down=0):
    return {"id":i,"nodeId":node,"settings":{"clients":[{"email":c} for c in clients]},"up":up,"down":down}


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        self.row={"id":1,"name":"central","url":"https://panel.example","api_token":"secret"}
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE servers(id INTEGER PRIMARY KEY,name TEXT,url TEXT,api_token TEXT,is_active INTEGER)")
            db.execute("INSERT INTO servers VALUES(1,'central','https://panel.example','secret',1)")

    def cards(self):
        nodes=[{"id":7,"name":"DE","enable":True,"status":"online","lastHeartbeat":990,"cpuPct":0,"memPct":25},
               {"id":8,"name":"NL","enable":True,"status":"online","lastHeartbeat":1,"cpuPct":99}]
        rows=[inbound(1,7,["a","b"],100,200),inbound(2,7,["a"],300,400),inbound(3,8,["a"],2,3)]
        return make_cards(self.row,rows,{"cpu":2,"memory":30,"disk":11},nodes,{"7":["a","a"],"8":["a"]},["a","b"],1000)

    def test_node_scope_and_unknown(self):
        cards=self.cards()["cards"]
        self.assertIsNone(cards[0]["online"])
        self.assertEqual(cards[1]["online"],1)
        self.assertEqual(cards[1]["registered"],2)
        self.assertEqual(cards[1]["up"],400)
        self.assertEqual(cards[1]["down"],600)
        self.assertEqual(cards[1]["cpu"],0)
        self.assertIsNone(cards[2]["cpu"])
        self.assertIsNone(cards[2]["online"])
        self.assertIsNone(cards[2]["up"])

    def test_bad_rows_do_not_become_zero(self):
        self.assertIsNone(inbound_scope([inbound(1,7,["a"]),inbound(1,7,["a"])],7)["registered"])
        self.assertIsNone(inbound_scope(None,7)["up"])
        self.assertIsNone(inbound_scope([inbound(1,7,["a"],up=-1)],7)["up"])

    def test_snapshot_stale_and_changed_config(self):
        self.assertFalse(snapshot(self.path,now=1000)[0]["fresh"])
        self.assertTrue(save(self.path,self.row,self.cards(),1000))
        self.assertFalse(save(self.path,self.row,self.cards(),999))
        result=snapshot(self.path,now=1010)[0]
        self.assertTrue(result["fresh"])
        self.assertEqual(len(result["cards"]),3)
        self.assertNotIn("secret",str(result))
        result=snapshot(self.path,now=1200)[0]
        self.assertFalse(result["fresh"])
        self.assertIsNone(result["cards"][1]["online"])
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE servers SET api_token='new-secret'")
        self.assertFalse(snapshot(self.path,now=1010)[0]["fresh"])

    def test_dashboard_uses_only_fresh_active_monitor_snapshot(self):
        from server_telemetry import dashboard_snapshot
        self.assertEqual(dashboard_snapshot(self.path,now=1000)["panels"][0]["state"],"Нет данных")
        self.assertTrue(save(self.path,self.row,self.cards(),1000))
        result=dashboard_snapshot(self.path,now=1010)
        self.assertEqual(result["panels"][0]["state"],"API доступен")
        self.assertEqual(result["panels"][0]["metrics"]["cpu"],2)
        self.assertTrue(result["panels"][0]["fresh"])
        self.assertNotIn("secret",str(result))
        result=dashboard_snapshot(self.path,now=1200)
        self.assertEqual(result["panels"][0]["state"],"Устаревшие данные")
        self.assertIsNone(result["panels"][0]["metrics"]["cpu"])
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE servers SET api_token='new-secret'")
        self.assertEqual(dashboard_snapshot(self.path,now=1010)["panels"][0]["state"],"Нет данных")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE servers SET is_active=0")
        self.assertEqual(dashboard_snapshot(self.path,now=1010)["panels"],[])

    def test_union_only_for_confirmed_standalone(self):
        for nodes,expected in ((None,None),([],2)):
            result=make_cards(self.row,[],{},nodes,None,["a","b"],1000)
            self.assertEqual(result["cards"][0]["online"],expected)


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_redirect_or_invalid_http(self):
        import httpx
        calls=[]
        async def handler(request):
            calls.append(request)
            return httpx.Response(302,headers={"Location":"https://evil.example"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=False) as client:
            self.assertIsNone(await fetch(client,{"url":"http://example.org","api_token":"abc"},None,"POST","clients/onlinesByNode"))
            self.assertEqual(calls,[])
            self.assertIsNone(await fetch(client,{"url":"https://example.org","api_token":"abc"},None,"POST","clients/onlinesByNode"))
            self.assertEqual(len(calls),1)


    async def test_server_template_displays_unknown_and_zero_separately(self):
        from jinja2 import Environment,FileSystemLoader,select_autoescape
        from types import SimpleNamespace
        from admin_number_format import register_number_filters
        from server_telemetry import time_label,metric_label,traffic_label
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        env.filters.update(telemetry_time=time_label,telemetry_metric=metric_label,telemetry_traffic=traffic_label)
        node={"name":"<node>","role":"VPN","state":"Нода доступна","cpu":0,"memory":None,
              "disk":None,"online":0,"registered":12,"up":0,"down":None}
        output=env.get_template("servers.html").render(
            request=SimpleNamespace(url=SimpleNamespace(path="/servers"),query_params={}),
            servers=[],telemetry=[{"name":"central","checked_at":1000,"cards":[node],"nodes_known":True}])
        self.assertIn("&lt;node&gt;",output)
        from html.parser import HTMLParser
        class Lines(HTMLParser):
            def __init__(self):
                super().__init__()
                self.lines=[]
                self.current=None
            def handle_starttag(self,tag,attrs):
                if tag=="div" and "server-line" in dict(attrs).get("class","").split():
                    self.current=[]
            def handle_data(self,data):
                if self.current is not None:
                    self.current.append(data)
            def handle_endtag(self,tag):
                if tag=="div" and self.current is not None:
                    self.lines.append(" ".join(" ".join(self.current).split()))
                    self.current=None
        parsed=Lines()
        parsed.feed(output)
        self.assertIn("CPU 0%",parsed.lines)
        self.assertIn("RAM Нет данных",parsed.lines)
        self.assertIn("Онлайн 0",parsed.lines)
        self.assertIn("Зарегистрировано 12",parsed.lines)
        self.assertIn("0.00 ГиБ",output)


    async def test_observed_isolated_panel_contract(self):
        import httpx
        from server_telemetry import collect,meter
        row={"id":1,"name":"Isolated","url":"http://127.0.0.1:18253/custom","api_token":"abc"}
        calls=[]
        endpoints={
            "inbounds/list":[inbound(1,None,["fixture"],10,20)],
            "server/status":{"cpu":12,"mem":{"current":40,"total":100},"disk":{"current":2,"total":10}},
            "nodes/list":[],
            "clients/onlines":[],
        }
        async def handler(request):
            self.assertEqual(request.headers["authorization"],"Bearer abc")
            self.assertEqual(request.url.host,"127.0.0.1")
            endpoint=request.url.path.split("/panel/api/")[1]
            calls.append(endpoint)
            if endpoint not in endpoints:
                return httpx.Response(404,text="not found")
            return httpx.Response(200,json={"success":True,"obj":endpoints[endpoint]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),trust_env=False,follow_redirects=False) as client:
            out,observation=await collect(client,row,None,monitor=True)
            self.assertEqual(len(calls),5)
            self.assertEqual(observation["state"],"API доступен")
            self.assertEqual(out["api_quality"]["state"],"ok")
            self.assertGreaterEqual(out["api_quality"]["elapsed_ms"],0)
            self.assertEqual(observation["metrics"],{"cpu":12,"memory":40,"disk":20})
            self.assertEqual(observation["linked_nodes"],[])
            self.assertTrue(out["nodes_known"])
            card=out["cards"][0]
            self.assertEqual((card["cpu"],card["memory"],card["disk"]),(12,40,20))
            self.assertEqual((card["online"],card["registered"],card["up"],card["down"]),(0,1,10,20))
            self.assertEqual(len(out["cards"]),1)
            self.assertEqual(card["state"],"API доступен")
            endpoints.pop("inbounds/list")
            failed=(await collect(client,row,None))["cards"][0]
            self.assertEqual(failed["reason"],"HTTP 404")
            self.assertIsNone(failed["online"])
            self.assertNotIn("abc",str(failed))
            self.assertEqual(calls.count("clients/onlines"),1)
        self.assertEqual(meter(None),"—")
        self.assertTrue(meter(0).endswith("0%"))


    async def test_global_online_requested_only_when_needed(self):
        import httpx
        from server_telemetry import collect
        row={"id":1,"name":"central","url":"https://panel.example","api_token":"abc"}
        for nodes,by_node,expected_calls,online in (
            ([{"id":7}],{"7":["a"]},4,None),
            ([],{"0":[]},4,0),
            ([],None,5,1),
            (None,None,4,None),
        ):
            calls=[]
            responses={"inbounds/list":[],"server/status":{},"nodes/list":nodes,
                       "clients/onlinesByNode":by_node,"clients/onlines":["a"]}
            async def handler(request):
                endpoint=request.url.path.split("/panel/api/")[1]
                calls.append(endpoint)
                return httpx.Response(200,json={"success":True,"obj":responses[endpoint]})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                         trust_env=False,follow_redirects=False) as client:
                result=await collect(client,row,None)
            self.assertEqual(len(calls),expected_calls)
            self.assertEqual(result["cards"][0]["online"],online)
            self.assertEqual(calls.count("clients/onlines"),expected_calls-4)
