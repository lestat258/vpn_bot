import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from provider_reconciliation import reconcile_batch,batch_snapshot


class ProviderBatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT,telegram_id INTEGER,tariff_id INTEGER,
                amount_rub REAL,status TEXT,origin TEXT);
            CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER,refund_state TEXT,
                payment_state TEXT,vpn_state TEXT,tax_state TEXT);
            INSERT INTO payments VALUES(1,'p1',42,1,100,'paid','native'),(2,'p2',42,1,100,'paid','native'),
                (3,'old',42,1,100,'paid','historical'),(4,'free',42,1,0,'paid','native'),
                (5,'p5',42,1,100,'paid','native');
            INSERT INTO payment_processing VALUES('p1',0,'none','verified','done','done'),
                ('p2',0,'partial_review','verified','done','done'),('p5',1,'none','verified','done','done');
            """)
    def reply(self,pid):
        return {"id":pid,"status":"succeeded","paid":True,
            "amount":{"currency":"RUB","value":"100.00"},"metadata":{"telegram_id":"42","tariff_id":"1"},
            "refunded_amount":{"currency":"RUB","value":"0.00" if pid=="p1" else "10.00"}}

    async def test_native_scope_and_no_writes(self):
        async def provider(path,pid):
            return self.reply(pid)
        before=self.path.read_bytes()
        mock=AsyncMock(side_effect=provider)
        result=await reconcile_batch(self.path,provider=mock)
        self.assertEqual((result["eligible"],result["excluded"]),(2,2))
        self.assertEqual([r["state"] for r in result["rows"]],["match","review"])
        self.assertEqual(mock.await_count,2)
        self.assertEqual(before,self.path.read_bytes())

    async def test_wrong_owner_and_no_network_after_failure(self):
        data=self.reply("p1")
        data["metadata"]["telegram_id"]="99"
        provider=AsyncMock(side_effect=[data,TimeoutError()])
        result=await reconcile_batch(self.path,provider=provider)
        self.assertEqual([r["state"] for r in result["rows"]],["review","unavailable"])
        provider=AsyncMock(side_effect=TimeoutError())
        result=await reconcile_batch(self.path,provider=provider)
        self.assertEqual(result["unavailable"],2)
        self.assertEqual(provider.await_count,1)

    async def test_partial_refund_evidence_and_disagreement(self):
        from refund_evidence import record
        with sqlite3.connect(self.path) as db:
            record(db,"p2","10.00",100)
        provider=AsyncMock(side_effect=lambda path,pid:self.reply(pid))
        result=await reconcile_batch(self.path,provider=provider)
        self.assertEqual(result["rows"][1]["local_refund_rub"],10)
        self.assertIn("Сумма частичного возврата подтверждена",result["rows"][1]["reason"])
        with sqlite3.connect(self.path) as db:
            record(db,"p2","20.00",100)
        result=await reconcile_batch(self.path,provider=provider)
        self.assertIn("Сумма возврата расходится",result["rows"][1]["reason"])

    async def test_changed_local_order_is_never_matched(self):
        async def changed(path,pid):
            if pid=="p1":
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE payments SET status='pending' WHERE id=1")
            return self.reply(pid)
        result=await reconcile_batch(self.path,provider=changed)
        self.assertEqual(result["rows"][0]["state"],"changed")

    def test_bounded_cursor(self):
        with sqlite3.connect(self.path) as db:
            db.executemany("INSERT INTO payments VALUES(?,?,42,1,100,'paid','native')",[(i,"p"+str(i)) for i in range(6,30)])
        rows,more,total,excluded=batch_snapshot(self.path)
        self.assertEqual(len(rows),10)
        self.assertTrue(more)
        later,_,_,_=batch_snapshot(self.path,rows[-1]["id"])
        self.assertTrue(all(r["id"]>rows[-1]["id"] for r in later))
        with self.assertRaises(ValueError):
            batch_snapshot(self.path,-1)


if __name__=="__main__":
    unittest.main()
