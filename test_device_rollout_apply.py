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
                        r.apply_one(path,2,11,read=Mock(return_value=record()),api_factory=factory)
                    factory.assert_not_called()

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
