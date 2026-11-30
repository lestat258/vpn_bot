import asyncio
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock
from pathlib import Path
from decimal import Decimal
from refund_fulfillment import (
    record_canceled, record_refund, scope, claim_cancel, drain_refunds,
    receipt_cancellation, cancel_and_confirm, reconcile_refund
)
import test_tax_fulfillment

# Reuse actual schema fixture without inheriting its test cases.
class RefundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_tax_fulfillment.TaxTests.asyncSetUp(self)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payments SET id=8,created_at='2026-11-26 12:16:00' WHERE payment_id='new'")
            db.execute("ALTER TABLE payments ADD COLUMN origin TEXT DEFAULT 'native'")
            db.execute("UPDATE payments SET origin='historical' WHERE payment_id='old'")
        self.cancels = 0

    async def cleanup(self):
        self.tmp.cleanup()

    def state(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT refund_state,tax_state FROM payment_processing WHERE payment_id='new'").fetchone()

    def paid(self):
        from payment_ledger import PaymentLedger
        from tax_fulfillment import claim, complete
        ledger = PaymentLedger(self.path)
        self.assertEqual(ledger.claim("new"), "claimed")
        ledger.complete("new", 1)
        self.assertIsNotNone(claim(self.path,"new"))
        complete(self.path,"new",100,Decimal("1"),"test","receipt-1","https://example.invalid")

    async def verifier(self, pid):
        return pid == "new"

    async def canceler(self, path, uid, amount):
        self.assertEqual(uid,"receipt-1")
        self.assertEqual(amount,Decimal("1"))
        self.cancels += 1

    async def test_cancel_and_repeat(self):
        self.assertEqual(record_canceled(self.path,"new"),"done")
        self.assertEqual(record_canceled(self.path,"new"),"done")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM payments WHERE payment_id='new'").fetchone()[0],"canceled")

    async def test_historical_is_immutable(self):
        self.assertEqual(scope(self.path,"old"),"historical")
        self.assertEqual(record_refund(self.path,"old",1),"ignored")
        self.assertEqual(record_canceled(self.path,"old"),"ignored")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT refund_state,tax_state FROM payment_processing WHERE payment_id='old'").fetchone(),("none","not_started"))

    async def test_full_refund_and_replay(self):
        self.paid()
        self.assertEqual(record_refund(self.path,"new",1),"full_queued")
        await asyncio.gather(*(drain_refunds(self.path,self.verifier,canceler=self.canceler) for _ in range(4)))
        self.assertEqual(self.state(),("full_done","canceled"))
        self.assertEqual(record_refund(self.path,"new",1),"full_done")
        await drain_refunds(self.path,self.verifier,canceler=self.canceler)
        self.assertEqual(self.cancels,1)

    async def test_partial_then_full_held(self):
        self.paid()
        self.assertEqual(record_refund(self.path,"new","0.50"),"partial_review")
        self.assertEqual(record_refund(self.path,"new",1),"full_review")
        await drain_refunds(self.path,self.verifier,canceler=self.canceler)
        self.assertEqual(self.cancels,0)

    async def test_refund_of_queued_receipt_requires_review(self):
        from tax_fulfillment import queue_verified, queued_ids, claim
        queue_verified(self.path,"new")
        self.assertEqual(queued_ids(self.path),["new"])
        self.assertEqual(record_refund(self.path,"new",1),"full_review")
        self.assertEqual(self.state(),("full_review","needs_review"))
        self.assertEqual(queued_ids(self.path),[])
        self.assertIsNone(claim(self.path,"new"))
        self.assertEqual(record_refund(self.path,"new",1),"full_review")

    async def test_partial_refund_of_queued_receipt_requires_review(self):
        from tax_fulfillment import queue_verified, queued_ids
        queue_verified(self.path,"new")
        self.assertEqual(record_refund(self.path,"new","0.50"),"partial_review")
        self.assertEqual(self.state(),("partial_review","needs_review"))
        self.assertEqual(queued_ids(self.path),[])

    async def test_refund_before_receipt(self):
        self.assertEqual(record_refund(self.path,"new",1),"full_review")
        from payment_ledger import PaymentLedger
        self.assertEqual(PaymentLedger(self.path).claim("new"),"held")
        self.assertEqual(self.state(),("full_review","not_started"))

    async def test_uncertain_cancellation_never_repeated(self):
        self.paid()
        record_refund(self.path,"new",1)
        async def fail(*args):
            self.cancels += 1
            raise TimeoutError()
        await drain_refunds(self.path,self.verifier,canceler=fail)
        await drain_refunds(self.path,self.verifier,canceler=self.canceler)
        self.assertEqual(self.cancels,1)
        self.assertEqual(self.state(),("full_review","done"))

    async def test_crash_after_claim_never_repeated(self):
        self.paid()
        record_refund(self.path,"new",1)
        self.assertIsNotNone(claim_cancel(self.path,"new"))
        await drain_refunds(self.path,self.verifier,canceler=self.canceler)
        self.assertEqual(self.state(),("full_processing","done"))
        self.assertEqual(self.cancels,0)

    def receipt_data(self, cancellation=None):
        return {"receiptId":"receipt-1","inn":"123456789012",
                "totalAmount":1,"cancellationInfo":cancellation}

    def mock_client(self, before, after):
        client = Mock()
        client.receipt.return_value.json = AsyncMock(side_effect=[before,after])
        client.income.return_value.cancel = AsyncMock(return_value={"unrelated":True})
        client.income.return_value.http._handle_401_response = AsyncMock()
        return client

    async def test_confirmation_requires_uuid_and_reason(self):
        good = self.receipt_data({"comment":"Возврат средств"})
        self.assertEqual(receipt_cancellation(good,"receipt-1",Decimal("1"),"123456789012"),
                         {"comment":"Возврат средств"})
        for bad in ({**good,"receiptId":"other"}, {**good,"totalAmount":2},
                    {**good,"inn":"999999999999"}, {"receiptId":"receipt-1"}):
            with self.assertRaises((RuntimeError, ValueError)):
                receipt_cancellation(bad,"receipt-1",Decimal("1"),"123456789012")

    async def test_authenticated_read_before_and_after(self):
        client = self.mock_client(self.receipt_data(),
                                  self.receipt_data({"comment":"Возврат средств"}))
        await cancel_and_confirm(client,"receipt-1",Decimal("1"),"123456789012","refund",delays=(0,))
        self.assertEqual(client.receipt.return_value.json.await_count,2)
        client.income.return_value.cancel.assert_awaited_once_with("receipt-1","refund")
        self.assertIsNone(await client.income.return_value.http._handle_401_response())

    async def test_previously_canceled_never_posted(self):
        client = self.mock_client(self.receipt_data({"comment":"Возврат средств"}), self.receipt_data())
        with self.assertRaises(RuntimeError):
            await cancel_and_confirm(client,"receipt-1",Decimal("1"),"123456789012","refund",delays=(0,))
        client.income.return_value.cancel.assert_not_awaited()

    async def test_missing_or_wrong_confirmation_never_reposted(self):
        for result in (None, {}, {"comment":"Чек сформирован ошибочно"}, {"unknown":"value"}):
            client = self.mock_client(self.receipt_data(),self.receipt_data(result))
            with self.assertRaises(RuntimeError):
                await cancel_and_confirm(client,"receipt-1",Decimal("1"),"123456789012","refund",delays=(0,))
            client.income.return_value.cancel.assert_awaited_once()

    async def test_post_timeout_then_confirmed_by_get(self):
        client = self.mock_client(self.receipt_data(),
                                  self.receipt_data({"comment":"Возврат средств"}))
        client.income.return_value.cancel.side_effect = TimeoutError()
        await cancel_and_confirm(client,"receipt-1",Decimal("1"),"123456789012","refund",delays=(0,))
        self.assertEqual(client.receipt.return_value.json.await_count,2)
        self.assertEqual(client.income.return_value.http.timeout,90.0)
        client.income.return_value.cancel.assert_awaited_once()

    async def test_post_timeout_get_retries_only(self):
        client = self.mock_client(self.receipt_data(),self.receipt_data())
        client.income.return_value.cancel.side_effect = TimeoutError()
        client.receipt.return_value.json.side_effect = [
            self.receipt_data(), TimeoutError(), self.receipt_data(),
            self.receipt_data({"comment":"Возврат средств"})]
        await cancel_and_confirm(client,"receipt-1",Decimal("1"),"123456789012","refund",delays=(0,0,0))
        self.assertEqual(client.receipt.return_value.json.await_count,4)
        client.income.return_value.cancel.assert_awaited_once()

    async def test_post_timeout_active_no_replay(self):
        client = self.mock_client(self.receipt_data(),self.receipt_data())
        client.income.return_value.cancel.side_effect = TimeoutError()
        with self.assertRaises(RuntimeError):
            await cancel_and_confirm(client,"receipt-1",Decimal("1"),"123456789012","refund",delays=(0,))
        client.income.return_value.cancel.assert_awaited_once()

    async def test_precheck_timeout_never_posts(self):
        client = self.mock_client(TimeoutError(), self.receipt_data())
        with self.assertRaises(TimeoutError):
            await cancel_and_confirm(client,"receipt-1",Decimal("1"),"123456789012","refund",delays=(0,))
        client.income.return_value.cancel.assert_not_awaited()

    async def test_read_only_reconciliation(self):
        self.paid()
        record_refund(self.path,"new",1)
        self.assertIsNotNone(claim_cancel(self.path,"new"))
        checker = AsyncMock(return_value=False)
        self.assertFalse(await reconcile_refund(self.path,"new",self.verifier,checker=checker))
        self.assertEqual(self.state(),("full_processing","done"))
        checker.return_value = True
        self.assertTrue(await reconcile_refund(self.path,"new",self.verifier,checker=checker))
        self.assertEqual(self.state(),("full_done","canceled"))
        self.assertFalse(await reconcile_refund(self.path,"old",self.verifier,checker=checker))
        self.assertEqual(checker.await_count,2)

    async def test_native_origin_independent_of_date_and_id(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payments SET id=1,created_at='2000-01-01' WHERE payment_id='new'")
        self.assertEqual(scope(self.path,"new"),"new")


    async def test_imported_recent_order_cannot_be_replayed(self):
        from payment_ledger import PaymentLedger
        from tax_fulfillment import queue_verified, claim, queued_ids
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payments SET origin='historical',id=99,created_at='2099-01-01' WHERE payment_id='new'")
        self.assertEqual(scope(self.path,"new"),"historical")
        self.assertEqual(PaymentLedger(self.path).claim("new"),"legacy")
        queue_verified(self.path,"new")
        self.assertEqual(queued_ids(self.path),[])
        self.assertEqual(record_refund(self.path,"new",1),"ignored")
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM payment_processing WHERE payment_id='new'").fetchone())
            db.execute("INSERT INTO payment_processing(payment_id,payment_state,tax_state) VALUES('new','verified','queued')")
        self.assertIsNone(claim(self.path,"new"))
        self.assertEqual(queued_ids(self.path),[])

    async def test_explicit_legacy_marker_overrides_native(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payment_processing(payment_id,is_legacy) VALUES('new',1)")
        self.assertEqual(scope(self.path,"new"),"historical")


class PaymentOriginUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=str(Path(self.tmp.name)/"origin.db")
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,tariff_id INTEGER,amount_rub REAL,status TEXT,created_at TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER,vpn_state TEXT,tax_state TEXT,refund_state TEXT);
            """)

    def upgrade(self):
        from payment_origin import ensure_schema
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            ensure_schema(db)

    def test_clean_install_low_id_and_explicit_import(self):
        self.upgrade()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments(id,payment_id,tariff_id,amount_rub,status,created_at) VALUES(1,'native',1,10,'pending','2000-01-01')")
            db.execute("INSERT INTO payments VALUES(2,'import',1,10,'paid','2099-01-01','historical')")
        self.assertEqual(scope(self.path,"native"),"new")
        self.assertEqual(scope(self.path,"import"),"historical")
        self.upgrade()
        self.assertEqual(scope(self.path,"native"),"new")

    def test_upgrade_preserves_registered_deposit_and_quarantines_unknown_history(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                INSERT INTO payments VALUES(1,'old',1,10,'paid','2099-01-01'),(2,'deposit',0,10,'paid','2000-01-01');
                CREATE TABLE balance_deposit_orders(payment_id TEXT PRIMARY KEY);
                INSERT INTO balance_deposit_orders VALUES('deposit');
            """)
        self.upgrade()
        self.assertEqual(scope(self.path,"old"),"historical")
        self.assertEqual(scope(self.path,"deposit"),"new")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM payments").fetchone()[0],2)

    def test_upgrade_refuses_unknown_pending(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments VALUES(1,'open',1,10,'pending','2099-01-01')")
        with self.assertRaises(RuntimeError):
            self.upgrade()
        with sqlite3.connect(self.path) as db:
            self.assertNotIn("origin",{r[1] for r in db.execute("PRAGMA table_info(payments)")})
        self.assertEqual(scope(self.path,"open"),"historical")

    def test_upgrade_refuses_unclassified_queued_receipt(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments VALUES(1,'open',1,10,'paid','2099-01-01')")
            db.execute("INSERT INTO payment_processing VALUES('open',0,'done','queued','none')")
        with self.assertRaises(RuntimeError):
            self.upgrade()
