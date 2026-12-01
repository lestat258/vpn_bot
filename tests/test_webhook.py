"""Offline webhook boundary tests; real fulfillment/idempotency is tested
in test_payment_fulfillment.py using SQLite and a fake VPN panel."""
import ast
import json
import logging
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from aiohttp import web


class TestWebhook(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "webhook.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        handler = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                       and n.name == "handle_webhook")
        self.verified = {"object": {"id": "payment-1", "metadata": {"telegram_id": "42"}}}
        self.verify = AsyncMock(return_value=(self.verified, None))
        self.fulfill = AsyncMock(return_value=True)
        self.change = AsyncMock(return_value=web.Response(status=200))
        env = dict(web=web, logger=logging.getLogger(__name__),
                   verify_provider_payment=self.verify,
                   process_payment_success=self.fulfill,
                   handle_payment_change=self.change)
        exec(compile(ast.Module(body=[handler], type_ignores=[]), str(source), "exec"), env)
        self.handle = env["handle_webhook"]

    async def request(self, payload):
        return await self.handle(Mock(json=AsyncMock(return_value=payload)))

    def notification(self, event="payment.succeeded", obj=None):
        return {"type": "notification", "event": event,
                "object": {"id": "payment-1"} if obj is None else obj}

    async def test_invalid_json(self):
        response = await self.handle(Mock(json=AsyncMock(
            side_effect=json.JSONDecodeError("Invalid JSON", "", 0))))
        self.assertEqual(response.status, 500)
        self.verify.assert_not_awaited()
        self.fulfill.assert_not_awaited()

    async def test_wrong_event(self):
        self.assertEqual((await self.request(self.notification("payment.waiting_for_capture"))).status, 200)
        self.verify.assert_not_awaited()
        self.fulfill.assert_not_awaited()

    async def test_invalid_envelope(self):
        self.assertEqual((await self.request({"event": "payment.succeeded"})).status, 400)
        self.verify.assert_not_awaited()

    async def test_missing_or_invalid_payment_id(self):
        for obj in ({}, {"id": ""}, {"id": 123}, {"id": "x"*129}):
            self.assertEqual((await self.request(self.notification(obj=obj))).status, 400)
        self.verify.assert_not_awaited()
        self.fulfill.assert_not_awaited()

    async def test_only_verified_payload_reaches_fulfillment(self):
        payload = self.notification(obj={"id": "payment-1", "metadata": {"telegram_id": "forged"}})
        self.assertEqual((await self.request(payload)).status, 200)
        self.verify.assert_awaited_once_with("payment-1", allow_recovery=True)
        self.fulfill.assert_awaited_once_with("payment-1", self.verified)

    async def test_provider_rejection_prevents_fulfillment(self):
        for status in (403, 404, 503):
            self.verify.return_value = (None, web.Response(status=status))
            self.assertEqual((await self.request(self.notification())).status, status)
        self.fulfill.assert_not_awaited()

    async def test_fulfillment_failure(self):
        self.fulfill.return_value = False
        self.assertEqual((await self.request(self.notification())).status, 500)

    async def test_refund_and_cancellation_dispatch(self):
        for event in ("refund.succeeded", "payment.canceled"):
            payload = self.notification(event)
            self.assertEqual((await self.request(payload)).status, 200)
            self.change.assert_awaited_with(event, payload["object"])
        self.fulfill.assert_not_awaited()

    async def test_duplicate_notifications_are_reverified(self):
        for _ in range(2):
            self.assertEqual((await self.request(self.notification())).status, 200)
        self.assertEqual(self.verify.await_count, 2)
        self.assertEqual(self.fulfill.await_count, 2)
        # Actual one-time VPN issuance is asserted by the SQLite fulfillment suite.
