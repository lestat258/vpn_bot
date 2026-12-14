import asyncio
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path
from tax_fulfillment import process_tax_receipt, queue_verified, disable_income_retry, validated_operation_time, drain_queue, TaxReviewRequired, claim, interrupted_count, public_receipt_url, notify
from payment_ledger import PaymentLedger


class TaxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(self.cleanup)
        self.path = str(Path(self.tmp.name) / "test.db")
        with sqlite3.connect(self.path) as db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id TEXT UNIQUE NOT NULL,
                telegram_id INTEGER NOT NULL,
                tariff_id INTEGER NOT NULL,
                amount_rub REAL NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE payment_processing(
                payment_id TEXT PRIMARY KEY,
                is_legacy INTEGER NOT NULL DEFAULT 0,
                payment_state TEXT NOT NULL DEFAULT 'pending',
                vpn_state TEXT NOT NULL DEFAULT 'not_started',
                tax_state TEXT NOT NULL DEFAULT 'not_started',
                refund_state TEXT NOT NULL DEFAULT 'none',
                subscription_id INTEGER,
                receipt_uuid TEXT UNIQUE,
                receipt_url TEXT,
                last_error TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(payment_id) REFERENCES payments(payment_id)
            );
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE tax_receipts(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id TEXT NOT NULL,
                receipt_uuid TEXT NOT NULL,
                receipt_url TEXT,
                amount REAL,
                description TEXT,
                user_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO settings VALUES ('tax_enabled','true'),
                ('tax_description_template','Настройка доступа к сети');
            INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status)
                VALUES ('new',100,5,1,'pending'), ('old',100,5,1,'paid');
            INSERT INTO payment_processing(payment_id,payment_state,vpn_state,tax_state)
                VALUES ('old','verified','done','not_started');
            """)
        self.calls = 0
        self.messages = 0

    async def cleanup(self):
        self.tmp.cleanup()

    async def issuer(self, path, amount, description):
        self.calls += 1
        self.assertEqual(amount, 1)
        self.assertEqual(description, "Настройка доступа к сети")
        await asyncio.sleep(.01)
        return "test-receipt", "https://example.invalid/receipt"

    async def notifier(self, user, url):
        self.messages += 1

    def queue(self):
        ledger = PaymentLedger(self.path)
        self.assertEqual(ledger.claim("new"), "claimed")
        ledger.complete("new", 1)

    def state(self, pid="new"):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT tax_state FROM payment_processing WHERE payment_id=?",
                              (pid,)).fetchone()[0]

    async def run_tax(self, pid="new", issuer=None, notifier=None):
        return await process_tax_receipt(pid, db_path=self.path,
                                         issuer=issuer or self.issuer,
                                         notifier=notifier or self.notifier)

    async def test_parallel_and_repeat(self):
        self.queue()
        self.assertEqual(self.state(), "queued")
        results = await asyncio.gather(*(self.run_tax() for _ in range(8)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.messages, 1)
        self.assertEqual(self.state(), "done")
        self.assertFalse(await self.run_tax())
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tax_receipts").fetchone()[0], 1)

    async def test_historical_not_reissued(self):
        self.assertFalse(await self.run_tax("old"))
        self.assertEqual(self.state("old"), "not_started")
        self.assertEqual(self.calls, 0)

    async def test_auth_failure_returns_to_queue_and_waits(self):
        from tax_fulfillment import BeforeIncomeUnavailable,queued_ids
        self.queue()
        with patch("tax_fulfillment.issue",new_callable=AsyncMock) as issue:
            issue.side_effect=BeforeIncomeUnavailable("auth timeout")
            self.assertFalse(await process_tax_receipt("new",db_path=self.path,notifier=self.notifier,operation_time=await self.verify("new")))
            self.assertEqual(self.state(),"queued")
            self.assertEqual(queued_ids(self.path),[])
            self.assertIsNone(claim(self.path,"new"))
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute("SELECT attempts FROM fiscal_auth_retry").fetchone(),(1,))
                db.execute("UPDATE fiscal_auth_retry SET next_at='2000-01-01 00:00:00'")
            self.assertEqual(queued_ids(self.path),["new"])
            issue.side_effect=None
            issue.return_value=("receipt","https://example.invalid/receipt")
            self.assertTrue(await process_tax_receipt("new",db_path=self.path,notifier=self.notifier,operation_time=await self.verify("new")))
            self.assertEqual(self.state(),"done")
            self.assertEqual(issue.await_count,2)
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM fiscal_auth_retry").fetchone(),(0,))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM tax_receipts").fetchone(),(1,))

    async def test_auth_retry_refund_race_is_held(self):
        from tax_fulfillment import BeforeIncomeUnavailable
        self.queue()
        async def fail(*args):
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE payment_processing SET refund_state='full_queued' WHERE payment_id='new'")
            raise BeforeIncomeUnavailable("auth")
        with patch("tax_fulfillment.issue",side_effect=fail):
            self.assertFalse(await process_tax_receipt("new",db_path=self.path,notifier=self.notifier))
        self.assertEqual(self.state(),"needs_review")

    async def test_uncertain_result_never_retried(self):
        self.queue()
        async def fail(*args):
            self.calls += 1
            raise TimeoutError()
        self.assertFalse(await self.run_tax(issuer=fail))
        self.assertEqual(self.state(), "needs_review")
        self.assertFalse(await self.run_tax())
        self.assertEqual(self.calls, 1)

    async def test_disabled(self):
        self.queue()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='false' WHERE key='tax_enabled'")
        self.assertFalse(await self.run_tax())
        self.assertEqual(self.state(), "skipped")
        self.assertEqual(self.calls, 0)

    async def test_notification_failure_no_repeat(self):
        self.queue()
        async def fail(*args):
            raise RuntimeError()
        self.assertTrue(await self.run_tax(notifier=fail))
        self.assertEqual(self.state(), "done")
        self.assertFalse(await self.run_tax())
        self.assertEqual(self.calls, 1)

    async def test_vpn_failure_does_not_block_receipt(self):
        queue_verified(self.path, "new")
        ledger = PaymentLedger(self.path)
        self.assertEqual(ledger.claim("new"), "claimed")
        ledger.mark_review("new", "VpnTimeout")
        self.assertTrue(await self.run_tax())
        self.assertEqual(self.state(), "done")
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT vpn_state,last_error FROM payment_processing WHERE payment_id='new'").fetchone()
            self.assertEqual(row, ("needs_review", "VpnTimeout"))

    async def test_historical_queue_is_ignored(self):
        queue_verified(self.path, "old")
        self.assertEqual(self.state("old"), "not_started")

    async def test_refund_blocks_receipt(self):
        self.queue()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET refund_state='pending'")
        self.assertFalse(await self.run_tax())
        self.assertEqual(self.calls, 0)

    async def test_401_retry_disabled(self):
        class Http:
            async def _handle_401_response(self, *args):
                raise AssertionError("Would retry")
        http = Http()
        disable_income_retry(http)
        self.assertIsNone(await http._handle_401_response(None, None))
        with self.assertRaises(RuntimeError):
            disable_income_retry(object())

    async def test_capture_timestamp_requires_timezone(self):
        self.assertEqual(validated_operation_time("2026-11-26T12:30:00Z").utcoffset().total_seconds(), 0)
        for value in (None, "2026-11-26T12:30:00"):
            with self.assertRaises(ValueError):
                validated_operation_time(value)

    async def verify(self, payment_id):
        self.assertEqual(payment_id, "new")
        return validated_operation_time("2026-11-26T11:30:00Z")

    async def drain(self, verifier=None):
        await drain_queue(self.path, verifier or self.verify,
                          issuer=self.issuer, notifier=self.notifier)

    async def test_queued_survives_restart(self):
        queue_verified(self.path, "new")
        await self.drain()
        self.assertEqual(self.state(), "done")
        self.assertEqual(self.state("old"), "not_started")
        await self.drain()
        self.assertEqual(self.calls, 1)

    async def test_processing_survives_without_replay(self):
        self.queue()
        self.assertIsNotNone(claim(self.path, "new"))
        await self.drain()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.state(), "processing")
        self.assertEqual(interrupted_count(self.path), 1)

    async def test_provider_read_failure_retried_safely(self):
        self.queue()
        async def fail(pid):
            raise TimeoutError()
        await self.drain(fail)
        self.assertEqual(self.state(), "queued")
        self.assertEqual(self.calls, 0)
        await self.drain()
        self.assertEqual(self.state(), "done")
        self.assertEqual(self.calls, 1)

    async def test_provider_mismatch_held(self):
        self.queue()
        async def mismatch(pid):
            raise TaxReviewRequired()
        await self.drain(mismatch)
        self.assertEqual(self.state(), "needs_review")
        await self.drain()
        self.assertEqual(self.calls, 0)

    async def test_public_receipt_url(self):
        self.assertEqual(public_receipt_url("123456789012", "test-123"),
                         "https://lknpd.nalog.ru/api/v1/receipt/123456789012/test-123/print")
        for invalid in ("../other", "a/b", "a?b", "", None):
            with self.assertRaises(ValueError):
                public_receipt_url("123456789012", invalid)
        with self.assertRaises(ValueError):
            public_receipt_url("1234", "test-123")

    async def test_receipt_notification_has_no_vpn_guide(self):
        with patch("payment_fulfillment._telegram_notify", new_callable=AsyncMock) as send:
            url = public_receipt_url("123456789012", "test-123")
            await notify(100, url)
            send.assert_awaited_once()
            args, kwargs = send.await_args
            self.assertEqual(args[0], 100)
            self.assertIn(url, args[1])
            self.assertIsNone(args[2])
            self.assertEqual(kwargs, {"include_guide": False})

    async def test_existing_receipt_held(self):
        self.queue()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO tax_receipts(payment_id,receipt_uuid) VALUES ('new','existing')")
        self.assertFalse(await self.run_tax())
        self.assertEqual(self.state(), "needs_review")
        self.assertEqual(self.calls, 0)



    async def test_payment_verified_while_disabled_never_queued_after_activation(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='false' WHERE key='tax_enabled'")
        queue_verified(self.path,"new")
        self.assertEqual(self.state(),"skipped")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='true' WHERE key='tax_enabled'")
        queue_verified(self.path,"new")
        self.queue()
        verifier=AsyncMock(return_value=validated_operation_time("2026-11-26T11:30:00Z"))
        await self.drain(verifier)
        verifier.assert_not_awaited()
        self.assertEqual(self.state(),"skipped")
        self.assertEqual(self.calls,0)

    async def test_fallback_claim_while_disabled_never_queued_after_activation(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='false' WHERE key='tax_enabled'")
        self.queue()
        self.assertEqual(self.state(),"skipped")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='true' WHERE key='tax_enabled'")
        self.assertFalse(await self.run_tax())
        self.assertEqual(self.calls,0)

    async def test_unrecognized_setting_defaults_to_skipped(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='on' WHERE key='tax_enabled'")
        queue_verified(self.path,"new")
        self.assertEqual(self.state(),"skipped")


if __name__ == "__main__":
    unittest.main()


class FiscalEvidenceTests(unittest.TestCase):
    def test_explicit_zero_refund_rub_and_verified_time(self):
        from types import SimpleNamespace
        from tax_fulfillment import verified_fiscal_time
        time = "2026-11-26T12:30:00Z"
        self.assertEqual(verified_fiscal_time({
            "test":False,"captured_at":time,
            "refunded_amount":SimpleNamespace(currency="RUB",value="0.00")
        }),validated_operation_time(time))

    def test_refuse_incomplete_or_nonzero_refund_evidence(self):
        from types import SimpleNamespace
        from tax_fulfillment import verified_fiscal_time
        for refund in (None, {}, SimpleNamespace(value="0"),
                       SimpleNamespace(currency="USD",value="0"),
                       SimpleNamespace(currency="RUB",value="0.01"),
                       SimpleNamespace(currency="RUB",value="-1"),
                       SimpleNamespace(currency="RUB",value="NaN"),
                       SimpleNamespace(currency="RUB",value="Infinity"),
                       SimpleNamespace(currency="RUB",value=None)):
            with self.subTest(refund=refund):
                with self.assertRaises(TaxReviewRequired):
                    verified_fiscal_time({"test":False,"captured_at":"2026-11-26T12:30:00Z","refunded_amount":refund})

    def test_refuse_missing_or_naive_capture_time(self):
        from types import SimpleNamespace
        from tax_fulfillment import verified_fiscal_time
        for time in (None,"2026-11-26T12:30:00","invalid"):
            with self.assertRaises(TaxReviewRequired):
                verified_fiscal_time({"test":False,"captured_at":time,"refunded_amount":SimpleNamespace(currency="RUB",value="0")})


    def test_refuse_test_or_unknown_payment_mode(self):
        from types import SimpleNamespace
        from tax_fulfillment import verified_fiscal_time
        obj={"captured_at":"2026-11-26T12:30:00Z",
             "refunded_amount":SimpleNamespace(currency="RUB",value="0")}
        with self.assertRaises(TaxReviewRequired):
            verified_fiscal_time(obj)
        for mode in (True,None,"false",0,1):
            with self.subTest(mode=mode):
                with self.assertRaises(TaxReviewRequired):
                    verified_fiscal_time(dict(obj,test=mode))


class FiscalAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_authentication_timeout_retries_before_income(self):
        import httpx
        from unittest.mock import Mock
        from tax_fulfillment import authenticate_for_income
        client=Mock()
        client.create_new_access_token=AsyncMock(side_effect=[httpx.ReadTimeout("timeout"),"token"])
        client.authenticate=AsyncMock()
        with patch("tax_fulfillment.asyncio.sleep",new_callable=AsyncMock):
            await authenticate_for_income(client,"inn","password")
        self.assertEqual(client.create_new_access_token.await_count,2)
        client.authenticate.assert_awaited_once_with("token")
        client.income.assert_not_called()

    async def test_exhausted_auth_is_explicitly_unsent(self):
        import httpx
        from unittest.mock import Mock
        from tax_fulfillment import authenticate_for_income,BeforeIncomeUnavailable
        client=Mock()
        client.create_new_access_token=AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
        with patch("tax_fulfillment.asyncio.sleep",new_callable=AsyncMock):
            with self.assertRaises(BeforeIncomeUnavailable):
                await authenticate_for_income(client,"inn","password")
        self.assertEqual(client.create_new_access_token.await_count,2)
        client.income.assert_not_called()

    async def test_income_timeout_is_never_replayed(self):
        import httpx
        from decimal import Decimal
        from unittest.mock import Mock
        from tax_fulfillment import issue
        client=Mock()
        client.create_new_access_token=AsyncMock(return_value="token")
        client.authenticate=AsyncMock()
        income=client.income.return_value
        income.http._handle_401_response=AsyncMock()
        income.create=AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
        with patch("nalogo.Client",return_value=client),patch(
            "tax_fulfillment.credentials",return_value=("123456789012","password")):
            with self.assertRaises(httpx.ReadTimeout):
                await issue("unused",Decimal("120"),"Test",validated_operation_time("2026-11-26T12:30:00Z"))
        income.create.assert_awaited_once()
        client.create_new_access_token.assert_awaited_once()

    async def test_income_connection_failure_is_queued_only_with_unsent_evidence(self):
        import httpx
        from decimal import Decimal
        from unittest.mock import Mock
        from tax_fulfillment import issue, BeforeIncomeUnavailable
        request = httpx.Request("POST", "https://lknpd.nalog.ru/api/v1/income")
        for cls in (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            with self.subTest(error=cls.__name__):
                client = Mock()
                client.create_new_access_token = AsyncMock(return_value="token")
                client.authenticate = AsyncMock()
                income = client.income.return_value
                income.http._handle_401_response = AsyncMock()
                income.create = AsyncMock(side_effect=cls("offline", request=request))
                with patch("nalogo.Client",return_value=client), patch(
                    "tax_fulfillment.credentials",return_value=("123456789012","password")):
                    with self.assertRaises(BeforeIncomeUnavailable):
                        await issue("unused",Decimal("240"),"Test",validated_operation_time("2026-12-14T09:20:00Z"))
                income.create.assert_awaited_once()

    async def test_income_unknown_transport_outcome_is_not_classified_unsent(self):
        import httpx
        from decimal import Decimal
        from unittest.mock import Mock
        from tax_fulfillment import issue
        req = httpx.Request("POST", "https://lknpd.nalog.ru/api/v1/income")
        errors = (httpx.ReadError("lost",request=req), httpx.WriteError("lost",request=req),
                  httpx.ReadTimeout("lost",request=req), httpx.WriteTimeout("lost",request=req),
                  httpx.ConnectError("no request evidence"),
                  httpx.ConnectError("wrong endpoint",request=httpx.Request("POST","https://lknpd.nalog.ru/api/v1/auth")))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                client = Mock()
                client.create_new_access_token = AsyncMock(return_value="token")
                client.authenticate = AsyncMock()
                income = client.income.return_value
                income.http._handle_401_response = AsyncMock()
                income.create = AsyncMock(side_effect=error)
                with patch("nalogo.Client",return_value=client), patch(
                    "tax_fulfillment.credentials",return_value=("123456789012","password")):
                    with self.assertRaises(type(error)):
                        await issue("unused",Decimal("240"),"Test",validated_operation_time("2026-12-14T09:20:00Z"))
                income.create.assert_awaited_once()

    async def test_real_adapter_builds_one_income_request_without_network(self):
        from decimal import Decimal
        from unittest.mock import Mock
        from tax_fulfillment import issue
        income=Mock()
        income.http=Mock()
        income.http._handle_401_response=AsyncMock()
        income.create=AsyncMock(return_value={"approvedReceiptUuid":"test-receipt"})
        client=Mock()
        client.create_new_access_token=AsyncMock(return_value="fake-token")
        client.authenticate=AsyncMock()
        client.income.return_value=income
        time=validated_operation_time("2026-11-26T12:30:00Z")
        with patch("nalogo.Client",return_value=client), patch(
            "tax_fulfillment.credentials",return_value=("123456789012","fake-password")
        ):
            result=await issue("unused",Decimal("120.00"),"Тест услуги",time)
        client.create_new_access_token.assert_awaited_once_with("123456789012","fake-password")
        client.authenticate.assert_awaited_once_with("fake-token")
        income.create.assert_awaited_once_with(name="Тест услуги",
            amount=Decimal("120.00"),quantity=1,operation_time=time)
        self.assertIsNone(await income.http._handle_401_response())
        self.assertEqual(result,("test-receipt","https://lknpd.nalog.ru/api/v1/receipt/123456789012/test-receipt/print"))


class PaymentModeTests(unittest.IsolatedAsyncioTestCase):
    def test_mode_defaults_live_and_requires_explicit_boolean(self):
        from payment_mode import mode,require_key,require_provider_mode
        with patch.dict("os.environ",{},clear=True):
            self.assertEqual(mode(),"live")
            require_key("live_example")
            require_provider_mode(False)
            for wrong in (True,None,0,"false"):
                with self.assertRaises(ValueError):
                    require_provider_mode(wrong)
            with self.assertRaises(ValueError):
                require_key("test_example")

    def test_test_mode_rejects_live_credentials_and_live_payments(self):
        from payment_mode import require_key,require_provider_mode,require_live_fiscal
        with patch.dict("os.environ",{"VPN4US_PAYMENT_MODE":"test"}):
            require_key("test_example")
            require_provider_mode(True)
            for wrong in (False,None,1,"true"):
                with self.assertRaises(ValueError):
                    require_provider_mode(wrong)
            with self.assertRaises(ValueError):
                require_key("live_example")
            with self.assertRaises(ValueError):
                require_live_fiscal()

    async def test_no_fns_writes_in_test_mode(self):
        from tax_fulfillment import issue
        from refund_fulfillment import cancel_receipt
        from decimal import Decimal
        with patch.dict("os.environ",{"VPN4US_PAYMENT_MODE":"test"}), patch("nalogo.Client") as client:
            with self.assertRaises(ValueError):
                await issue("unused",Decimal("1"),"test",None)
            with self.assertRaises(ValueError):
                await cancel_receipt("unused","receipt",Decimal("1"))
            client.assert_not_called()

    def test_no_receipt_queue_even_if_tax_enabled_in_test_mode(self):
        from tax_fulfillment import initial_tax_state
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE settings(key TEXT,value TEXT)")
            db.execute("INSERT INTO settings VALUES('tax_enabled','true')")
            with patch.dict("os.environ",{"VPN4US_PAYMENT_MODE":"test"}):
                self.assertEqual(initial_tax_state(db),"skipped")

    def test_invalid_mode_fails_closed(self):
        from payment_mode import mode
        with patch.dict("os.environ",{"VPN4US_PAYMENT_MODE":"typo"}):
            with self.assertRaises(ValueError):
                mode()
