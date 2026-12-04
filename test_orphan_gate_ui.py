"""Disabled orphan removal must not produce an actionable confirmation."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from fastapi.responses import PlainTextResponse, RedirectResponse
from admin_broadcast import Previews
from test_renewal_checkout import load_functions


class OrphanGateUITests(unittest.IsolatedAsyncioTestCase):
    async def test_bot_disabled_gate_shows_read_only_detail(self):
        preview=Mock()
        render=AsyncMock()
        back=Mock(return_value="back")
        callback=SimpleNamespace(message=object())
        env=load_functions("handlers/admin.py",{"_sync_confirm_screen"},
            dict(_sync_previews=preview,ADMIN_ID=42,render_screen=render,get_back_keyboard=back))
        with patch("orphan_key_removal.activated",return_value=False):
            await env["_sync_confirm_screen"](callback,{"action":"orphan"},"Кандидат")
        preview.create.assert_not_called()
        back.assert_called_once_with("admin_sync_orphans_0")
        self.assertIn("Ключ не удалён",render.await_args.args[1])
        self.assertEqual(render.await_args.kwargs["reply_markup"],"back")

    async def test_web_disabled_gate_shows_no_confirmation(self):
        previews=Previews()
        preview_create=Mock(wraps=previews.create)
        previews.create=preview_create
        svc=SimpleNamespace(orphan_preview=Mock(return_value={"action":"orphan"}),
                            describe=Mock(return_value="Кандидат"))
        page=Mock(return_value="read-only")
        request=SimpleNamespace(cookies={"session_id":"abc"},
            form=AsyncMock(return_value={"csrf":previews.csrf("abc"),"action":"orphan","fingerprint":"f"*16}))
        env=load_functions("admin_modules/synchronization.py",{"synchronization_action"},
            dict(Request=object,check_auth=Mock(return_value=True),previews=previews,service=svc,
                 page=page,DB_PATH="unused.db",asyncio=asyncio,
                 PlainTextResponse=PlainTextResponse,RedirectResponse=RedirectResponse))
        with patch("orphan_key_removal.activated",return_value=False):
            self.assertEqual(await env["synchronization_action"](request),"read-only")
        preview_create.assert_not_called()
        self.assertNotIn("confirmation",page.call_args.kwargs)
        self.assertIn("Ключ не удалён",page.call_args.kwargs["message"])


if __name__=="__main__":
    unittest.main()
