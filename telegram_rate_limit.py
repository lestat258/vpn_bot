"""Bound bursts of Telegram updates before they reach bot handlers."""

from collections import OrderedDict
from time import monotonic


class TelegramRateLimit:
    """A separate, bounded token bucket per sender in this bot process."""

    def __init__(self, *, burst, per_second, max_senders=4096, clock=monotonic):
        self.burst = burst
        self.per_second = per_second
        self.max_senders = max_senders
        self.clock = clock
        self.buckets = OrderedDict()

    def allow(self, sender_id):
        now = self.clock()
        tokens, last = self.buckets.pop(sender_id, (self.burst, now))
        tokens = min(self.burst, tokens + (now - last) * self.per_second)
        allowed = tokens >= 1
        self.buckets[sender_id] = (tokens - 1 if allowed else tokens, now)
        if len(self.buckets) > self.max_senders:
            self.buckets.popitem(last=False)
        return allowed

    async def __call__(self, handler, event, data):
        sender = getattr(event, "from_user", None)
        if sender is not None and not self.allow(sender.id):
            return None
        return await handler(event, data)
