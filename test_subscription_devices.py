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
        self.assertEqual(d.summary((0,[])),"0 · без ограничения")
        self.assertEqual(d.summary((5,[])),"0 из 5")
        self.assertIn("Не удалось",d.summary(None))
        for bad in (False,None,"5",-1):
            with self.assertRaises(ValueError):
                d.verified_limit(client_reply(bad),*IDENTITY[:3])
        for bad in ([item(1),item(1)],[dict(item(1),blocked="false")]):
            with self.assertRaises(ValueError):
                d.parse_devices({"success":True,"obj":bad})

    def test_compact_app_labels_and_numbered_release_buttons(self):
        rows=[dict(item(1),userAgent="Happ/6.5.0/ios/2611270926680"),
              dict(item(2),userAgent="INCY/2.7.7/ios CFNetwork/3896.200.61 Darwin/27.2")]
        data=(5,d.parse_devices({"success":True,"obj":rows}))
        text,_,_=d.screen(data)
        self.assertIn("Приложение: Happ",text)
        self.assertNotIn("6.5.0",text)
        self.assertIn("Приложение: Incy",text)
        self.assertNotIn("2.7.7",text)
        self.assertIn("до 5 устройств",text)
        self.assertIn("сначала удалите подписку",text)
        self.assertNotIn("сохранённый ключ",text)
        self.assertIn("Занято мест:",text)
        self.assertNotIn("CFNetwork",text)
        self.assertNotIn("2611270926680",text)
        self.assertNotIn("HWID",text)
        buttons=[d.device_button(row,i) for i,row in enumerate(data[1],1)]
        self.assertNotEqual(*buttons)
        self.assertIn("Incy",buttons[0])
        self.assertIn("Happ",buttons[1])
        self.assertEqual(d.app_label("Unknown/42"),"Unknown")

    def test_customer_rules_follow_actual_limit(self):
        for limit in (5,10):
            text,_,_=d.screen((limit,[]))
            self.assertIn(f"до {limit} устройств",text)
            self.assertIn(f"Свободно: {limit}",text)
            self.assertIn("Пока нет устройств",text)
        text,_,_=d.screen((0,[]))
        self.assertIn("нет ограничения",text)
        self.assertNotIn("до 5 устройств",text)
        self.assertNotIn("Свободно:",text)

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

    def test_issue_checks_canonical_limit_without_second_write(self):
        from unittest.mock import Mock
        from services.vpn_service import _create_verified_client
        api = Mock()
        api.get_inbounds.return_value = [{"id":1}]
        client = {"email":"user_sample","expiryTime":1,"totalGB":0,"limitIp":3,"limitHwid":5}
        payload = {"client":client,"inboundIds":[1]}
        evidence = {"uuid":"uuid-1","subid":"sub-1"}
        for reported in (5,0):
            with self.subTest(reported=reported), patch("admin_key_edit.assert_supported"), \
                 patch("inbound_policy.select_for_server",return_value=[1]), \
                 patch("vpn_client_verify.issuance_flows",return_value={1:""}), \
                 patch("vpn_creation_guard.assert_absent_on_all_inbounds"), \
                 patch("vpn_issue_journal.start_issue",return_value=42), \
                 patch("vpn_client_verify.confirm_vless_client",return_value=evidence):
                api.reset_mock()
                api.get_inbounds.return_value = [{"id":1}]
                api._request.side_effect = [{"success":True},client_reply(reported)]
                if reported == 5:
                    self.assertEqual(_create_verified_client(api,7,1,"user_sample",2,payload,False),
                                     (42,"uuid-1","sub-1"))
                else:
                    with self.assertRaises(RuntimeError):
                        _create_verified_client(api,7,1,"user_sample",2,payload,False)
                self.assertEqual([x.args[0] for x in api._request.call_args_list],["POST","GET"])
                self.assertEqual(api._request.call_args_list[0].args[2]["client"]["limitHwid"],5)


class DeviceReleaseTests(unittest.IsolatedAsyncioTestCase):
    def entry(self, did=12, fingerprint="1234abcd5678", blocked=False):
        return d.parse_devices({"success":True,"obj":[dict(item(did,blocked),
                               fingerprint=fingerprint)]})[0]

    async def test_only_exact_slot_removed_and_readback_verified(self):
        entry=self.entry()
        before=(5,[entry,self.entry(13)])
        after=(5,[self.entry(13)])
        with patch("subscription_devices.read_registry",new_callable=AsyncMock) as read, \
             patch("subscription_devices.active_target",return_value=IDENTITY), \
             patch("subscription_devices.json_reply",new_callable=AsyncMock) as send:
            read.side_effect=[before,after]
            send.return_value={"success":True}
            result=await d.remove_once(object(),"unused",1,2,IDENTITY,12,entry["stamp"])
            self.assertEqual(result,"removed")
            self.assertEqual(read.await_count,2)
            send.assert_awaited_once()
            self.assertEqual(send.await_args.args[1],"DELETE")
            self.assertTrue(send.await_args.args[2].endswith("/panel/api/clients/hwids/user_sample/12"))

    async def test_lost_acknowledgement_never_replayed(self):
        entry=self.entry()
        for after,wanted in (((5,[]),"removed"),((5,[entry]),"unknown")):
            with self.subTest(wanted=wanted), \
                 patch("subscription_devices.read_registry",new_callable=AsyncMock) as read, \
                 patch("subscription_devices.active_target",return_value=IDENTITY), \
                 patch("subscription_devices.json_reply",new_callable=AsyncMock) as send:
                read.side_effect=[(5,[entry]),after]
                send.side_effect=TimeoutError()
                self.assertEqual(await d.remove_once(object(),"unused",1,2,IDENTITY,12,entry["stamp"]),wanted)
                self.assertEqual(send.await_count,1)

    async def test_stale_blocked_unlimited_and_changed_owner_never_delete(self):
        entry=self.entry()
        for data,identity in (((5,[self.entry(fingerprint="0123456789ab")]),IDENTITY),
                              ((5,[self.entry(blocked=True)]),IDENTITY),
                              ((0,[entry]),IDENTITY),((5,[entry]),None)):
            with self.subTest(data=data), \
                 patch("subscription_devices.read_registry",new_callable=AsyncMock,return_value=data), \
                 patch("subscription_devices.active_target",return_value=identity), \
                 patch("subscription_devices.json_reply",new_callable=AsyncMock) as send:
                self.assertEqual(await d.remove_once(object(),"unused",1,2,IDENTITY,12,entry["stamp"]),"stale")
                send.assert_not_awaited()

    async def test_readback_identity_change_is_uncertain(self):
        entry=self.entry()
        with patch("subscription_devices.read_registry",new_callable=AsyncMock) as read, \
             patch("subscription_devices.active_target",side_effect=[IDENTITY,None]), \
             patch("subscription_devices.json_reply",new_callable=AsyncMock) as send:
            read.side_effect=[(5,[entry]),(5,[])]
            self.assertEqual(await d.remove_once(object(),"unused",1,2,IDENTITY,12,entry["stamp"]),"unknown")
            send.assert_awaited_once()

    async def test_unauthorized_mutation_cannot_open_panel(self):
        from contextlib import nullcontext
        with patch("subscription_renewal.renewal_lock",return_value=nullcontext()), \
             patch("subscription_devices.active_target",return_value=None), \
             patch("httpx.AsyncClient") as http:
            self.assertEqual(await d.remove("unused",1,2,12,self.entry()["stamp"]),"stale")
            http.assert_not_called()
