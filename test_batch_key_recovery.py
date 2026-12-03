import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
from batch_key_recovery import preview,apply,MAX_BATCH

class BatchTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        sqlite3.connect(self.path).close()
        self.factory=Mock()
        self.a=self.plan(1)
        self.b=self.plan(2)
        self.batch={"action":"batch_recover","plans":[self.a,self.b],"excluded":[],"remaining":0}
        self.fact=(None,None,(0,0),0,None,{"used_bytes":0})

    def plan(self,sid):
        return {"action":"recover","sid":sid,"owner":42,"receipt":{"fingerprint":str(sid)}}

    def test_preview_filters_and_bounds(self):
        with patch("batch_key_recovery.inventory",return_value=[(n,42) for n in range(1,14)]),\
             patch("batch_key_recovery.facts",side_effect=[ValueError(),(None,None,(1024,1),1,None,{"used_bytes":1})]+[self.fact]*11),\
             patch("sync_admin.preview",side_effect=lambda path,action,sid,factory:self.plan(sid)):
            result=preview(self.path,self.factory)
        self.assertEqual(len(result["plans"]),MAX_BATCH)
        self.assertEqual(result["excluded"],[1,2])
        self.assertEqual(result["remaining"],1)

    def test_gate_off_no_writes(self):
        with patch("batch_key_recovery.activated",return_value=False),patch("sync_admin.apply") as fn:
            self.assertIn("не разрешено",apply(self.path,self.batch,self.factory))
            fn.assert_not_called()

    def test_changed_receipt_blocks_entire_batch(self):
        with patch("batch_key_recovery.activated",return_value=True),\
             patch("batch_key_recovery.facts",return_value=self.fact),\
             patch("sync_admin.preview",side_effect=[self.a,self.plan(3)]),patch("sync_admin.apply") as fn:
            self.assertIn("Ни один",apply(self.path,self.batch,self.factory))
            fn.assert_not_called()

    def test_success_and_stop_on_review(self):
        for results,count in ((["MISSING_RESTORED","MISSING_RESTORED"],2),
                              (["MISSING_RESTORE_REVIEW"],1)):
            with patch("batch_key_recovery.activated",return_value=True),\
                 patch("batch_key_recovery.facts",return_value=self.fact),\
                 patch("sync_admin.preview",side_effect=[self.a,self.b]),\
                 patch("sync_admin.apply",side_effect=results) as fn:
                message=apply(self.path,self.batch,self.factory)
                self.assertEqual(fn.call_count,count)
                self.assertIn("Восстановлено: "+("2" if count==2 else "0"),message)

    def test_duplicate_plan_rejected(self):
        self.batch["plans"]=[self.a,self.a]
        with self.assertRaises(ValueError):apply(self.path,self.batch,self.factory)
