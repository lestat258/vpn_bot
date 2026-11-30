import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram_rate_limit import TelegramRateLimit


class TelegramRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_burst_recovers_and_does_not_block_other_senders(self):
        now = 0
        limiter = TelegramRateLimit(burst=2, per_second=1, clock=lambda: now)
        handler = AsyncMock(return_value="handled")
        first = SimpleNamespace(from_user=SimpleNamespace(id=1))
        second = SimpleNamespace(from_user=SimpleNamespace(id=2))

        self.assertEqual(await limiter(handler, first, {}), "handled")
        self.assertEqual(await limiter(handler, first, {}), "handled")
        self.assertIsNone(await limiter(handler, first, {}))
        self.assertEqual(await limiter(handler, second, {}), "handled")
        now = 1
        self.assertEqual(await limiter(handler, first, {}), "handled")
        self.assertEqual(handler.await_count, 4)

    async def test_updates_without_a_sender_pass_through(self):
        limiter = TelegramRateLimit(burst=1, per_second=1)
        handler = AsyncMock()
        event = SimpleNamespace(from_user=None)
        await limiter(handler, event, {})
        handler.assert_awaited_once_with(event, {})
        self.assertFalse(limiter.buckets)

    def test_sender_storage_is_bounded(self):
        limiter = TelegramRateLimit(burst=1, per_second=1, max_senders=2)
        for sender_id in (1, 2, 3):
            self.assertTrue(limiter.allow(sender_id))
        self.assertEqual(list(limiter.buckets), [2, 3])
