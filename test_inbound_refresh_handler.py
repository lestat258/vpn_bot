"""Run the actual Telegram refresh handler, including real local imports."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
from test_renewal_checkout import load_functions


class InboundRefreshHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.screen=AsyncMock()
        self.cb=SimpleNamespace(data="iv_refresh_2_9",from_user=SimpleNamespace(id=42),
            answer=AsyncMock(),message=SimpleNamespace(message_id=7,
                chat=SimpleNamespace(type="private",id=42),
                reply_markup=SimpleNamespace(inline_keyboard=[[SimpleNamespace(callback_data="iv_refresh_2_9")]])))
        self.env=load_functions("handlers/admin_servers.py",{"inbound_visibility_refresh"},
            dict(types=SimpleNamespace(CallbackQuery=object),ADMIN_ID=42,DB_PATH="test-db",
                 asyncio=asyncio,_visibility_screen=self.screen))
        for module in ("admin_form_navigation","form_navigation"):
            p=patch(module+".is_current_screen",return_value=True)
            m=p.start()
            self.addCleanup(p.stop)
            if module=="form_navigation":
                self.current=m
        p=patch("lifecycle_sync.run_cycle",return_value=dict(status="OK",added=2,already=14,skipped=5,review=0))
        self.run=p.start()
        self.addCleanup(p.stop)

    async def press(self):
        await self.env["inbound_visibility_refresh"](self.cb)

    async def test_result_rendered_after_sync(self):
        await self.press()
        self.run.assert_called_once_with("test-db",membership_target=(2,9))
        self.screen.assert_awaited_once_with(self.cb,2,selected=9,
            notice="Синхронизация: добавлено 2 · уже подключено 14 · пропущено 5 · требуют проверки 0")

    async def test_busy_and_failed_render_feedback(self):
        self.run.return_value={"status":"BUSY"}
        await self.press()
        self.assertIn("уже выполняется",self.screen.call_args.kwargs["notice"])
        self.run.side_effect=RuntimeError("test")
        await self.press()
        self.assertIn("не подтверждена",self.screen.call_args.kwargs["notice"])

    async def test_navigation_away_does_not_render_old_screen(self):
        self.current.return_value=False
        await self.press()
        self.run.assert_called_once()
        self.screen.assert_not_awaited()

    async def test_non_admin_does_not_sync(self):
        self.cb.from_user.id=43
        await self.press()
        self.run.assert_not_called()
        self.screen.assert_not_awaited()
