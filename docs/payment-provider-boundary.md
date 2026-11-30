# Payment provider boundary

`payment_provider.py` is the shared boundary for synchronous provider operations. Callers run network requests in worker threads and use the `create`, `find_one`, `list`, and `find_refund` contract. Payment creation must keep the caller's idempotency key; uncertain network outcomes must not be retried automatically.

The current adapter is YooKassa. Existing installations without `payment_provider` in settings continue to select YooKassa. Provider credentials and `VPN4US_PAYMENT_MODE` are validated in one place. Checkout, balance deposits, webhook verification, refund lookup, admin reconciliation, and startup validation now use that boundary.

This change does not add another payment provider or make provider switching safe for in-flight orders. Before adding one, the payment ledger needs to persist the provider per order, webhook routing must identify the provider, and each adapter must normalize payment, refund, capture, and test-mode states to the same verified contract. The admin settings page must then expose the provider's configuration without changing existing live orders.
