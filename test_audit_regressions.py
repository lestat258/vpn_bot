"""Release smoke using the application schema and real ASGI routes in an isolated process."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class AuditRegressions(unittest.TestCase):
    def test_panel_reads_retry_and_writes_are_sent_once(self):
        import requests
        from unittest.mock import Mock
        from panel_transport import request_json
        session = Mock()
        ok = Mock(status_code=200)
        ok.json.return_value = {"success": True, "obj": []}
        session.request.side_effect = [requests.Timeout(), ok]
        self.assertEqual(request_json(session, "GET", "https://panel.invalid", None,
                                      timeout=2, attempts=2), ok.json.return_value)
        self.assertEqual(session.request.call_count, 2)
        session.reset_mock()
        session.request.side_effect = requests.Timeout()
        self.assertIsNone(request_json(session, "POST", "https://panel.invalid", {},
                                       timeout=2, attempts=3))
        session.request.assert_called_once_with("POST", "https://panel.invalid", timeout=2,
                                                allow_redirects=False, json={})

    def test_catalog_payment_and_login(self):
        with tempfile.TemporaryDirectory() as data:
            subprocess.run([sys.executable,__file__,"smoke"], cwd=Path(__file__).parent,
                           env={**os.environ,"VPN4US_DATA_DIR":data},check=True,timeout=45)


def run_smoke():
    import sqlite3
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from database import init_db,set_setting,get_setting
    from runtime_config import DB_PATH
    from admin_password import verify
    from payment_fulfillment import _load_payment
    from promo_checkout import create_checkout

    init_db()
    set_setting("admin_password","previous-admin-password")
    init_db()
    encoded = get_setting("admin_password")
    assert encoded.startswith("$argon2id$") and verify(encoded,"previous-admin-password")
    init_db()
    assert get_setting("admin_password") == encoded
    set_setting("first_login","false")
    from admin import app
    client = TestClient(app,base_url="https://localhost",follow_redirects=False)
    assert client.post("/login",data={"username":"admin","password":"incorrect"}).status_code == 401
    assert client.post("/login",data={"username":"admin","password":"previous-admin-password"}).status_code == 303
    assert client.get("/dashboard").status_code == 200
    with sqlite3.connect(DB_PATH) as db:
        tid = db.execute("INSERT INTO tariffs(name,price_rub,duration_days,traffic_gb,ip_limit) VALUES('Month',120,30,8,2)").lastrowid
        db.execute("INSERT INTO users(telegram_id) VALUES(42)")
        sid = db.execute("INSERT INTO servers(name,url,api_token) VALUES('Local','https://example.invalid','local')").lastrowid
        db.execute("""INSERT INTO subscriptions(telegram_id,tariff_id,server_id,xui_client_uid,xui_email,end_date)
                      VALUES(42,?,?,'local','example','2099-01-01')""",(tid,sid))

    import re
    from html import unescape
    def fields(page):
        assert page.status_code == 200
        return {key:unescape(value) for key,value in re.findall(r'name="(csrf|expected|expected_device_limit)" value="([^"]*)"',page.text)}

    add_fields=fields(client.get("/tariffs/add"))
    invalid=dict(name="Invalid",price_rub=-1,duration_days=30,traffic_gb=0,ip_limit=3)
    assert client.post("/tariffs/add",data=invalid).status_code==403
    result=client.post("/tariffs/add",data={**invalid,**add_fields})
    assert result.status_code==303 and "error=" in result.headers["location"]
    assert client.post("/tariffs/add",data={**invalid,**add_fields,"name":"Valid","price_rub":150}).status_code==302
    edit_fields=fields(client.get(f"/tariffs/edit/{tid}"))
    edit_fields["device_limit"]=edit_fields["expected_device_limit"]
    with sqlite3.connect(DB_PATH) as db:
        aid=db.execute("SELECT id FROM tariffs WHERE lower(trim(name))='admin tariff'").fetchone()[0]
    assert client.get(f"/tariffs/edit/{aid}").status_code==303
    assert client.post(f"/tariffs/edit/{tid}",data=dict(name="Week",price_rub=120,
                         duration_days=7,traffic_gb=1,ip_limit=1,is_active="true",
                         device_limit=edit_fields["device_limit"],expected_device_limit=edit_fields["expected_device_limit"])).status_code==403

    def provider_create(payload,checkout_id):
        # The catalog can change before the provider replies to checkout.
        changed = client.post(f"/tariffs/edit/{tid}",data=dict(name="Week",price_rub=120,
                              duration_days=7,traffic_gb=1,ip_limit=1,is_active="true",**edit_fields))
        assert changed.status_code == 302
        return SimpleNamespace(id="audit-order",metadata=payload["metadata"],
                               amount=SimpleNamespace(**payload["amount"]),confirmation=None)

    create_checkout(DB_PATH,SimpleNamespace(create=provider_create),"local-checkout",42,tid,"Month",120,"test")
    stale=client.post(f"/tariffs/edit/{tid}",data=dict(name="Stale",price_rub=999,
                      duration_days=30,traffic_gb=2,ip_limit=2,is_active="true",**edit_fields))
    assert stale.status_code==303 and "error=" in stale.headers["location"]
    assert client.post(f"/tariffs/delete/{tid}").status_code == 403
    assert client.post(f"/tariffs/delete/{tid}",data={"csrf":edit_fields["csrf"]}).status_code == 303
    order = _load_payment(DB_PATH,"audit-order")
    assert (order["name"],order["duration_days"],order["traffic_gb"],order["ip_limit"]) == ("Month",30,8,2)
    server_fields=fields(client.get("/servers/add"))
    server_form=dict(name="New panel",url="https://other.invalid/panel/",api_token="synthetic-panel-token",sub_url="https://sub.invalid/")
    assert client.post("/servers/add",data=server_form).status_code==403
    result=client.post("/servers/add",data={**server_form,**server_fields})
    assert result.status_code==302
    duplicate=client.post("/servers/add",data={**server_form,**server_fields})
    assert duplicate.status_code==303 and "error=" in duplicate.headers["location"]
    with sqlite3.connect(DB_PATH) as db:
        new_sid=db.execute("SELECT id FROM servers WHERE url='https://other.invalid/panel'").fetchone()[0]
    edit_page=client.get(f"/servers/edit/{new_sid}")
    assert "synthetic-panel-token" not in edit_page.text
    edit_server_fields=fields(edit_page)
    server_edit=dict(name="Renamed",url="https://other.invalid/panel",api_token="",sub_url="https://sub.invalid/")
    assert client.post(f"/servers/edit/{new_sid}",data={**server_edit,**edit_server_fields}).status_code==303
    with sqlite3.connect(DB_PATH) as db:
        assert db.execute("SELECT name FROM servers WHERE id=?",(new_sid,)).fetchone()==("Renamed",)
    linked_fields=fields(client.get(f"/servers/edit/{sid}"))
    linked=client.post(f"/servers/edit/{sid}",data={**linked_fields,"name":"Local","url":"https://changed.invalid","api_token":"","sub_url":""})
    assert linked.status_code==303 and "error=" in linked.headers["location"]
    with sqlite3.connect(DB_PATH) as db:
        assert db.execute("SELECT url FROM servers WHERE id=?",(sid,)).fetchone()==("https://example.invalid",)
    assert client.post(f"/servers/delete/{sid}").status_code==403
    result = client.post(f"/servers/delete/{sid}",data=server_fields)
    assert "error=" in result.headers["location"]
    with sqlite3.connect(DB_PATH) as db:
        assert db.execute("SELECT name,price_rub,duration_days,is_active FROM tariffs WHERE id=?", (tid,)).fetchone() == ("Week",120,7,0)
        assert db.execute("SELECT price_rub,duration_days,traffic_gb,ip_limit,is_active FROM tariffs WHERE id=?", (aid,)).fetchone()==(0,0,0,0,0)
        assert db.execute("SELECT COUNT(*) FROM servers WHERE id=?", (sid,)).fetchone() == (1,)


if __name__ == "__main__":
    if sys.argv[1:] == ["smoke"]:
        run_smoke()
    else:
        unittest.main()
