"""Offline checkout regression: actual handler bodies, isolated dependencies."""
import ast
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
from html import escape
from subscription_renewal import renewable_subscriptions,renewal_tariff,expiry_presentation

ROOT=Path(__file__).resolve().parent


def load_functions(path,names,env):
    from date_display import display_date
    env.setdefault("display_date",display_date)
    tree=ast.parse((ROOT/path).read_text(encoding="utf-8"))
    if path == "handlers/admin.py":
        for module in sorted((ROOT/"handlers").glob("admin_*.py")):
            tree.body.extend(ast.parse(module.read_text()).body)
    nodes=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
    for node in nodes:
        node.decorator_list=[]
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(path),"exec"),env)
    return env


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                CREATE TABLE users(telegram_id INTEGER,is_blocked INTEGER);
                CREATE TABLE servers(id INTEGER,is_active INTEGER);
                CREATE TABLE tariffs(id INTEGER,name TEXT,price_rub REAL,duration_days INTEGER,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
                CREATE TABLE subscriptions(id INTEGER,telegram_id INTEGER,server_id INTEGER,tariff_id INTEGER,end_date TEXT,is_active INTEGER,managed_by_vpn4us INTEGER);
                INSERT INTO users VALUES(42,0),(43,0);
                INSERT INTO servers VALUES(1,1);
                INSERT INTO tariffs VALUES(1,'Test',1,3,0,3,1),(2,'Пробный доступ',0,3,20,10,1),(3,'Hidden',1,3,0,3,0);
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('trial_tariff_id','2');
                CREATE TABLE payments(telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT);
                CREATE TABLE trial_claims(telegram_id INTEGER PRIMARY KEY,tariff_id INTEGER,state TEXT);
                INSERT INTO subscriptions VALUES(1,42,1,1,'2099-01-01',1,1),(2,42,1,1,'2000-01-01',1,1),(3,43,1,1,'2000-01-01',1,1);
            """)
        self.pay=AsyncMock()
        self.callback=SimpleNamespace(data="extend_tariff_1_2",from_user=SimpleNamespace(id=42),answer=AsyncMock(),
                                      message=SimpleNamespace(answer=AsyncMock()))
        self.env=load_functions("handlers/payments.py",{"checkout_renewal","handle_direct_renewal","handle_renew_choose"},
            dict(DB_PATH=self.path,renewable_subscriptions=renewable_subscriptions,renewal_tariff=renewal_tariff,
                 process_payment=self.pay,types=SimpleNamespace(CallbackQuery=object)))

    async def test_payment_screen_never_creates_invoice_before_explicit_choice(self):
        import asyncio
        from aiogram import types
        from balance_ledger import kopecks,rubles
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("ALTER TABLE subscriptions ADD COLUMN xui_email TEXT")
            db.execute("UPDATE subscriptions SET xui_email='user_example' WHERE id=1")
        create=Mock(side_effect=AssertionError("Invoice created while previewing"))
        render=AsyncMock()
        env=load_functions("handlers/payments.py",{"process_payment"},
            dict(DB_PATH=self.path,renewable_subscriptions=renewable_subscriptions,renewal_tariff=renewal_tariff,
                 expiry_presentation=expiry_presentation,escape=escape,types=types,asyncio=asyncio,
                 kopecks=kopecks,rubles=rubles,create_checkout=create,render_screen=render))
        for token in (None,"0123456789abcdef"):
            with patch("manual_balance_renewal.quote",return_value=token),patch("manual_balance_renewal.expiry_token",return_value="0123456789abcdef"):
                await env["process_payment"](self.callback,1,"Test",1,3,0,3,action="renew",subscription_id=1)
            buttons=render.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertTrue(buttons[0][0].callback_data.startswith("pr:"))
            self.assertEqual(len(buttons),3 if token else 2)
            self.assertTrue(all(b.url is None for row in buttons for b in row))
        await env["process_payment"](self.callback,1,"Test",1,3,0,3)
        self.assertTrue(render.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.startswith("pb:"))
        create.assert_not_called()

    async def test_direct_expired_target(self):
        await self.env["handle_direct_renewal"](self.callback)
        self.pay.assert_awaited_once_with(self.callback,1,"Test",1,3,0,3,action="renew",subscription_id=2,back_to="renew_from_key_2")

    async def test_other_owner_and_missing_target(self):
        for value in ("extend_tariff_1_3","extend_tariff_1_999","extend_tariff_x_2"):
            self.callback.data=value
            await self.env["handle_direct_renewal"](self.callback)
        self.pay.assert_not_awaited()

    async def test_free_and_inactive_tariff(self):
        for value in ("extend_tariff_2_2","extend_tariff_3_2"):
            self.callback.data=value
            await self.env["handle_direct_renewal"](self.callback)
        self.pay.assert_not_awaited()

    async def test_buy_renewal_target(self):
        self.callback.data="renew_choose_1_2"
        await self.env["handle_renew_choose"](self.callback)
        self.pay.assert_awaited_once_with(self.callback,1,"Test",1,3,0,3,action="renew",subscription_id=2,back_to="renew_select_1")

    async def test_profile_passes_exact_id(self):
        kb=Mock(return_value="keyboard")
        env=load_functions("handlers/profile.py",{"renew_from_key"},
            dict(DB_PATH=self.path,renewable_subscriptions=renewable_subscriptions,
                 expiry_presentation=expiry_presentation,escape=escape,get_tariffs_keyboard=kb,
                 render_screen=AsyncMock(),
                 types=SimpleNamespace(CallbackQuery=object)))
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("ALTER TABLE subscriptions ADD COLUMN xui_email TEXT")
            db.execute("UPDATE subscriptions SET xui_email='user_key-two' WHERE id=2")
        self.callback.data="renew_from_key_2"
        await env["renew_from_key"](self.callback)
        kb.assert_called_once_with(subscription_id=2,telegram_id=42)
        self.assertIn("key-two",env["render_screen"].await_args.args[1])
        self.assertNotIn("user_key-two",env["render_screen"].await_args.args[1])
        self.assertNotIn("Test",env["render_screen"].await_args.args[1])

    async def test_keyboards_keep_target_and_buy_separate(self):
        env=load_functions("keyboards/keyboards.py",{"get_tariffs_keyboard"},
            dict(DB_PATH=self.path,sqlite3=sqlite3,
                 InlineKeyboardButton=lambda **kw:kw,InlineKeyboardMarkup=lambda **kw:kw))
        direct=env["get_tariffs_keyboard"](subscription_id=2)["inline_keyboard"]
        buy=env["get_tariffs_keyboard"](telegram_id=42)["inline_keyboard"]
        self.assertEqual([r[0]["callback_data"] for r in direct],["extend_tariff_1_2","key_2"])
        self.assertIn("tariff_1",[r[0]["callback_data"] for r in buy])
        self.assertIn("tariff_2",[r[0]["callback_data"] for r in buy])

    async def test_admin_card_reuses_owner_context_and_has_no_customer_actions(self):
        import asyncio
        from aiogram import types
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("ALTER TABLE subscriptions ADD COLUMN auto_renew INTEGER DEFAULT 0")
            db.execute("UPDATE subscriptions SET end_date='2099-01-01' WHERE id=3")
        vpn=SimpleNamespace(get_subscription_link=AsyncMock(return_value="https://example.invalid/sub/test"))
        usage=AsyncMock(return_value=None)
        lookup=Mock(return_value=(3,"example","2099-01-01","Test","uid",0,1,"2026-01-01",43))
        photo=AsyncMock()
        render=Mock(return_value="Card")
        env=load_functions("handlers/profile.py",{"render_key_detail"},
            dict(DB_PATH=self.path,ADMIN_ID=42,sqlite3=sqlite3,asyncio=asyncio,
                types=types,escape=escape,expiry_presentation=expiry_presentation,
                get_subscription_details=lookup,get_tariff_by_id=lambda _: (1,"Test",1,3,0,3),
                live_subscription_usage=usage,usage_label=lambda _:"0",
                vpn_service=vpn,get_user_balance=lambda _:0,render_screen=AsyncMock(),
                render_photo_screen=photo,_subscription_qr=lambda _:b"synthetic"))
        with patch("admin_form_navigation.private_admin",return_value=False):
            await env["render_key_detail"](self.callback,3,admin_view=True)
        lookup.assert_not_called()
        vpn.get_subscription_link.assert_not_awaited()
        with patch("admin_form_navigation.private_admin",return_value=True),\
             patch("admin_form_navigation.callback_is_current",return_value=True),\
             patch("admin_key_removal.status",return_value=None),\
             patch("manual_key_terms.effective_limits",return_value=(0,3)),\
             patch("customer_texts.render",render):
            await env["render_key_detail"](self.callback,3,admin_view=True)
        vpn.get_subscription_link.assert_awaited_once_with(3)
        usage.assert_awaited_once_with(self.path,3,43)
        self.assertEqual(render.call_args.kwargs["subscription_url"],"https://example.invalid/sub/test")
        kb=photo.await_args.kwargs["reply_markup"]
        self.assertEqual([b.callback_data for row in kb.inline_keyboard for b in row],["admin_key_detail_3"])

    async def test_web_admin_link_uses_separate_optional_https_setting(self):
        import os
        from runtime_config import admin_public_url
        env=load_functions("keyboards/keyboards.py",{"get_admin_keyboard"},
            dict(InlineKeyboardButton=lambda **kw:kw,InlineKeyboardMarkup=lambda **kw:kw))
        with patch.dict(os.environ,{"VPN4US_ADMIN_PUBLIC_URL":"https://bot-test.vpn4us.ru:8446"}):
            self.assertEqual(admin_public_url(),"https://bot-test.vpn4us.ru:8446")
            rows=env["get_admin_keyboard"]()["inline_keyboard"]
            self.assertEqual([b["url"] for row in rows for b in row if "url" in b],
                ["https://bot-test.vpn4us.ru:8446"])
        for value in ("","http://example.invalid","https://u:p@example.invalid","https://example.invalid/hook"):
            with patch.dict(os.environ,{"VPN4US_ADMIN_PUBLIC_URL":value}):
                self.assertIsNone(admin_public_url())

    async def test_tariff_list_indicates_actual_promo_without_reservation(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                CREATE TABLE user_promocodes(id INTEGER,user_id INTEGER,promocode_id INTEGER,
                    discount_percent INTEGER,discount_amount REAL,expires_at TEXT,is_used INTEGER);
                INSERT INTO settings VALUES('promocode_user_42','50|0');
                UPDATE tariffs SET price_rub=222 WHERE id=1;
            """)
        env=load_functions("keyboards/keyboards.py",{"get_tariffs_keyboard"},
            dict(DB_PATH=self.path,sqlite3=sqlite3,
                InlineKeyboardButton=lambda **kw:kw,InlineKeyboardMarkup=lambda **kw:kw))
        buttons=env["get_tariffs_keyboard"](telegram_id=42)["inline_keyboard"]
        selected=next(r[0] for r in buttons if r[0]["callback_data"]=="tariff_1")
        self.assertIn("111 ₽ вместо 222 ₽",selected["text"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='promo_reservations'").fetchone())

    async def test_trial_visibility_uses_history_not_active_key(self):
        env=load_functions("keyboards/keyboards.py",{"get_tariffs_keyboard"},
            dict(DB_PATH=self.path,sqlite3=sqlite3,
                 InlineKeyboardButton=lambda **kw:kw,InlineKeyboardMarkup=lambda **kw:kw))
        def offered(owner):
            kb=env["get_tariffs_keyboard"](telegram_id=owner)
            return "tariff_2" in [r[0]["callback_data"] for r in kb["inline_keyboard"]]
        self.assertTrue(offered(42))
        self.assertTrue(offered(43))
        self.assertFalse(offered(None))
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO trial_claims VALUES(42,2,'done')")
        self.assertFalse(offered(42))
        self.assertTrue(offered(43))
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO subscriptions VALUES(4,43,1,2,'2000-01-01',0,1)")
        self.assertFalse(offered(43))
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("DELETE FROM subscriptions WHERE id=4")
            db.execute("INSERT INTO payments VALUES(43,2,0,'paid')")
        self.assertFalse(offered(43))

    async def test_reminder_selects_only_own_renewable_keys_and_existing_checkout(self):
        import asyncio
        from aiogram import types
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                INSERT INTO subscriptions VALUES(4,42,1,2,'2099-02-01',1,1);
                INSERT INTO subscriptions VALUES(5,42,1,1,'2099-03-01',0,1);
                INSERT INTO subscriptions VALUES(6,42,1,1,'2099-04-01',1,0);
                INSERT INTO subscriptions VALUES(7,42,1,3,'2099-05-01',1,1);
            """)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("ALTER TABLE subscriptions ADD COLUMN xui_email TEXT")
            db.execute("UPDATE subscriptions SET xui_email='key-' || id")
        render=AsyncMock()
        env=load_functions("handlers/profile.py",{"expiry_renewal_choices","expiry_renew_select"},
            dict(DB_PATH=self.path,sqlite3=sqlite3,asyncio=asyncio,
                 renewable_subscriptions=renewable_subscriptions,renewal_tariff=renewal_tariff,
                 expiry_presentation=expiry_presentation,render_screen=render,types=types))
        self.callback.data="expiry_renew_select"
        await env["expiry_renew_select"](self.callback)
        buttons=render.await_args.kwargs["reply_markup"].inline_keyboard
        actions=[row[0].callback_data for row in buttons]
        self.assertEqual(actions,["renew_from_key_7","renew_from_key_4","extend_tariff_1_1",
                                  "extend_tariff_1_2","back_to_profile"])
        self.assertEqual([row[0].text for row in buttons[:-1]],[
            "✅ key-7 · до 01.05.2099","✅ key-4 · до 01.02.2099",
            "✅ key-1 · до 01.01.2099","❌ key-2 · истёк 01.01.2000"])
        self.pay.assert_not_awaited()
        self.callback.data=actions[3]
        await self.env["handle_direct_renewal"](self.callback)
        self.pay.assert_awaited_once_with(self.callback,1,"Test",1,3,0,3,
            action="renew",subscription_id=2,back_to="renew_from_key_2")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=42")
        await env["expiry_renew_select"](self.callback)
        self.assertIn("Нет доступных ключей",render.await_args.args[1])
        self.assertEqual([r[0].callback_data for r in render.await_args.kwargs["reply_markup"].inline_keyboard],
                         ["back_to_profile"])

    async def test_list_expired_and_active_but_not_foreign(self):
        self.assertEqual([r[0] for r in renewable_subscriptions(self.path,42)],[1,2])
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=42")
        self.assertEqual(renewable_subscriptions(self.path,42),[])


class TrialEntitlementTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"trial.db")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER);
                CREATE TABLE payments(payment_id TEXT UNIQUE,telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,managed_by_vpn4us INTEGER);
                INSERT INTO users VALUES(42,0),(43,0),(44,0),(45,1),(46,0);
                INSERT INTO tariffs VALUES(7,'Paid',150,30,0,3,1),(8,'Old trial',0,3,5,2,0);
                INSERT INTO payments VALUES('old',43,8,0,'paid'),('paid',42,7,150,'paid');
                INSERT INTO subscriptions VALUES(1,44,8,1);
            """)
            from vpn_issue_journal import ensure_trial_schema
            ensure_trial_schema(db)
            ensure_trial_schema(db)
            self.tid=int(db.execute("SELECT value FROM settings WHERE key='trial_tariff_id'").fetchone()[0])
            self.assertEqual(db.execute("SELECT price_rub,duration_days,traffic_gb,ip_limit FROM tariffs WHERE id=?",(self.tid,)).fetchone(),(0,3,20,10))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tariffs").fetchone()[0],3)

    def test_concurrent_claims_and_durable_history(self):
        from concurrent.futures import ThreadPoolExecutor
        from vpn_issue_journal import reserve_trial,finish_trial
        with ThreadPoolExecutor(max_workers=8) as pool:
            states=list(pool.map(lambda _:reserve_trial(self.path,42,self.tid),range(8)))
        self.assertEqual(states.count("reserved"),1)
        self.assertEqual(states.count("used"),7)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO subscriptions VALUES(2,42,?,1)",(self.tid,))
        finish_trial(self.path,42,self.tid,2)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("DELETE FROM subscriptions WHERE id=2")
            self.assertEqual(db.execute("SELECT amount_rub,status FROM payments WHERE payment_id='trial:42'").fetchone(),(0,"paid"))
        self.assertEqual(reserve_trial(self.path,42,self.tid),"used")

    def test_historical_blocked_and_noncanonical(self):
        from vpn_issue_journal import reserve_trial
        self.assertEqual(reserve_trial(self.path,43,self.tid),"used")
        self.assertEqual(reserve_trial(self.path,44,self.tid),"used")
        self.assertEqual(reserve_trial(self.path,45,self.tid),"unavailable")
        self.assertEqual(reserve_trial(self.path,46,8),"unavailable")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE tariffs SET ip_limit=99 WHERE id=?",(self.tid,))
        self.assertEqual(reserve_trial(self.path,46,self.tid),"unavailable")


class AutoRenewNavigationTests(unittest.IsolatedAsyncioTestCase):
    setUp=CheckoutTests.setUp
    async def test_balance_children_and_explicit_switch(self):
        env=load_functions("handlers/profile.py",{"autorenew_content","set_autorenew_preference","deposit_menu_content"},
            dict(DB_PATH=self.path,sqlite3=sqlite3,escape=escape,expiry_presentation=expiry_presentation,
                get_user_balance=lambda _:0,types=SimpleNamespace(
                    InlineKeyboardButton=lambda **kw:kw,InlineKeyboardMarkup=lambda **kw:kw)))
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("ALTER TABLE subscriptions ADD COLUMN auto_renew INTEGER DEFAULT 0")
            db.execute("INSERT INTO subscriptions VALUES(4,42,1,2,'2099-01-01',1,1,0)")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("ALTER TABLE subscriptions ADD COLUMN xui_email TEXT")
            db.execute("UPDATE subscriptions SET xui_email='key-' || id")
        text,kb=env["autorenew_content"](42)
        self.assertIn("key-1",kb["inline_keyboard"][0][0]["text"])
        self.assertIn("недоступно",text)
        actions=[r[0]["callback_data"] for r in kb["inline_keyboard"]]
        self.assertEqual(actions,["autorenew_set:1:1","autorenew_set:2:1","balance_auto_renew"])
        self.assertTrue(env["set_autorenew_preference"](42,1,1))
        self.assertTrue(env["set_autorenew_preference"](42,1,1))
        self.assertFalse(env["set_autorenew_preference"](42,3,1))
        self.assertFalse(env["set_autorenew_preference"](42,4,1))
        _,kb=env["deposit_menu_content"](42)
        self.assertEqual(kb["inline_keyboard"][-1][0]["callback_data"],"balance_auto_renew")


class TrialCardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")

    async def test_trial_qr_guide_and_known_rejection(self):
        import logging
        from datetime import datetime
        from unittest.mock import patch
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.types import BufferedInputFile
        env=load_functions("handlers/payments.py",{"send_trial_card"},
            dict(DB_PATH=self.path,logging=logging,escape=escape,types=SimpleNamespace(
                BufferedInputFile=BufferedInputFile,InlineKeyboardButton=lambda **kw:kw,
                InlineKeyboardMarkup=lambda **kw:kw)))
        link="https://example.invalid/sub?a=1&b=2"
        result=dict(link=link,end_date=datetime(2027,1,1),subscription_id=42)
        msg=SimpleNamespace(answer_photo=AsyncMock(),answer=AsyncMock())
        with patch("payment_fulfillment._subscription_qr",return_value=b"PNG") as qr:
            await env["send_trial_card"](msg,result)
            qr.assert_called_once_with(link)
        msg.answer.assert_not_awaited()
        kwargs=msg.answer_photo.await_args.kwargs
        self.assertEqual(kwargs["photo"].data,b"PNG")
        self.assertIn("https://example.invalid/sub?a=1&amp;b=2",kwargs["caption"])
        self.assertIn("20 ГБ",kwargs["caption"])
        self.assertIn("Лимит IP: 10",kwargs["caption"])
        self.assertEqual(kwargs["reply_markup"]["inline_keyboard"][0][0],
            {"text":"📥 Установить ключ","callback_data":"notice_install_key_42"})
        msg.answer_photo.side_effect=TelegramBadRequest(method=None,message="photo invalid")
        with patch("payment_fulfillment._subscription_qr",return_value=b"PNG"):
            await env["send_trial_card"](msg,result)
        msg.answer.assert_awaited_once()
        self.assertEqual(msg.answer.await_args.args[0],kwargs["caption"])
        self.assertEqual(msg.answer.await_args.kwargs["reply_markup"],kwargs["reply_markup"])

    async def test_ambiguous_send_does_not_retry(self):
        import logging
        from datetime import datetime
        from unittest.mock import patch
        from aiogram.exceptions import TelegramNetworkError
        env=load_functions("handlers/payments.py",{"send_trial_card"},
            dict(DB_PATH=self.path,logging=logging,escape=escape,types=SimpleNamespace(
                BufferedInputFile=lambda *a,**kw:object(),InlineKeyboardButton=lambda **kw:kw,
                InlineKeyboardMarkup=lambda **kw:kw)))
        msg=SimpleNamespace(answer_photo=AsyncMock(side_effect=TelegramNetworkError(method=None,message="timeout")),
                            answer=AsyncMock())
        with patch("payment_fulfillment._subscription_qr",return_value=b"PNG"):
            with self.assertRaises(TelegramNetworkError):
                await env["send_trial_card"](msg,dict(link="https://example.invalid/sub",end_date=datetime(2027,1,1)))
        msg.answer_photo.assert_awaited_once()
        msg.answer.assert_not_awaited()


class UniversalRuntimeDefaultsTests(unittest.TestCase):
    def test_no_implicit_telegram_admin(self):
        paths=[ROOT/"bot.py",ROOT/"notification_manager.py",ROOT/"tax_manager.py",
               ROOT/"keyboards/keyboards.py",*list((ROOT/"handlers").glob("*.py")),
               *list((ROOT/"admin_modules").glob("*.py"))]
        old_id=str(812021000+55)
        for path in paths:
            with self.subTest(file=path.name):
                self.assertNotIn(old_id,path.read_text(encoding="utf-8"))

    def test_admin_logs_use_configured_identity_or_zero(self):
        import logging
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/"logs.db")
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE admin_logs(admin_id INTEGER,action TEXT,details TEXT,ip TEXT)")
            settings={"admin_id":"123456"}
            env=load_functions("admin_modules/auth.py",{"log_admin_action"},
                dict(DB_PATH=path,get_setting=settings.get,logger=logging.getLogger("test")))
            env["log_admin_action"](None,"configured")
            settings.clear()
            env["log_admin_action"](None,"unconfigured")
            settings["admin_id"]="invalid"
            env["log_admin_action"](None,"invalid")
            env["log_admin_action"](777,"explicit")
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT admin_id FROM admin_logs ORDER BY rowid").fetchall(),
                                 [(123456,),(0,),(0,),(777,)])

    def test_runtime_defaults_do_not_include_deployment_hosts(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ,{},clear=True):
            env={"__file__":str(ROOT/"runtime_config.py")}
            exec(compile((ROOT/"runtime_config.py").read_bytes(),"runtime_config.py","exec"),env)
            self.assertEqual(env["ADMIN_ALLOWED_HOSTS"],["localhost","127.0.0.1"])
            self.assertEqual(env["ADMIN_CORS_ORIGINS"],["http://localhost:8000","http://127.0.0.1:8000"])
        with patch.dict(os.environ,{"VPN4US_ADMIN_ALLOWED_HOSTS":"panel.example.com,localhost",
                                    "VPN4US_ADMIN_CORS_ORIGINS":"https://panel.example.com"},clear=True):
            env={"__file__":str(ROOT/"runtime_config.py")}
            exec(compile((ROOT/"runtime_config.py").read_bytes(),"runtime_config.py","exec"),env)
            self.assertEqual(env["ADMIN_ALLOWED_HOSTS"],["panel.example.com","localhost"])
            self.assertEqual(env["ADMIN_CORS_ORIGINS"],["https://panel.example.com"])

    def test_unconfigured_subscription_url_fails_closed(self):
        env=load_functions("utils/helpers.py",{"get_server_link"},dict(server_manager=SimpleNamespace(
            get_server_sub_url=lambda _:None,get_sub_url_for_server=lambda _:None)))
        with self.assertRaises(ValueError):
            env["get_server_link"](1,"example-sub")


class RetiredAchievementsTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_rewards_preserved_without_new_grants(self):
        from trigger_manager import TriggerManager
        manager=TriggerManager()
        with tempfile.TemporaryDirectory() as tmp:
            manager.db_path=str(Path(tmp)/"rewards.db")
            with sqlite3.connect(manager.db_path) as db:
                db.executescript("""
                    CREATE TABLE user_promocodes(id INTEGER,user_id INTEGER,promocode_id INTEGER,
                       code TEXT,discount_percent INTEGER,discount_amount REAL,is_used INTEGER,
                       expires_at TEXT,created_at TEXT,trigger_type TEXT,used_at TEXT);
                    INSERT INTO user_promocodes VALUES(1,42,7,'OLD',10,0,0,
                       '2099-01-01','2025-01-01','referrals',NULL);
                """)
            self.assertEqual(manager.check_and_apply_triggers(42,"referrals"),[])
            self.assertFalse(manager._give_promocode_to_user(42,{"id":7},"referrals"))
            self.assertTrue(manager.use_promocode(42,1))
            with sqlite3.connect(manager.db_path) as db:
                self.assertEqual(db.execute("SELECT id,is_used FROM user_promocodes").fetchall(),[(1,0)])

    async def test_achievement_admin_mutations_retired(self):
        import json
        from fastapi import Request,Form
        from fastapi.responses import RedirectResponse
        env=load_functions("admin_modules/promocodes.py",
            {"add_promocode","achievement_toggle","achievements_page"},
            dict(Request=Request,Form=Form,RedirectResponse=RedirectResponse,
                 check_auth=lambda _:True,json=json,sqlite3=sqlite3,
                 DB_PATH="must-not-be-opened",log_admin_action=Mock()))
        request=SimpleNamespace(form=AsyncMock(return_value={"code":"NEW","trigger_type":"referrals"}))
        self.assertEqual((await env["add_promocode"](request)).status_code,303)
        self.assertEqual((await env["achievement_toggle"](request,7)).status_code,303)
        self.assertEqual((await env["achievements_page"](request)).headers["location"],"/promocodes")
        env["log_admin_action"].assert_not_called()

    async def test_profile_no_achievements_button(self):
        env=load_functions("keyboards/keyboards.py",{"get_profile_keyboard"},
            dict(InlineKeyboardButton=lambda **kw:kw,InlineKeyboardMarkup=lambda **kw:kw))
        kb=env["get_profile_keyboard"]()
        labels=[b["text"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("🎫 Промокоды",labels)
        self.assertFalse(any("достижени" in label.lower() for label in labels))
        self.assertNotIn('href="/achievements"',(ROOT/"templates/base.html").read_text(encoding="utf-8"))
        self.assertNotIn('value="referrals"',(ROOT/"templates/promocodes.html").read_text(encoding="utf-8"))


class AdminUiCleanupTests(unittest.TestCase):
    def test_proxy_management_removed(self):
        source=(ROOT/"admin.py").read_text(encoding="utf-8")
        sidebar=(ROOT/"templates/base.html").read_text(encoding="utf-8")
        self.assertNotIn("proxy_router",source)
        self.assertNotIn('href="/proxy-users"',sidebar)
        self.assertFalse((ROOT/"admin_modules/proxy_users.py").exists())
        self.assertFalse((ROOT/"templates/proxy_users.html").exists())

    def test_referral_icon_and_mobile_layout(self):
        base=(ROOT/"templates/base.html").read_text(encoding="utf-8")
        referral=(ROOT/"templates/referral_settings.html").read_text(encoding="utf-8")
        self.assertIn('class="fas fa-gift"',base)
        self.assertIn('href="/referral-settings"',(ROOT/'templates/referrals.html').read_text())
        self.assertIn(".referral-tier-grid",referral)
        self.assertIn(".main-content .table-responsive",base)
