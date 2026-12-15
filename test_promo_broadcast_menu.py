import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from aiogram import types
from promo_broadcast_menu import available_promos
from test_renewal_checkout import load_functions


class PromoBroadcastMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE promocodes(code TEXT,discount_percent INTEGER,valid_until TEXT,
                    trigger_type TEXT,is_active INTEGER,created_at TEXT);
                INSERT INTO promocodes VALUES
                    ('ACTIVE',10,NULL,'manual',1,'2026-01-02'),
                    ('EXPIRED',20,'2000-01-01','manual',1,'2026-01-03'),
                    ('RETIRED',30,NULL,'referrals',1,'2026-01-04'),
                    ('DISABLED',40,NULL,'manual',0,'2026-01-05');
            """)
        self.renderer=AsyncMock()
        self.callback=SimpleNamespace(from_user=SimpleNamespace(id=42),message=object(),answer=AsyncMock())
        env=load_functions("handlers/admin.py",{"admin_broadcast_promo_menu"},
            dict(DB_PATH=self.path,types=types,ADMIN_ID=42,private_admin=lambda callback,owner:callback.from_user.id==owner,
                 render_screen=self.renderer))
        self.menu=env["admin_broadcast_promo_menu"]

    async def test_flat_menu_and_filter(self):
        self.assertEqual(available_promos(self.path),[("ACTIVE",10,None)])
        await self.menu(self.callback)
        markup=self.renderer.await_args.kwargs["reply_markup"]
        self.assertEqual([b.callback_data for row in markup.inline_keyboard for b in row],
                         ["broadcast_promo_ACTIVE","admin_back_to_menu"])

    async def test_empty_menu(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE promocodes SET is_active=0")
        await self.menu(self.callback)
        self.assertIn("Нет активных промокодов",self.renderer.await_args.args[1])
        self.assertEqual(len(self.renderer.await_args.kwargs["reply_markup"].inline_keyboard),1)

    async def test_not_admin(self):
        self.callback.from_user.id=43
        await self.menu(self.callback)
        self.renderer.assert_not_awaited()


    async def test_promo_opens_shared_composer(self):
        import asyncio
        from html import escape
        from unittest.mock import patch
        env=load_functions("handlers/admin.py",{"broadcast_promo_confirm"},
            dict(DB_PATH=self.path,types=types,ADMIN_ID=42,asyncio=asyncio,escape=escape,
                 FSMContext=object,private_admin=lambda callback,owner:callback.from_user.id==owner,
                 callback_is_current=lambda callback:True))
        self.callback.data="broadcast_promo_ACTIVE"
        state=SimpleNamespace(get_state=AsyncMock(return_value=None),set_data=AsyncMock())
        with patch("admin_broadcast_flow.select",new_callable=AsyncMock) as select, \
             patch("admin_broadcast_flow.enqueue_broadcast") as enqueue:
            await env["broadcast_promo_confirm"](self.callback,state)
            fields=state.set_data.await_args.args[0]
            self.assertIn("ACTIVE",fields["message"])
            self.assertIn("10%",fields["message"])
            self.assertIsNone(fields["photo"])
            select.assert_awaited_once_with(self.callback,state,"all")
            enqueue.assert_not_called()
            self.callback.data="broadcast_promo_EXPIRED"
            state.set_data.reset_mock()
            select.reset_mock()
            await env["broadcast_promo_confirm"](self.callback,state)
            state.set_data.assert_not_awaited()
            select.assert_not_awaited()
