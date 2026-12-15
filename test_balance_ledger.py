import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from balance_ledger import (register_deposit,credit_verified,deposit_metadata,record_deposit_change,
    admin_adjust,validate_deposit_amount,kopecks)
from refund_fulfillment import scope


class BalanceTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
            CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,balance REAL,is_blocked INTEGER);
            CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,telegram_id INTEGER,
                tariff_id INTEGER,amount_rub REAL,status TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER DEFAULT 0,
                payment_state TEXT,vpn_state TEXT,tax_state TEXT,refund_state TEXT DEFAULT 'none',
                subscription_id INTEGER, receipt_uuid TEXT, receipt_url TEXT, created_at TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE tax_receipts(payment_id TEXT, receipt_uuid TEXT, receipt_url TEXT,
                amount REAL, description TEXT, user_id INTEGER);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
            INSERT INTO users VALUES(42,0,0),(43,0,0);
            INSERT INTO settings VALUES('tax_enabled','false');
            INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status) VALUES('old',42,0,10,'pending');
            """)
        self.meta=deposit_metadata(42,1050)
        register_deposit(self.path,"new",42,1050)

    def read(self,sql):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchall()

    def credit(self):
        return credit_verified(self.path,"new",self.meta)

    def test_registration_is_idempotent_and_scope_explicit(self):
        register_deposit(self.path,"new",42,1050)
        self.assertEqual(scope(self.path,"new"),"new")
        self.assertEqual(scope(self.path,"old"),"historical")
        self.assertEqual(self.read("SELECT count(*) FROM payments"),[(2,)])
        with self.assertRaises(ValueError):
            register_deposit(self.path,"new",43,1050)

    def test_credit_and_duplicate(self):
        self.assertEqual(self.credit(),("credited",42,1050))
        self.assertEqual(self.credit(),("done",42,1050))
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(10.5,)])
        self.assertEqual(self.read("SELECT delta_kopecks FROM balance_operations"),[(1050,)])
        self.assertEqual(self.read("SELECT status FROM payments WHERE payment_id='new'"),[("paid",)])
        self.assertEqual(self.read("SELECT vpn_state,tax_state,subscription_id FROM payment_processing"),[("done","skipped",None)])

    def test_concurrent_credit(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes=list(pool.map(lambda _:self.credit()[0],range(12)))
        self.assertEqual(outcomes.count("credited"),1)
        self.assertEqual(outcomes.count("done"),11)

    def test_wrong_metadata_and_historical_no_credit(self):
        for meta in ({**self.meta,"telegram_id":"43"},{**self.meta,"amount":"11.00"},{**self.meta,"action":"renew"}):
            with self.assertRaises(ValueError):
                credit_verified(self.path,"new",meta)
        with self.assertRaises(ValueError):
            credit_verified(self.path,"old",self.meta)
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(0.0,)])

    def test_refund_before_credit(self):
        record_deposit_change(self.path,"new",self.meta,refund="10.50")
        self.assertEqual(self.credit()[0],"held")
        self.assertEqual(self.read("SELECT count(*) FROM balance_operations"),[(0,)])

    def test_refund_after_credit_holds_spending(self):
        self.credit()
        record_deposit_change(self.path,"new",self.meta,refund="2.00")
        record_deposit_change(self.path,"new",self.meta,refund="10.50")
        self.assertEqual(self.credit()[0],"held")
        self.assertEqual(self.read("SELECT refund_state FROM payment_processing"),[("full_review",)])
        with self.assertRaises(ValueError):
            admin_adjust(self.path,"w",42,99,"1",withdraw=True)
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(10.5,)])

    def test_cancel(self):
        self.assertEqual(record_deposit_change(self.path,"new",self.meta,canceled=True),"done")
        self.assertEqual(record_deposit_change(self.path,"new",self.meta,canceled=True),"done")
        with self.assertRaises(ValueError):
            self.credit()

    def test_admin_adjustment_idempotence_and_atomic_withdraw(self):
        self.credit()
        self.assertEqual(admin_adjust(self.path,"a",42,99,"0.50"),(1100,True))
        self.assertEqual(admin_adjust(self.path,"a",42,99,"0.50"),(1100,False))
        def withdraw(i):
            try:
                return admin_adjust(self.path,"w"+str(i),42,99,"10",withdraw=True)[1]
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(withdraw,range(5))),1)
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(1.0,)])

    def test_invalid_amounts(self):
        for value in ("NaN","Infinity","-1","0","9.99","10.001","100000.01"):
            with self.assertRaises(ValueError):
                validate_deposit_amount(value)
        self.assertEqual(validate_deposit_amount("10.25"),1025)
        self.assertEqual(kopecks("0.01"),1)

    def test_tax_requires_review_not_automatic_receipt(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE settings SET value='true'")
        self.credit()
        self.assertEqual(self.read("SELECT tax_state FROM payment_processing"),[("needs_review",)])


    def test_webhook_routes_deposit_without_vpn_or_tax_queue(self):
        import ast
        import asyncio
        import logging
        from types import SimpleNamespace
        from unittest.mock import AsyncMock,patch
        from balance_ledger import is_registered, rubles
        path=Path(__file__).with_name("webhook.py")
        tree=ast.parse(path.read_text(encoding="utf-8"))
        node=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="process_payment_success")
        env=dict(DB_PATH=self.path,asyncio=asyncio,logger=logging.getLogger("test"),
                 is_registered=is_registered,credit_verified=credit_verified,
                 record_deposit_change=record_deposit_change,kopecks=kopecks,rubles=rubles)
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),"exec"),env)
        data={"object":{"id":"new","metadata":self.meta,"refunded_amount":SimpleNamespace(currency="RUB",value="0.00")}}
        with patch("payment_fulfillment.process_verified_payment",new_callable=AsyncMock) as vpn, \
             patch("payment_fulfillment._telegram_notify",new_callable=AsyncMock) as notify, \
             patch("tax_fulfillment.queue_verified") as tax:
            for _ in range(2):
                self.assertTrue(asyncio.run(env["process_payment_success"]("new",data)))
            vpn.assert_not_awaited()
            tax.assert_not_called()
            notify.assert_awaited_once()
            self.assertIn("10.50",notify.await_args.args[1])
            self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(10.5,)])

    def test_webhook_refund_does_not_credit(self):
        import ast
        import asyncio
        import logging
        from types import SimpleNamespace
        from unittest.mock import AsyncMock,patch
        from balance_ledger import is_registered, rubles
        path=Path(__file__).with_name("webhook.py")
        tree=ast.parse(path.read_text(encoding="utf-8"))
        node=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="process_payment_success")
        env=dict(DB_PATH=self.path,asyncio=asyncio,logger=logging.getLogger("test"),
                 is_registered=is_registered,credit_verified=credit_verified,
                 record_deposit_change=record_deposit_change,kopecks=kopecks,rubles=rubles)
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),"exec"),env)
        data={"object":{"id":"new","metadata":self.meta,"refunded_amount":SimpleNamespace(currency="RUB",value="10.50")}}
        with patch("payment_fulfillment.process_verified_payment",new_callable=AsyncMock) as vpn, \
             patch("tax_fulfillment.queue_verified") as tax:
            self.assertTrue(asyncio.run(env["process_payment_success"]("new",data)))
            vpn.assert_not_awaited()
            tax.assert_not_called()
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(0.0,)])
        self.assertEqual(self.read("SELECT refund_state FROM payment_processing"),[("full_review",)])


    def test_new_deposit_is_visible_in_journal_and_alerts_even_with_low_id(self):
        from payment_admin_view import load_journal
        from payment_admin_alerts import claim_alerts
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                ALTER TABLE users ADD COLUMN first_name TEXT;
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT);
                INSERT INTO settings VALUES('admin_id','99');
            """)
        self.credit()
        journal=load_journal(self.path,"new")
        self.assertEqual(journal["count"],1)
        self.assertEqual(journal["payments"][0]["tariff"],"Пополнение баланса")
        self.assertEqual(journal["payments"][0]["vpn_display"]["label"],"Зачислено")
        record_deposit_change(self.path,"new",self.meta,refund="10.50")
        self.assertEqual(claim_alerts(self.path),(99,[(2,"refund")]))
        self.assertEqual(claim_alerts(self.path),(99,[]))

    def prepare_refund_review(self,amount="2.00"):
        self.credit()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO settings VALUES('admin_id','99')")
        record_deposit_change(self.path,"new",self.meta,refund=amount)

    def settle_refund(self,amount="2.00",actor=99,verified=True):
        from balance_ledger import settle_deposit_refund
        return settle_deposit_refund(self.path,"new",amount,actor,
            "Independent provider refund and prior balance operations confirmed",verified=verified)

    def test_fiscal_cancellation_alone_does_not_release_balance(self):
        self.prepare_refund_review("10.50")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE payment_processing SET refund_state='full_done',tax_state='canceled'")
        with self.assertRaises(ValueError):
            admin_adjust(self.path,"w",42,99,"1",withdraw=True)
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(10.5,)])

    def test_explicit_refund_settlement_debits_once_without_fiscal_change(self):
        from deposit_refund_review import pending
        self.prepare_refund_review()
        self.assertEqual(len(pending(self.path)),1)
        self.assertEqual(self.settle_refund(),"settled")
        self.assertEqual(self.settle_refund(),"already_settled")
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(8.5,)])
        self.assertEqual(self.read("SELECT delta_kopecks FROM balance_operations ORDER BY rowid"),[(1050,),(-200,)])
        self.assertEqual(self.read("SELECT refund_state,tax_state FROM payment_processing"),[("partial_review","skipped")])
        self.assertEqual(pending(self.path),[])
        self.assertEqual(admin_adjust(self.path,"w",42,99,"1",withdraw=True),(750,True))

    def test_increased_refund_reholds_and_debits_difference_only(self):
        self.prepare_refund_review()
        self.settle_refund()
        record_deposit_change(self.path,"new",self.meta,refund="10.50")
        with self.assertRaises(ValueError):
            admin_adjust(self.path,"w",42,99,"1",withdraw=True)
        with self.assertRaises(ValueError):
            self.settle_refund()
        self.assertEqual(self.settle_refund("10.50"),"settled")
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(0,)])
        self.assertEqual(self.read("SELECT delta_kopecks FROM balance_operations ORDER BY rowid"),[(1050,),(-200,),(-850,)])
        self.assertEqual(self.settle_refund("10.50"),"already_settled")
        self.assertEqual(self.read("SELECT refund_state,tax_state FROM payment_processing"),
                         [("full_done", "skipped")])

    def test_close_previously_accounted_full_refund_without_another_debit(self):
        self.prepare_refund_review("10.50")
        self.assertEqual(self.settle_refund("10.50"), "settled")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE payment_processing SET refund_state='full_review'")
        self.assertEqual(self.settle_refund("10.50"), "already_settled")
        self.assertEqual(self.read("SELECT refund_state FROM payment_processing"), [("full_done",)])
        self.assertEqual(self.read("SELECT delta_kopecks FROM balance_operations ORDER BY rowid"),
                         [(1050,), (-1050,)])

    def test_full_deposit_refund_with_receipt_stays_in_review(self):
        self.prepare_refund_review("10.50")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO tax_receipts(payment_id, receipt_uuid) VALUES ('new', 'receipt-1')")
        self.assertEqual(self.settle_refund("10.50"), "settled")
        self.assertEqual(self.read("SELECT refund_state FROM payment_processing"), [("full_review",)])


    def test_refund_insufficient_balance_remains_held(self):
        self.credit()
        admin_adjust(self.path,"w",42,99,"10",withdraw=True)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO settings VALUES('admin_id','99')")
        record_deposit_change(self.path,"new",self.meta,refund="2.00")
        with self.assertRaises(ValueError):
            self.settle_refund()
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(0.5,)])
        self.assertEqual(self.read("SELECT count(*) FROM balance_operations"),[(2,)])
        from deposit_refund_review import pending
        self.assertEqual(len(pending(self.path)),1)

    def test_refund_settlement_requires_correct_operator_and_evidence(self):
        self.prepare_refund_review()
        for actor,verified in ((98,True),(99,False)):
            with self.assertRaises(ValueError):
                self.settle_refund(actor=actor,verified=verified)
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(10.5,)])

    def test_refund_before_credit_cannot_debit_unrelated_money(self):
        admin_adjust(self.path,"gift",42,99,"20")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO settings VALUES('admin_id','99')")
        record_deposit_change(self.path,"new",self.meta,refund="2.00")
        with self.assertRaises(ValueError):
            self.settle_refund()
        self.assertEqual(self.read("SELECT balance FROM users WHERE telegram_id=42"),[(20,)])

    def test_inconsistent_settlement_journal_blocks_spending(self):
        self.prepare_refund_review()
        self.settle_refund()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("DELETE FROM balance_operations WHERE kind='deposit_refund_adjust'")
        with self.assertRaises(ValueError):
            admin_adjust(self.path,"w",42,99,"1",withdraw=True)


class WebAdjustmentTests(unittest.TestCase):
    def setUp(self):
        import test_balance_ledger as fixtures
        from web_admin_sessions import create,credentials
        self.f=fixtures.BalanceTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.path=self.f.path
        with sqlite3.connect(self.path) as db:
            db.executemany("INSERT INTO settings VALUES(?,?)",[("admin_id","99"),("admin_username","admin"),("admin_password","test-hash"),("first_login","false")])
        self.session=create(self.path,credentials(self.path),False)[0]
        self.f.credit()

    def test_preview_and_exact_once(self):
        from web_balance_adjust import prepare,apply
        from pathlib import Path
        before=Path(self.path).read_bytes()
        plan=prepare(self.path,self.session,42,"withdraw","2,50")
        self.assertEqual(before,Path(self.path).read_bytes())
        self.assertEqual(apply(self.path,self.session,plan),(800,True))
        self.assertEqual(apply(self.path,self.session,plan),(800,False))
        self.assertEqual(self.f.read("SELECT kind,delta_kopecks,actor_id FROM balance_operations ORDER BY rowid"),
            [("deposit",1050,None),("admin_withdraw",-250,99)])

    def test_same_amount_and_ledger_for_bot_and_web(self):
        from web_balance_adjust import prepare,apply
        from balance_ledger import admin_amount
        self.assertEqual(admin_amount(" 2,50 "),250)
        self.assertEqual(admin_adjust(self.path,"bot-adjust",42,99,"2,50"),(1300,True))
        plan=prepare(self.path,self.session,42,"withdraw","2,50")
        self.assertEqual(apply(self.path,self.session,plan),(1050,True))
        self.assertEqual(self.f.read("SELECT kind,delta_kopecks,actor_id FROM balance_operations ORDER BY rowid"),
            [("deposit",1050,None),("admin_credit",250,99),("admin_withdraw",-250,99)])

    def test_stale_even_if_balance_returns_to_same_value(self):
        from web_balance_adjust import prepare,apply
        plan=prepare(self.path,self.session,42,"credit","1")
        admin_adjust(self.path,"other1",42,99,"1")
        admin_adjust(self.path,"other2",42,99,"1",withdraw=True)
        with self.assertRaises(ValueError):
            apply(self.path,self.session,plan)
        self.assertEqual(self.f.read("SELECT balance FROM users WHERE telegram_id=42"),[(10.5,)])

    def test_revoked_session_and_refund_hold(self):
        from web_balance_adjust import prepare,apply
        from web_admin_sessions import revoke
        plan=prepare(self.path,self.session,42,"withdraw","2")
        record_deposit_change(self.path,"new",self.f.meta,refund="2.00")
        with self.assertRaises(ValueError):
            apply(self.path,self.session,plan)
        revoke(self.path,self.session)
        with self.assertRaises(ValueError):
            apply(self.path,self.session,plan)
        self.assertEqual(self.f.read("SELECT balance FROM users WHERE telegram_id=42"),[(10.5,)])
