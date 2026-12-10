import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from inbound_policy import save_policy, dynamic_routes
from inbound_visibility import inventory, change_visibility, VisibilityError


def client(email="user", uid="uuid", subid="sub"):
    return dict(email=email,id=uid,subId=subid,enable=True,
                expiryTime=123, totalGB=0,limitIp=0)


def row(iid, clients, *, hidden=False, enabled=True):
    return dict(id=iid, up=1,down=2,total=0,remark=f"Route {iid}",
        enable=enabled,expiryTime=0,trafficReset="never",trafficResetDay=0,
        preserveClientTraffic=True,lastTrafficResetTime=0,listen="",
        port=440+iid,protocol="vless",settings=json.dumps({"clients":clients}),
        streamSettings="{}",sniffing="{}",tag=f"test-{iid}",nodeId=None,
        shareAddrStrategy="auto",shareAddr="",subSortIndex=1,
        excludeFromSub=hidden,disableFlow=False)


class Panel:
    def __init__(self):
        self.rows={1:row(1,[client()]),2:row(2,[client()]),
                   3:row(3,[],hidden=True)}
        self.writes=[]
        self.session=Mock()
        self.lost_ack=False
        self.corrupt=False

    def _request(self, method, path, data=None, retries=None):
        if method=="GET":
            if path.endswith("/list"):
                return dict(success=True,obj=copy.deepcopy(list(self.rows.values())))
            return dict(success=True,obj=copy.deepcopy(self.rows[int(path.split("/")[-1])]))
        assert retries==1
        self.writes.append(copy.deepcopy(data))
        target=self.rows[int(path.split("/")[-1])]
        target.update(copy.deepcopy(data))
        if self.corrupt:
            target["port"]+=1
        return None if self.lost_ack else {"success":True}


class VisibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db=Path(self.tmp.name)/"test.db"
        with sqlite3.connect(self.db) as db:
            db.executescript("""
                CREATE TABLE servers(id INTEGER PRIMARY KEY,name TEXT,url TEXT,api_token TEXT);
                INSERT INTO servers VALUES(1,'Test','http://127.0.0.1:1234','token');
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,server_id INTEGER,
                   xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,managed_by_vpn4us INTEGER);
                INSERT INTO subscriptions VALUES(1,1,'user','uuid','sub',1);
                CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
                INSERT INTO subscription_inbound_memberships VALUES(1,1,1),(1,1,2);
            """)
        save_policy(self.db,1,dict(mode="manual",inbound_ids=[1,2],minimum_count=1))
        self.panel=Panel()
        self.factory=lambda **kw:self.panel

    def view(self):
        return inventory(self.db,1,api_factory=self.factory)

    def toggle(self,iid,hidden,revision=None):
        change_visibility(self.db,1,iid,hidden,revision or self.view()["revision"],api_factory=self.factory)

    def test_counts_are_aggregate_and_invalid_not_empty(self):
        view=self.view()
        self.assertEqual([i["clients_total"] for i in view["inbounds"]],[1,1,0])
        self.panel.rows[3]["settings"]="invalid"
        view=self.view()
        self.assertIsNone(view["inbounds"][2]["clients_total"])
        self.assertFalse(self.panel.writes)

    def test_roundtrip_full_payload_and_no_membership_writes(self):
        before=copy.deepcopy(self.panel.rows)
        self.toggle(1,True)
        self.assertTrue(self.panel.rows[1]["excludeFromSub"])
        self.assertTrue(self.panel.rows[1]["enable"])
        self.toggle(1,False)
        self.assertEqual(self.panel.rows,before)
        self.assertEqual(len(self.panel.writes),2)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscription_inbound_memberships").fetchone()[0],2)

    def test_last_visible_route(self):
        self.toggle(1,True)
        with self.assertRaisesRegex(VisibilityError,"последний"):
            self.toggle(2,True)
        self.assertEqual(len(self.panel.writes),1)

    def test_every_client_needs_alternative(self):
        self.panel.rows[2]["settings"]=json.dumps({"clients":[]})
        with self.assertRaisesRegex(VisibilityError,"другое видимое"):
            self.toggle(1,True)
        self.assertFalse(self.panel.writes)

    def test_manual_clients_with_alternative_and_unmanaged_routes(self):
        personal = client("personal", "other", "other-sub")
        for iid in (1, 2):
            self.panel.rows[iid]["settings"] = json.dumps({"clients": [client(), personal]})
        self.toggle(1, True)
        self.toggle(3, False)  # Not in the issuance policy.
        self.assertFalse(self.panel.rows[3]["excludeFromSub"])

    def test_manual_client_without_alternative_is_protected(self):
        self.panel.rows[1]["settings"] = json.dumps({
            "clients": [client(), client("personal", "other", "other-sub")]})
        with self.assertRaisesRegex(VisibilityError, "другое видимое"):
            self.toggle(1, True)
        self.assertFalse(self.panel.writes)

    def test_disabled_route_can_be_hidden_and_shown(self):
        self.panel.rows[1]["enable"] = False
        self.toggle(1, True)
        self.toggle(1, False)
        self.assertFalse(self.panel.rows[1]["enable"])

    def test_trojan_and_hysteria_do_not_depend_on_issuance_policy(self):
        for protocol in ("trojan", "hysteria"):
            self.panel.rows[3]["protocol"] = protocol
            self.toggle(3, False)
            self.toggle(3, True)
        self.assertEqual(len(self.panel.writes), 4)

    def test_no_membership_tables_required(self):
        with sqlite3.connect(self.db) as db:
            db.execute("DROP TABLE subscription_inbound_memberships")
            db.execute("DROP TABLE subscriptions")
        self.toggle(1, True)
        self.toggle(1, False)

    def test_unknown_protocol_and_malformed_subscription_are_protected(self):
        self.panel.rows[3]["protocol"] = "dokodemo-door"
        with self.assertRaisesRegex(VisibilityError, "протокола"):
            self.toggle(3, False)
        self.panel.rows[1]["settings"] = json.dumps({"clients": [{"enable": True}]})
        with self.assertRaisesRegex(VisibilityError, "Состав подписок"):
            self.toggle(1, True)
        self.assertFalse(self.panel.writes)

    def test_last_issuance_route_protected_even_with_other_visible_route(self):
        self.panel.rows[2]["excludeFromSub"] = True
        self.panel.rows[3]["excludeFromSub"] = False
        with self.assertRaisesRegex(VisibilityError, "для выдачи"):
            self.toggle(1, True)
        self.assertFalse(self.panel.writes)

    def test_inventory_parses_each_inbound_at_most_once(self):
        from unittest.mock import patch
        import inbound_visibility
        self.panel.rows[3]["excludeFromSub"] = False
        with patch.object(inbound_visibility, "_subscription_ids",
                          wraps=inbound_visibility._subscription_ids) as parsed:
            self.view()
        ids = [call.args[0]["id"] for call in parsed.call_args_list]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn(1, ids)

    def test_dynamic_mode_does_not_read_legacy_policy_and_warns_about_issuance(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}), \
                patch("inbound_visibility.get_policy", side_effect=AssertionError("legacy policy read")):
            item = next(i for i in self.view()["inbounds"] if i["id"] == 3)
            self.assertIn("при очередной автоматической синхронизации, если она включена", item["confirmation"])
            self.toggle(3, False)
            item = next(i for i in self.view()["inbounds"] if i["id"] == 3)
            self.assertIn("привязки не удаляются", item["confirmation"])

    def test_cross_protocol_alternative_does_not_count(self):
        self.panel.rows[3]["excludeFromSub"] = False
        self.panel.rows[3]["protocol"] = "trojan"
        self.panel.rows[3]["settings"] = json.dumps({"clients": [client()]})
        self.panel.rows[2]["settings"] = json.dumps({"clients": []})
        with self.assertRaisesRegex(VisibilityError, "того же протокола"):
            self.toggle(1, True)

    def test_stale_preview_and_incomplete_api(self):
        old=self.view()["revision"]
        self.panel.rows[2]["excludeFromSub"]=True
        with self.assertRaisesRegex(VisibilityError,"Данные изменились"):
            self.toggle(1,True,old)
        self.panel.rows[2]["excludeFromSub"]=False
        del self.panel.rows[1]["sniffing"]
        with self.assertRaisesRegex(VisibilityError,"полную конфигурацию"):
            self.toggle(1,True)
        self.assertFalse(self.panel.writes)

    def test_lost_ack_verified_without_retry(self):
        self.panel.lost_ack=True
        self.toggle(1,True)
        self.assertEqual(len(self.panel.writes),1)

    def test_unexpected_changes_require_review_without_retry(self):
        self.panel.corrupt=True
        with self.assertRaisesRegex(VisibilityError,"Не повторяйте"):
            self.toggle(1,True)
        self.assertEqual(len(self.panel.writes),1)

    def test_inventory_contains_no_client_credentials(self):
        result=json.dumps(self.view())
        for secret in ("uuid","user","token","subId"):
            self.assertNotIn(secret,result)


    def test_both_admins_share_service_and_require_confirmation(self):
        import ast
        root=Path(__file__).resolve().parent
        for file,name in (("admin_modules/servers.py","change_inbound_visibility"),
                          ("handlers/admin_servers.py","inbound_visibility_action")):
            tree=ast.parse((root/file).read_text())
            function=next(n for n in ast.walk(tree)
                          if isinstance(n,ast.AsyncFunctionDef) and n.name==name)
            code=ast.unparse(function)
            self.assertIn("from inbound_visibility import",code)
            self.assertIn("change_visibility",code)
            self.assertIn("revision",code)
            self.assertNotIn("/panel/api/",code)
            if file.startswith("admin_modules"):
                self.assertIn("check_auth",code)
                self.assertIn("compare_digest",code)
            else:
                self.assertIn("ADMIN_ID",code)
                self.assertIn("iv_apply_",code)
        from jinja2 import Environment
        template=(root/"templates/server_inbounds.html").read_text()
        Environment(autoescape=True).parse(template)
        self.assertIn('name="revision"',template)
        self.assertIn('name="csrf"',template)
        self.assertIn("return confirm(",template)
        self.assertIn("i.confirmation",template)
        self.assertIn("/servers/inbounds/",(root/"templates/servers.html").read_text())


    def test_dynamic_visibility_ignores_saved_ids_and_tags(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            self.panel.rows[3]["excludeFromSub"]=False
            self.panel.rows[1]["tag"]="renamed"
            self.assertEqual(dynamic_routes(list(self.panel.rows.values())),[1,2,3])
            self.assertEqual([i["id"] for i in self.view()["inbounds"] if i["eligible"]],[1,2,3])
            self.toggle(1,True)
            self.assertEqual(dynamic_routes(list(self.panel.rows.values())),[2,3])
            self.toggle(1,False)
            self.assertEqual(dynamic_routes(list(self.panel.rows.values())),[1,2,3])

    def test_dynamic_new_route_not_blocked_by_legacy_policy(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            self.toggle(3,False)
            self.assertTrue(next(i for i in self.view()["inbounds"] if i["id"]==3)["eligible"])




class WebInboundRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch
        from urllib.parse import urlencode
        from fastapi import HTTPException
        from fastapi.responses import RedirectResponse
        from test_renewal_checkout import load_functions
        self.HTTPException=HTTPException
        self.view={"revision":"current","dynamic":True,"inbounds":[{"id":5,"eligible":True},{"id":6,"eligible":False}]}
        self.inventory=Mock(return_value=self.view)
        self.cycle=Mock(return_value=dict(status="OK",added=2,already=3,skipped=1,review=0))
        self.audit=Mock()
        self.auth=Mock(return_value=True)
        for path,mock in (("inbound_visibility.inventory",self.inventory),("lifecycle_sync.run_cycle",self.cycle)):
            p=patch(path,mock)
            p.start()
            self.addCleanup(p.stop)
        self.env=load_functions("admin_modules/servers.py",{"refresh_selected_inbound"},dict(
            Request=object,Form=lambda value:value,asyncio=asyncio,RedirectResponse=RedirectResponse,
            DB_PATH="isolated-test",check_auth=self.auth,log_admin_action=self.audit,urlencode=urlencode))
        self.request=SimpleNamespace(cookies={"vpn_bot_inbound_csrf":"token"})

    async def invoke(self,iid=5,csrf="token",revision="current"):
        return await self.env["refresh_selected_inbound"](self.request,2,csrf=csrf,inbound_id=iid,revision=revision)

    async def test_only_selected_inbound_is_synchronized(self):
        from urllib.parse import parse_qs,urlsplit
        response=await self.invoke()
        self.assertEqual(response.status_code,303)
        self.cycle.assert_called_once_with("isolated-test",membership_target=(2,5))
        self.inventory.assert_called_once_with("isolated-test",2)
        query=parse_qs(urlsplit(response.headers["location"]).query)
        self.assertIn("добавлено 2",query["refresh_result"][0])
        self.assertIn("уже подключено 3",query["refresh_result"][0])

    async def test_stale_hidden_missing_and_disabled_never_write(self):
        for iid,revision in ((5,"old"),(6,"current"),(99,"current")):
            await self.invoke(iid=iid,revision=revision)
        self.view["dynamic"]=False
        await self.invoke()
        self.cycle.assert_not_called()

    async def test_auth_and_csrf_required(self):
        with self.assertRaises(self.HTTPException) as error:
            await self.invoke(csrf="wrong")
        self.assertEqual(error.exception.status_code,403)
        self.auth.return_value=False
        response=await self.invoke()
        self.assertEqual(response.status_code,303)
        self.inventory.assert_not_called()
        self.cycle.assert_not_called()
