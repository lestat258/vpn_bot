import unittest
from unittest.mock import patch,AsyncMock,Mock
from contextlib import nullcontext
import device_migration as m


def records(n,limit=0,blocked=0):
    return limit,[{"id":i+1,"stamp":f"{i:016x}","blocked":i>=n}
                   for i in range(n+blocked)]


class MigrationTests(unittest.TestCase):
    def test_preview_protects_custom_empty_full_and_blocked(self):
        for data,expected in [(records(1),"candidate"),(records(4,blocked=3),"candidate"),
                (records(0),"no_devices"),(records(5),"full_or_over"),(records(6),"full_or_over"),
                (records(2,5),"already"),(records(2,10),"custom"),(records(2,3),"custom")]:
            with self.subTest(data=data):
                self.assertEqual(m.decision(data),expected)

    def test_refuses_unverified_registration(self):
        with self.assertRaises(ValueError):
            m.decision((0,[{"id":1,"stamp":None,"blocked":False}]))

    def test_guard_rejects_production(self):
        with self.assertRaises(ValueError):
            m.lab_guard("/var/lib/vpn4us/data/data.db")
        with patch("device_migration.lab_http_allowed",return_value=False):
            with self.assertRaises(ValueError):
                m.lab_guard(m.LAB_PATH)

    def test_one_mutation_and_identity_preservation(self):
        ident=("lab-email","uuid","subid",m.LAB_PANEL,"token")
        old=({"id":1},(1,),ident,{"limitHwid":0,"expiryTime":123,"limitIp":3},100,records(2))
        good=({"id":1},(1,),ident,{"limitHwid":5,"expiryTime":123,"limitIp":3},101,records(2,5))
        changed=({"id":1},(1,),ident,{"limitHwid":5,"expiryTime":124,"limitIp":3},101,records(2,5))
        lost=({"id":1},(1,),ident,{"limitHwid":5,"expiryTime":123,"limitIp":3},101,records(1,5))
        for after in (good,changed,lost):
            api=Mock()
            api._request.return_value=None
            with patch("device_migration.lab_guard"),patch("device_migration.renewal_lock",return_value=nullcontext()),patch("device_migration.snapshot",side_effect=[old,after]),patch("device_migration.XUIClient",return_value=api):
                if after is good:
                    self.assertEqual(m.migrate_lab(m.LAB_PATH,1,1)["preserved"],2)
                else:
                    with self.assertRaises(ValueError):
                        m.migrate_lab(m.LAB_PATH,1,1)
                api._request.assert_called_once_with("POST","/panel/api/clients/bulkAdjust",{"emails":["lab-email"],"limitHwid":5},retries=1)

    def test_full_registry_never_written(self):
        ident=("lab-email","uuid","subid",m.LAB_PANEL,"token")
        old=({"id":1},(1,),ident,{"limitHwid":0},100,records(6))
        with patch("device_migration.lab_guard"),patch("device_migration.renewal_lock",return_value=nullcontext()),patch("device_migration.snapshot",return_value=old),patch("device_migration.XUIClient") as api:
            with self.assertRaises(ValueError):
                m.migrate_lab(m.LAB_PATH,1,1)
            api.assert_not_called()
