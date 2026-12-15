import unittest
import sqlite3
import tempfile
from pathlib import Path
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
            with tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"test.db"
                sqlite3.connect(path).close()
                with patch("device_migration.lab_guard"),patch("device_migration.snapshot",side_effect=[old,old,old,after]),patch("device_migration.XUIClient",return_value=api):
                    if after is good:
                        self.assertEqual(m.migrate_lab(path,1,1),{"old_limit":0,"new_limit":5,"preserved":2,"registered":2})
                    else:
                        with self.assertRaises(ValueError):
                            m.migrate_lab(path,1,1)
                    api._request.assert_called_once_with("POST","/panel/api/clients/bulkAdjust",{"emails":["lab-email"],"limitHwid":5},retries=1)
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("SELECT state FROM device_rollout_journal").fetchone()[0],
                                     "done" if after is good else "review")

    def test_full_registry_never_written(self):
        ident=("lab-email","uuid","subid",m.LAB_PANEL,"token")
        old=({"id":1},(1,),ident,{"limitHwid":0},100,records(6))
        with patch("device_migration.lab_guard"),patch("device_migration.snapshot",return_value=old),patch("device_migration.XUIClient") as api:
            with self.assertRaises(ValueError):
                m.migrate_lab(m.LAB_PATH,1,1)
            api.assert_not_called()


class IndividualLimitTests(unittest.TestCase):
    def view(self, **kw):
        return dict(id=94,owner=1,lab=True,limit=5,registered=1,decision="already",
                    fingerprint="a"*64,**{}) | kw

    def test_only_confirmed_lab_changes(self):
        for raw in ("", "0", "1", "5", "101", "-1", "5.5", "１２", None):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    m.prepare_limit(self.view(),raw)
        self.assertEqual(m.prepare_limit(self.view(),"10")["desired"],10)
        self.assertEqual(m.prepare_limit(self.view(limit=10,registered=2),"5")["desired"],5)
        with self.assertRaises(ValueError):
            m.prepare_limit(self.view(limit=10,registered=5),"5")
        with self.assertRaises(ValueError):
            m.prepare_limit(self.view(lab=False),"10")

    def test_activation_only_verified_candidate(self):
        self.assertEqual(m.prepare_limit(self.view(limit=0,decision="candidate"),"5")["desired"],5)
        for state in ("no_devices","full_or_over","custom"):
            with self.subTest(state=state):
                with self.assertRaises(ValueError):
                    m.prepare_limit(self.view(limit=0,decision=state),"5")
        with self.assertRaises(ValueError):
            m.prepare_limit(self.view(limit=0,decision="candidate"),"10")

    def test_stale_confirmation_never_contacts_mutation_api(self):
        plan=m.prepare_limit(self.view(),"10")
        ident=("lab-email","uuid","subid",m.LAB_PANEL,"token")
        old=({"id":94},(1,),ident,{"limitHwid":5},100,records(1,5))
        with patch("device_migration.lab_guard"),patch("device_rollout_apply.renewal_lock",return_value=nullcontext()),patch("device_migration.snapshot",return_value=old),patch("device_migration.XUIClient") as api:
            with self.assertRaises(ValueError):
                m.apply_lab_plan(m.LAB_PATH,plan)
            api.assert_not_called()

    def test_lab_edit_journal_and_no_replay_after_uncertainty(self):
        import hashlib,json,sqlite3,tempfile
        from pathlib import Path
        key={"id":94}
        ids=(1,)
        identity=("lab-email","uuid","subid",m.LAB_PANEL,"token")
        before={"limitHwid":5,"expiryTime":123,"limitIp":3}
        data=records(1,5)
        stamp=hashlib.sha256(json.dumps([94,1,identity[:3],ids,m.stable(before),sorted(m.device_set(data))],
            sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()
        view=self.view(fingerprint=stamp)
        plan=m.prepare_limit(view,"10")
        old=(key,ids,identity,before,100,data)
        good=(key,ids,identity,{**before,"limitHwid":10},101,records(1,10))
        bad=(key,ids,identity,{**before,"limitHwid":10},101,records(0,10))
        for after,wanted in ((good,"done"),(bad,"review")):
            with self.subTest(wanted=wanted),tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"test.db"
                sqlite3.connect(path).close()
                api=Mock()
                api._request.return_value=None
                with patch("device_migration.lab_guard"),patch("device_migration.snapshot",side_effect=[old,old,after]),patch("device_migration.XUIClient",return_value=api):
                    self.assertEqual(m.apply_lab_plan(path,plan),wanted)
                    api._request.assert_called_once_with("POST","/panel/api/clients/bulkAdjust",{"emails":["lab-email"],"limitHwid":10},retries=1)
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("SELECT state FROM device_rollout_journal").fetchone()[0],wanted)
                if wanted=="review":
                    with patch("device_migration.lab_guard"),patch("device_migration.snapshot",return_value=old),patch("device_migration.XUIClient") as again:
                        with self.assertRaises(ValueError):
                            m.apply_lab_plan(path,plan)
                        again.assert_not_called()

    def test_new_registration_between_preview_and_write_holds_without_post(self):
        import hashlib,json,sqlite3,tempfile
        from pathlib import Path
        key={"id":94}
        ids=(1,)
        identity=("lab-email","uuid","subid",m.LAB_PANEL,"token")
        before={"limitHwid":10,"expiryTime":123,"limitIp":3}
        data=records(2,10)
        stamp=hashlib.sha256(json.dumps([94,1,identity[:3],ids,m.stable(before),sorted(m.device_set(data))],
            sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()
        view=self.view(fingerprint=stamp,limit=10,registered=2)
        plan=m.prepare_limit(view,"5")
        old=(key,ids,identity,before,100,data)
        changed=(key,ids,identity,before,100,records(3,10))
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.db"
            sqlite3.connect(path).close()
            with patch("device_migration.lab_guard"),patch("device_migration.snapshot",side_effect=[old,changed]),patch("device_migration.XUIClient") as api:
                self.assertEqual(m.apply_lab_plan(path,plan),"review")
                api.assert_not_called()
