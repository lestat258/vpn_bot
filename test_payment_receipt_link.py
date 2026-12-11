import sqlite3
import unittest
from unittest.mock import AsyncMock,patch
from payment_receipt_link import link_order
from test_payment_admin_view import JournalTests

class ManualLinkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture=JournalTests()
        fixture.setUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.path=fixture.path
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                ALTER TABLE payment_processing ADD COLUMN is_legacy INTEGER DEFAULT 0;
                ALTER TABLE payment_processing ADD COLUMN updated_at TEXT;
                CREATE TABLE tax_receipts(payment_id TEXT,receipt_uuid TEXT,receipt_url TEXT,amount REAL,description TEXT,user_id INTEGER);
                CREATE TABLE settings(key TEXT,value TEXT);
                INSERT INTO settings VALUES('tax_inn','123456789012');
            """)
        self.provider=AsyncMock(return_value={"id":"review","status":"succeeded","paid":True,"test":False,
            "amount":{"currency":"RUB","value":"120.00"},"metadata":{"telegram_id":"1","tariff_id":"1"},
            "refunded_amount":{"currency":"RUB","value":"0.00"}})
        self.fiscal=AsyncMock(return_value="active")

    async def link(self,uid="receipt2"):
        with patch.dict("os.environ",{"VPN4US_PAYMENT_MODE":"live"}):
            return await link_order(self.path,11,uid,"Service",provider=self.provider,fiscal=self.fiscal)

    async def test_link_once_and_preserve_order(self):
        self.assertTrue((await self.link())["ok"])
        self.assertFalse((await self.link())["ok"])
        self.fiscal.assert_awaited_once()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT tax_state,vpn_state,receipt_uuid FROM payment_processing WHERE payment_id='review'").fetchone(),("done","done","receipt2"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tax_receipts").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM manual_receipt_links").fetchone()[0],1)

    async def test_refund_mismatch_and_duplicate_rejected(self):
        self.provider.return_value["refunded_amount"]["value"]="120"
        self.assertFalse((await self.link())["ok"])
        self.fiscal.assert_not_awaited()
        self.provider.return_value["refunded_amount"]["value"]="0"
        self.assertFalse((await self.link("receipt1"))["ok"])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT tax_state FROM payment_processing WHERE payment_id='review'").fetchone()[0],"needs_review")

    async def test_concurrent_change_rejected(self):
        async def change(*args):
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE payment_processing SET refund_state='full_queued' WHERE payment_id='review'")
            return "active"
        self.fiscal.side_effect=change
        self.assertFalse((await self.link())["ok"])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tax_receipts").fetchone()[0],0)

    async def test_test_mode_never_links(self):
        with patch.dict("os.environ",{"VPN4US_PAYMENT_MODE":"test"}):
            result=await link_order(self.path,11,"receipt2","Service",provider=self.provider,fiscal=self.fiscal)
        self.assertFalse(result["ok"])
        self.provider.assert_not_awaited()
