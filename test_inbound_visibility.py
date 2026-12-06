import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from inbound_policy import save_policy, get_policy, select_for_server
from inbound_visibility import inventory, change_visibility, save_selection, VisibilityError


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

    def test_unmatched_and_service_are_protected(self):
        self.panel.rows[1]["settings"]=json.dumps({"clients":[client(),client("personal","other","other-sub")]})
        with self.assertRaisesRegex(VisibilityError,"вне подтверждённого"):
            self.toggle(1,True)
        with self.assertRaisesRegex(VisibilityError,"разрешённый набор"):
            self.toggle(3,False)
        self.assertFalse(self.panel.writes)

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
        self.assertIn("/servers/inbounds/",(root/"templates/servers.html").read_text())


    def test_confirmed_legacy_migration_preserves_disabled_membership(self):
        save_policy(self.db,1,dict(mode="group",group_number=1,minimum_count=1))
        self.panel.rows[1]["tag"]="a--1"
        self.panel.rows[2]["tag"]="b--1"
        self.panel.rows[1]["enable"]=False
        view=self.view()
        self.assertEqual([i["id"] for i in view["inbounds"] if i["eligible"]],[1,2])
        save_selection(self.db,1,[1,2],view["revision"],api_factory=self.factory)
        self.assertEqual(get_policy(self.db,1)["inbound_ids"],[1,2])
        self.assertEqual(get_policy(self.db,1)["mode"],"manual")
        self.panel.rows[2]["tag"]="renamed"
        self.assertEqual(select_for_server(self.db,1,list(self.panel.rows.values())),[2])
        self.assertFalse(self.panel.writes)

    def test_selection_rejects_removing_recorded_route_and_hidden_new_route(self):
        with self.assertRaisesRegex(VisibilityError,"сохранёнными привязками"):
            save_selection(self.db,1,[2],self.view()["revision"],api_factory=self.factory)
        with self.assertRaisesRegex(VisibilityError,"скрытое"):
            save_selection(self.db,1,[1,2,3],self.view()["revision"],api_factory=self.factory)
        self.assertEqual(get_policy(self.db,1)["inbound_ids"],[1,2])
        self.assertFalse(self.panel.writes)

    def test_selection_adds_visible_id_without_touching_panel(self):
        self.panel.rows[3]["excludeFromSub"]=False
        save_selection(self.db,1,[1,2,3],self.view()["revision"],api_factory=self.factory)
        self.assertEqual(get_policy(self.db,1)["inbound_ids"],[1,2,3])
        self.assertFalse(self.panel.writes)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscription_inbound_memberships").fetchone()[0],2)

    def test_selection_changes_invalidate_visibility_confirmation(self):
        old=self.view()["revision"]
        self.panel.rows[3]["excludeFromSub"]=False
        save_selection(self.db,1,[1,2,3],self.view()["revision"],api_factory=self.factory)
        with self.assertRaisesRegex(VisibilityError,"Данные изменились"):
            self.toggle(1,True,old)
        self.assertFalse(self.panel.writes)
