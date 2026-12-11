import sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
from financial_daily import tick,report,day_at,CONFIRM_DELAY
from monitoring_view import notice_message


class FinancialDailyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        self.now=1767225600
        self.identity=lambda path:"fixture-shop"
        with sqlite3.connect(self.path) as db:
            db.executescript("""CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,
                telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT,origin TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER,
                refund_state TEXT,payment_state TEXT,vpn_state TEXT,tax_state TEXT,receipt_uuid TEXT);
                CREATE TABLE tax_receipts(payment_id TEXT,receipt_uuid TEXT,user_id INTEGER,amount REAL);
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);""")

    def add(self,i,*,status="paid",origin="native",amount=100,tax="skipped",receipt=None,legacy=0):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments VALUES(?,?,42,1,?,?,?)",(i,"p"+str(i),amount,status,origin))
            db.execute("INSERT INTO payment_processing VALUES(?,?,'none','verified','done',?,?)",("p"+str(i),legacy,tax,receipt))

    def reply(self,pid,status="succeeded",refund="0.00"):
        return dict(id=pid,status=status,paid=status=="succeeded",
            amount={"currency":"RUB","value":"100.00"},metadata={"telegram_id":"42","tariff_id":"1"},
            refunded_amount={"currency":"RUB","value":refund})

    async def run_tick(self,provider,offset=0):
        await tick(self.path,now=self.now+offset,provider=provider,scope_reader=self.identity)

    def view(self,offset=0):
        return report(self.path,now=self.now+offset,scope_reader=self.identity)

    def events(self):
        with sqlite3.connect(self.path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='system_monitor_events'").fetchone():
                return []
            return db.execute("SELECT key,value FROM system_monitor_events").fetchall()

    def business(self):
        with sqlite3.connect(self.path) as db:
            return [db.execute("SELECT * FROM "+t+" ORDER BY 1").fetchall()
                    for t in ("payments","payment_processing","tax_receipts","settings")]

    async def test_daily_native_scope_no_business_mutation(self):
        self.add(1)
        self.add(2,origin="historical")
        self.add(3,amount=0)
        self.add(4,legacy=1)
        before=self.business()
        provider=AsyncMock(side_effect=lambda path,pid:self.reply(pid))
        await self.run_tick(provider)
        await self.run_tick(provider,60)
        v=self.view()
        self.assertEqual(v["counts"],{"match":1})
        self.assertEqual(v["latest"]["status"],"complete")
        self.assertEqual((v["latest"]["total"],v["latest"]["excluded"]),(1,2))
        self.assertEqual(v["fiscal"],{"skipped":1})
        provider.assert_awaited_once_with(self.path,"p1")
        self.assertEqual(self.business(),before)
        self.assertEqual(self.events(),[])

    async def test_confirmed_discrepancy_and_no_repeat_alert_next_day(self):
        self.add(1)
        p=AsyncMock(side_effect=lambda path,pid:self.reply(pid,"canceled"))
        await self.run_tick(p)
        self.assertEqual(self.view()["counts"],{"candidate":1})
        self.assertEqual(self.events(),[])
        await self.run_tick(p,CONFIRM_DELAY-1)
        self.assertEqual(p.await_count,1)
        await self.run_tick(p,CONFIRM_DELAY)
        self.assertEqual(self.view()["counts"],{"mismatch":1})
        self.assertEqual(len(self.events()),1)
        await self.run_tick(p,86400)
        await self.run_tick(p,86400+CONFIRM_DELAY)
        self.assertEqual(len(self.events()),1)
        good=AsyncMock(side_effect=lambda path,pid:self.reply(pid))
        await self.run_tick(good,2*86400)
        await self.run_tick(p,3*86400)
        await self.run_tick(p,3*86400+CONFIRM_DELAY)
        self.assertEqual(len(self.events()),2)

    async def test_transport_failure_stops_batch_and_never_matches(self):
        self.add(1)
        self.add(2)
        p=AsyncMock(side_effect=TimeoutError())
        await self.run_tick(p)
        self.assertEqual(p.await_count,1)
        await self.run_tick(p,60)
        self.assertEqual(p.await_count,2)
        for t in (300,360,600,660):
            await self.run_tick(p,t)
        self.assertEqual(self.view()["counts"],{"unavailable":2})
        self.assertEqual(self.view()["latest"]["status"],"partial")
        self.assertEqual(self.events(),[])

    async def test_fiscal_local_evidence_is_not_external_confirmation(self):
        self.add(1,tax="done",receipt="r1")
        p=AsyncMock(side_effect=lambda path,pid:self.reply(pid))
        await self.run_tick(p)
        self.assertEqual(self.view()["fiscal"],{"review":1})
        await self.run_tick(p,CONFIRM_DELAY)
        self.assertEqual(self.view()["counts"],{"mismatch":1})
        self.assertIn("локальных",self.view()["rows"][0]["reason"])

    async def test_changed_evidence_breaks_confirmation(self):
        self.add(1)
        async def change(path,pid):
            with sqlite3.connect(path) as db:
                db.execute("UPDATE payments SET status='pending' WHERE id=1")
            return self.reply(pid)
        await self.run_tick(AsyncMock(side_effect=change))
        self.assertEqual(self.view()["counts"],{"pending":1})
        self.assertEqual(self.events(),[])
        self.assertEqual(self.view()["rows"],[])

    async def test_limit_is_partial_and_configuration_change_discards_result(self):
        self.add(1)
        self.add(2)
        p=AsyncMock(side_effect=lambda path,pid:self.reply(pid))
        with patch("financial_daily.MAX_ORDERS",1):
            await self.run_tick(p)
        self.assertEqual(self.view()["omitted"],1)
        self.assertEqual(self.view()["latest"]["status"],"partial")
        self.identity=lambda path:"another-shop"
        self.assertIsNone(self.view()["latest"])
        async def change(path,pid):
            self.identity=lambda path:"third-shop"
            return self.reply(pid)
        # Bind the mutable identity via an indirection.
        await tick(self.path,now=self.now,provider=change,scope_reader=lambda path:self.identity(path))
        self.assertIsNone(self.view()["latest"])
        self.assertEqual(self.events(),[])

    async def test_identity_mismatch_only_review(self):
        self.add(1)
        data=self.reply("p1")
        data["metadata"]["telegram_id"]="99"
        await self.run_tick(AsyncMock(return_value=data))
        self.assertEqual(self.view()["counts"],{"review":1})
        self.assertEqual(self.events(),[])

    def test_notice_uses_financial_control_link_text(self):
        text=notice_message(dict(key="financial:daily",label="Ежедневная сверка",kind="opened",value="1",occurred_at=self.now))
        self.assertIn("Сверка с ЮKassa",text)

    def test_test_runtime_not_allowed_live_mode(self):
        from financial_daily import scope
        with patch("financial_daily.mode",return_value="live"),patch("financial_daily.get_yookassa_client") as client:
            self.assertIsNone(scope("/var/lib/vpn4us-test/data/data.db"))
            client.assert_not_called()
