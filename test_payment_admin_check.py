import sqlite3
import unittest
from unittest.mock import AsyncMock
from decimal import Decimal
from payment_admin_check import check_order,provider_state
from payment_admin_view import load_journal,display_date
import test_payment_admin_view

class CheckTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture=test_payment_admin_view.JournalTests()
        fixture.setUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.path=fixture.path
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE tax_receipts(payment_id TEXT,receipt_uuid TEXT,amount REAL,user_id INTEGER)")
            db.execute("INSERT INTO tax_receipts VALUES ('refund','receipt1',1,1)")
        self.provider=AsyncMock(return_value={
            "id":"refund","status":"succeeded","paid":True,"amount":{"currency":"RUB","value":"1.00"},
            "metadata":{"telegram_id":"1","tariff_id":"1"},
            "refunded_amount":{"currency":"RUB","value":"1.00"}})
        self.fiscal=AsyncMock(return_value="refund")

    async def check(self,order=9):
        return await check_order(self.path,order,provider=self.provider,fiscal=self.fiscal)

    async def test_confirmed_refund_no_changes(self):
        before=self.path.read_bytes()
        d=await self.check()
        labels={x["label"]:x["value"] for x in d["lines"]}
        self.assertEqual(labels["Возвращено в ЮKassa"],"1.00 ₽")
        self.assertEqual(labels["ФНС"],"Аннулирован: возврат средств")
        self.assertEqual(before,self.path.read_bytes())

    async def test_historical_and_free_never_contact_api(self):
        for order in (1,12,999):
            await self.check(order)
        self.provider.assert_not_awaited()
        self.fiscal.assert_not_awaited()

    async def test_wrong_payment_identity(self):
        self.provider.return_value["id"]="wrong"
        d=await self.check()
        self.assertIn("Не удалось подтвердить данные",[x["value"] for x in d["lines"]])

    async def test_missing_receipt_does_not_claim_no_income(self):
        d=await self.check(8)
        self.fiscal.assert_not_awaited()
        self.assertTrue(any("не подтверждено" in x["value"] for x in d["lines"]))

    async def test_matching_pending_order_is_normal(self):
        self.provider.return_value.update(id="pending", status="pending", paid=False)
        self.provider.return_value.pop("refunded_amount")
        before = self.path.read_bytes()
        result = await self.check(8)
        self.assertTrue(result["ok"])
        self.assertIn("Счёт ожидает оплаты", result["summary"])
        self.fiscal.assert_not_awaited()
        self.assertEqual(before, self.path.read_bytes())

    async def test_pending_order_with_unexpected_refund_still_warns(self):
        self.provider.return_value.update(id="pending", status="pending", paid=False)
        result = await self.check(8)
        self.assertFalse(result["ok"])
        self.assertIn("Расхождение с локальным состоянием возврата",
                      [line["value"] for line in result["lines"]])
        self.fiscal.assert_not_awaited()

    def canceled_response(self):
        return {
            "id": "canceled", "status": "canceled", "paid": False,
            "amount": {"currency": "RUB", "value": "1.00"},
            "metadata": {"telegram_id": "2", "tariff_id": "1"},
        }

    async def test_matching_canceled_order_is_normal(self):
        self.provider.return_value = self.canceled_response()
        before = self.path.read_bytes()
        result = await self.check(10)
        self.assertTrue(result["ok"])
        self.assertIn("Отмена подтверждена", result["summary"])
        self.fiscal.assert_not_awaited()
        self.assertEqual(before, self.path.read_bytes())

    async def test_canceled_order_with_capture_or_fulfillment_still_warns(self):
        self.provider.return_value = self.canceled_response()
        self.provider.return_value["captured_at"] = "2026-11-26T12:00:00Z"
        self.assertFalse((await self.check(10))["ok"])
        del self.provider.return_value["captured_at"]
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET subscription_id=3 WHERE payment_id='canceled'")
        self.assertFalse((await self.check(10))["ok"])
        self.fiscal.assert_not_awaited()

    async def test_mismatched_local_receipt_blocks_fns(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE tax_receipts SET amount=2")
        await self.check()
        self.fiscal.assert_not_awaited()

    async def test_fiscal_unavailable_and_mismatch(self):
        self.fiscal.side_effect=TimeoutError()
        d=await self.check()
        self.assertIn("Не удалось подтвердить состояние чека",[x["value"] for x in d["lines"]])
        self.fiscal.side_effect=None
        self.fiscal.return_value="active"
        d=await self.check()
        self.assertIn("Расхождение с локальным статусом",[x["value"] for x in d["lines"]])

    async def test_mobile_date_and_returned_status(self):
        d=load_journal(self.path,"refund")["payments"][0]
        self.assertEqual(d["payment_display"]["label"],"Возвращён")
        self.assertEqual(d["display_date"],"26.11.2026 15:33:00 МСК")
        self.assertIn("из базы",display_date("2026-11-25 12:00:00",False))



class RenewalReconciliationTests(unittest.TestCase):
    def setUp(self):
        import test_subscription_renewal as fixtures
        from unittest.mock import Mock
        self.f=fixtures.RenewalTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.setup_paid(fixtures.NOW+fixtures.DAY_MS)
        self.path=self.f.path
        self.f.panel.session=Mock()
        self.f.panel.client["uuid"]="12345678-1234-4234-8234-123456789abc"
        self.factory=Mock(return_value=self.f.panel)
        self.data={"id":"pay","status":"succeeded","paid":True,
            "amount":{"currency":"RUB","value":"120.00"},
            "metadata":{"telegram_id":"42","tariff_id":"4","action":"renew","subscription_id":"1"},
            "refunded_amount":{"currency":"RUB","value":"0.00"}}
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                ALTER TABLE subscriptions ADD COLUMN auto_renew INTEGER DEFAULT 0;
                ALTER TABLE subscriptions ADD COLUMN sub_url TEXT;
                UPDATE subscriptions SET sub_url='https://sub.invalid/original';
                CREATE TABLE vpn4us_issue_journal(subscription_id INTEGER,state TEXT,telegram_id INTEGER,
                    server_id INTEGER,email TEXT,client_uuid TEXT,subid TEXT);
                UPDATE subscriptions SET xui_client_uid='12345678-1234-4234-8234-123456789abc' WHERE id=1;
                INSERT INTO vpn4us_issue_journal VALUES(1,'verified',42,2,'test@example.invalid','12345678-1234-4234-8234-123456789abc','sid');
                ALTER TABLE payments ADD COLUMN id INTEGER;
                UPDATE payments SET id=209;
                ALTER TABLE payment_processing ADD COLUMN last_error TEXT;
                ALTER TABLE payment_processing ADD COLUMN updated_at TEXT;
                ALTER TABLE payment_processing ADD COLUMN tax_state TEXT DEFAULT 'done';
                ALTER TABLE payment_processing ADD COLUMN receipt_uuid TEXT DEFAULT 'receipt1';
                CREATE TABLE tax_receipts(payment_id TEXT,receipt_uuid TEXT,amount REAL,user_id INTEGER);
                INSERT INTO tax_receipts VALUES('pay','receipt1',120,42);
            """)

    def simulate(self,*,local_done=False):
        if not local_done:
            with sqlite3.connect(self.path) as db:
                db.execute("""CREATE TRIGGER fail_local BEFORE UPDATE OF end_date ON subscriptions
                    BEGIN SELECT RAISE(ABORT,'simulated crash'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                self.f.paid_renew()
            with sqlite3.connect(self.path) as db:
                db.execute("DROP TRIGGER fail_local")
        else:
            self.f.paid_renew()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET vpn_state='needs_review',last_error='test'")

    def reconcile(self,preview=None):
        from payment_admin_check import reconcile_paid_renewal
        return reconcile_paid_renewal(self.path,209,self.data,
            api_factory=self.factory,expected_preview=preview)

    def states(self):
        with sqlite3.connect(self.path) as db:
            return (db.execute("SELECT status FROM payments").fetchone()[0],
                db.execute("SELECT vpn_state,tax_state,receipt_uuid FROM payment_processing").fetchone(),
                db.execute("SELECT state FROM restricted_paid_renewal_ops").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM tax_receipts").fetchone()[0])

    def test_complete_confirmed_effect_without_panel_write_or_new_receipt(self):
        self.simulate()
        before=self.states()
        preview=self.reconcile()
        self.assertEqual(self.states(),before)
        self.assertEqual(self.f.end(),(self.f.original,3))
        self.reconcile(preview)
        self.assertEqual(self.states(),("paid",("done","done","receipt1"),"local_done",1))
        self.assertEqual(self.f.end(),(preview["target_end"],4))
        self.assertEqual(len(self.f.panel.writes),1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT action,customer_card FROM purchase_admin_outbox").fetchone(),("renew","unconfirmed"))
        with self.assertRaises(ValueError):
            self.reconcile(preview)
        self.assertEqual(len(self.f.panel.writes),1)

    def test_local_done_can_close_ledger_only(self):
        self.simulate(local_done=True)
        end=self.f.end()
        self.reconcile(self.reconcile())
        self.assertEqual(self.f.end(),end)
        self.assertEqual(self.states(),("paid",("done","done","receipt1"),"local_done",1))
        self.assertEqual(len(self.f.panel.writes),1)

    def test_changed_panel_or_refunded_order_is_not_completed(self):
        self.simulate()
        preview=self.reconcile()
        self.f.panel.client["auth"]="changed"
        with self.assertRaises(ValueError):
            self.reconcile(preview)
        self.f.panel.client.pop("auth")
        self.data["refunded_amount"]["value"]="1.00"
        with self.assertRaises(ValueError):
            self.reconcile(preview)
        self.assertEqual(self.states()[0],"pending")
        self.assertEqual(len(self.f.panel.writes),1)

    def test_stale_preview_and_missing_prewrite_evidence_rejected(self):
        self.simulate()
        preview=self.reconcile()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET last_error='changed'")
        with self.assertRaises(ValueError):
            self.reconcile(preview)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE restricted_paid_renewal_ops SET evidence_json=NULL")
        with self.assertRaises(ValueError):
            self.reconcile()
        self.assertEqual(self.states()[0],"pending")
        self.assertEqual(len(self.f.panel.writes),1)

    def test_automatic_worker_completes_only_confirmed_effect(self):
        import asyncio
        from unittest.mock import AsyncMock
        from payment_admin_check import drain_paid_reconciliations
        self.simulate()
        provider=AsyncMock(return_value=self.data)
        notifier=AsyncMock()
        asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        self.assertEqual(self.states(),("paid",("done","done","receipt1"),"local_done",1))
        self.assertEqual(len(self.f.panel.writes),1)
        asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        provider.assert_awaited_once_with(self.path,"pay")
        self.assertEqual(len(self.f.panel.writes),1)
        notifier.assert_awaited_once()
        self.assertEqual(notifier.await_args.args[0],42)
        self.assertIn("https://sub.invalid/original",notifier.await_args.args[1])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT customer_card FROM purchase_admin_outbox").fetchone(),("sent",))

    def test_automatic_worker_throttles_and_leaves_partial_effect_held(self):
        import asyncio
        from unittest.mock import AsyncMock
        from payment_admin_check import drain_paid_reconciliations
        self.simulate()
        target=self.f.panel.client["expiryTime"]
        self.f.panel.client["expiryTime"]-=1000
        provider=AsyncMock(return_value=self.data)
        notifier=AsyncMock()
        for _ in range(2):
            asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        provider.assert_awaited_once()
        self.assertEqual(self.states(),("pending",("needs_review","done","receipt1"),"prepared",1))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE paid_reconciliation_checks SET checked_at=datetime('now','-6 minutes')")
        self.f.panel.client["expiryTime"]=target
        asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        self.assertEqual(provider.await_count,2)
        self.assertEqual(self.states()[0],"paid")
        self.assertEqual(len(self.f.panel.writes),1)

    def test_automatic_worker_never_claims_processing_or_missing_evidence(self):
        import asyncio
        from unittest.mock import AsyncMock
        from payment_admin_check import drain_paid_reconciliations
        self.simulate()
        provider=AsyncMock(return_value=self.data)
        notifier=AsyncMock()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET vpn_state='processing'")
        asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET vpn_state='needs_review'")
            db.execute("UPDATE restricted_paid_renewal_ops SET evidence_json=NULL")
        asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        provider.assert_not_awaited()
        self.assertEqual(self.states()[0],"pending")
        self.assertEqual(len(self.f.panel.writes),1)

    def test_automatic_worker_refunded_order_is_not_completed(self):
        import asyncio
        from unittest.mock import AsyncMock
        from payment_admin_check import drain_paid_reconciliations
        self.simulate()
        self.data["refunded_amount"]["value"]="1.00"
        provider=AsyncMock(return_value=self.data)
        notifier=AsyncMock()
        asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        provider.assert_awaited_once()
        self.assertEqual(self.states()[0],"pending")
        self.assertEqual(len(self.f.panel.writes),1)

    def test_reconciled_card_delivery_failure_does_not_repeat_or_reopen_order(self):
        import asyncio
        from unittest.mock import AsyncMock
        from payment_admin_check import drain_paid_reconciliations
        self.simulate()
        provider=AsyncMock(return_value=self.data)
        notifier=AsyncMock(side_effect=TimeoutError)
        for _ in range(2):
            asyncio.run(drain_paid_reconciliations(self.path,provider=provider,api_factory=self.factory,notifier=notifier))
        notifier.assert_awaited_once()
        self.assertEqual(self.states(),("paid",("done","done","receipt1"),"local_done",1))
        self.assertEqual(len(self.f.panel.writes),1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT customer_card FROM purchase_admin_outbox").fetchone(),("unconfirmed",))

    def test_failed_ledger_completion_rolls_back_all_local_changes(self):
        self.simulate()
        preview=self.reconcile()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER fail_payment BEFORE UPDATE OF status ON payments
                BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reconcile(preview)
        self.assertEqual(self.f.end(),(self.f.original,3))
        self.assertEqual(self.states(),("pending",("needs_review","done","receipt1"),"prepared",1))
        self.assertEqual(len(self.f.panel.writes),1)
