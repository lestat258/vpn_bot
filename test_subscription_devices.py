import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import subscription_devices as d

IDENTITY = ("user_sample", "uuid-1", "sub-1", "https://example.invalid", "token")
def client_reply(limit=5, uid="uuid-1", subid="sub-1"):
    return {"success":True,"obj":{"client":{"email":"user_sample","id":uid,
                                              "subId":subid,"limitHwid":limit}}}

def item(i, blocked=False):
    return {"id":i,"blocked":blocked,"deviceModel":"<Phone>",
            "deviceOs":"iOS","osVersion":"27","userAgent":"Incy\x00",
            "firstSeen":1767225600000,"lastSeen":1767225600000+i,
            "fingerprint":"must-not-display"}

class DeviceRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_route_and_verified_identity(self):
        with patch("subscription_devices.json_reply",new_callable=AsyncMock) as fetch:
            fetch.side_effect=[client_reply(),{"success":True,"obj":[item(1),item(2,True)]},client_reply()]
            data=await d.read_registry(object(),IDENTITY)
        self.assertEqual(d.summary(data),"1 из 5")
        self.assertEqual([x.args[1] for x in fetch.await_args_list],["GET","POST","GET"])
        self.assertTrue(fetch.await_args_list[1].args[2].endswith("/panel/api/clients/hwids/user_sample"))
        text, page, pages=d.screen(data)
        self.assertIn("&lt;Phone&gt;",text)
        self.assertNotIn("<Phone>",text)
        self.assertNotIn("must-not-display",text)
        self.assertNotIn("\x00",text)
        self.assertIn("Свободно: 4",text)

    async def test_wrong_identity_never_requests_list(self):
        with patch("subscription_devices.json_reply",new_callable=AsyncMock) as fetch:
            fetch.return_value=client_reply(uid="wrong")
            with self.assertRaises(ValueError):
                await d.read_registry(object(),IDENTITY)
            self.assertEqual(fetch.await_count,1)

    async def test_identity_change_never_displays_list(self):
        with patch("subscription_devices.json_reply",new_callable=AsyncMock) as fetch:
            fetch.side_effect=[client_reply(),{"success":True,"obj":[item(1)]},client_reply(subid="wrong")]
            with self.assertRaises(ValueError):
                await d.read_registry(object(),IDENTITY)

    async def test_unowned_subscription_never_contacts_panel(self):
        with patch("subscription_devices.target",return_value=None), patch("httpx.AsyncClient") as http:
            self.assertIsNone(await d.registry("unused",1,2))
            http.assert_not_called()

    def test_limit_zero_unknown_and_malformed(self):
        self.assertEqual(d.summary((0,[])),"0 · без HWID-лимита")
        self.assertEqual(d.summary((5,[])),"0 из 5")
        self.assertIn("Не удалось",d.summary(None))
        for bad in (False,None,"5",-1):
            with self.assertRaises(ValueError):
                d.verified_limit(client_reply(bad),*IDENTITY[:3])
        for bad in ([item(1),item(1)],[dict(item(1),blocked="false")]):
            with self.assertRaises(ValueError):
                d.parse_devices({"success":True,"obj":bad})

    def test_pagination_and_blocked_slots(self):
        data=(5,d.parse_devices({"success":True,"obj":[item(i,i>5) for i in range(1,11)]}))
        self.assertEqual(d.summary(data),"5 из 5")
        text, page, pages=d.screen(data,99)
        self.assertEqual((page,pages),(1,2))
        self.assertIn("Свободно: 0",text)

    def test_rollout_disabled_until_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            self.assertEqual(d.new_key_limit(path),0)
            with sqlite3.connect(path) as db:
                db.execute("INSERT INTO settings VALUES ('hwid_new_keys','5')")
            self.assertEqual(d.new_key_limit(path),5)
            self.assertEqual(d.new_key_limit(path,manual_issue=True),0)
