import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch

import device_rollout_apply as r


def record(limit=0,count=1,expiry=123):
    return ({"id":1},(92,),("test-email","uuid","subid","https://example.invalid","secret"),
            {"limitHwid":limit,"expiryTime":expiry,"limitIp":3},100,
            (limit,[{"id":i+1,"stamp":str(i),"blocked":False} for i in range(count)]))


class RolloutApplyTests(unittest.TestCase):
    def test_exact_write_and_preservation(self):
        for after,wanted in ((record(5),"done"),(record(5,0),"review"),(record(5,expiry=124),"review")):
            with self.subTest(wanted=wanted),tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"data.db"
                sqlite3.connect(path).close()
                api=Mock()
                read=Mock(side_effect=[record(),record(),after])
                result=r.apply_one(path,1,11,read=read,api_factory=Mock(return_value=api))
                self.assertEqual(result[0],wanted)
                api._request.assert_called_once_with("POST","/panel/api/clients/bulkAdjust",{"emails":["test-email"],"limitHwid":5},retries=1)
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("SELECT state FROM device_rollout_journal").fetchone()[0],wanted)
                    self.assertNotIn("secret",str(db.execute("SELECT * FROM device_rollout_journal").fetchall()))
                if wanted=="review":
                    factory=Mock()
                    with self.assertRaises(ValueError):
                        r.apply_one(path,1,11,read=Mock(return_value=record()),api_factory=factory)
                    factory.assert_not_called()
                    # A review for one subscription must not block other keys.
                    other=lambda row: ({"id":2},*row[1:])
                    self.assertEqual(r.apply_one(path,2,11,read=Mock(side_effect=[
                        other(record()),other(record()),other(record(5))]),api_factory=Mock(return_value=Mock())),("done",1))

    def test_rollout_invalidates_obsolete_snapshot_before_remote_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"data.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE active_key_snapshots(subscription_id INTEGER PRIMARY KEY)")
                db.execute("INSERT INTO active_key_snapshots VALUES(1),(2)")
            api=Mock()
            def post(*args,**kwargs):
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("SELECT subscription_id FROM active_key_snapshots").fetchall(),[(2,)])
                return {"success":True}
            api._request.side_effect=post
            result=r.apply_one(path,1,11,read=Mock(side_effect=[record(),record(),record(5)]),api_factory=Mock(return_value=api))
            self.assertEqual(result,("done",1))

    def test_registry_change_before_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"data.db"
            sqlite3.connect(path).close()
            factory=Mock()
            self.assertEqual(r.apply_one(path,1,11,read=Mock(side_effect=[record(),record(count=2)]),api_factory=factory),("review",None))
            factory.assert_not_called()

    def test_ineligible_never_written(self):
        for state in (record(count=0),record(count=5),record(5),record(10)):
            with self.subTest(state=state),tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"data.db"
                sqlite3.connect(path).close()
                factory=Mock()
                with self.assertRaises(ValueError):
                    r.apply_one(path,1,11,read=Mock(return_value=state),api_factory=factory)
                factory.assert_not_called()

    def test_explicit_scope_and_feature_flag(self):
        targets=[(1,11,None),(2,22,"exempt"),(3,33,None)]
        with patch("device_rollout_apply.inventory",return_value=({"hwid_new_keys":"5"},targets)):
            self.assertEqual(r.selected("db",[1,3]),[(1,11),(3,33)])
            for ids in ([],[1,1],[2],[4]):
                with self.assertRaises(ValueError):
                    r.selected("db",ids)
        with patch("device_rollout_apply.inventory",return_value=({},targets)):
            with self.assertRaises(ValueError):
                r.selected("db",[1])

    def test_lost_reply_is_read_back_without_retry(self):
        for after,wanted in ((record(5),"done"),(record(),"review")):
            with self.subTest(wanted=wanted),tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"data.db"
                sqlite3.connect(path).close()
                api=Mock()
                api._request.side_effect=TimeoutError()
                result=r.apply_one(path,1,11,read=Mock(side_effect=[record(),record(),after]),api_factory=Mock(return_value=api))
                self.assertEqual(result[0],wanted)
                self.assertEqual(api._request.call_count,1)

    def test_individual_plan_and_shared_journal(self):
        for old,desired in ((5,10),(10,5)):
            with self.subTest(old=old),tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"data.db"
                sqlite3.connect(path).close()
                row=record(old,2)
                k,ids,identity,client,used,data=row
                view={"id":1,"owner":11,"lab":False,"production":True,
                      "limit":old,"registered":2,"decision":r.decision(data),
                      "fingerprint":r.fingerprint(1,11,identity,ids,client,data)}
                plan=r.prepare_limit(view,str(desired))
                api=Mock()
                with patch("device_rollout_apply.production_allowed",return_value=True):
                    result=r.apply_one(path,1,11,plan=plan,
                        read=Mock(side_effect=[row,row,record(desired,2)]),api_factory=Mock(return_value=api))
                self.assertEqual(result,("done",2))
                api._request.assert_called_once_with("POST","/panel/api/clients/bulkAdjust",{"emails":["test-email"],"limitHwid":desired},retries=1)
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("SELECT old_limit,new_limit,state FROM device_rollout_journal").fetchone(),(old,desired,"done"))

    def test_individual_stale_or_wrong_environment_no_post(self):
        row=record(5,2)
        k,ids,identity,client,used,data=row
        view={"id":1,"owner":11,"lab":False,"production":True,
              "limit":5,"registered":2,"decision":"already",
              "fingerprint":r.fingerprint(1,11,identity,ids,client,data)}
        plan=r.prepare_limit(view,"10")
        for allowed,actual in ((False,row),(True,record(5,3))):
            with tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"data.db"
                sqlite3.connect(path).close()
                factory=Mock()
                with patch("device_rollout_apply.production_allowed",return_value=allowed):
                    with self.assertRaises(ValueError):
                        r.apply_one(path,1,11,plan=plan,read=Mock(return_value=actual),api_factory=factory)
                factory.assert_not_called()

    def test_stable_edit_does_not_activate_unlimited_or_trim(self):
        view={"id":1,"owner":11,"lab":False,"production":True,
              "limit":0,"registered":2,"decision":"candidate","fingerprint":"a"*64}
        for v,raw in ((view,"5"),({**view,"limit":10,"registered":5},"5"),
                      ({**view,"limit":5},"0")):
            with self.assertRaises(ValueError):
                r.prepare_limit(v,raw)
