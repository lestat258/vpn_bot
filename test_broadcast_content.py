"""Offline test delivery and button policy."""
import asyncio
import logging
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from fastapi.responses import PlainTextResponse, RedirectResponse
from test_renewal_checkout import load_functions
from broadcast_content import validate_button, configured_admin_id, deliver_content
from admin_broadcast import Previews


class ContentTests(unittest.IsolatedAsyncioTestCase):
    def test_links(self):
        self.assertIsNone(validate_button("",""))
        self.assertEqual(validate_button("Сайт","https://vpn4us.ru/"),("Сайт","https://vpn4us.ru/"))
        for label,url in [("","https://example.com"),("Кнопка",""),("x"*65,"https://example.com"),
                          ("Кнопка","javascript:alert(1)"),("Кнопка","http://example.com"),
                          ("Кнопка","https://user:pass@example.com"),("Кнопка","https://example.com:22"),
                          ("Кнопка","https://example.com\\@evil.com"),("Кнопка","https://a.com/\n")]:
            # Trailing whitespace is trimmed intentionally; embedded controls are not.
            if url.endswith("\n"):
                url="https://a.com/\npath"
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_button(label,url)

    def test_admin_id(self):
        self.assertEqual(configured_admin_id("123"),123)
        for value in (None,0,-1,"@admin","123,456",True,"9"*20):
            with self.assertRaises(ValueError):
                configured_admin_id(value)

    def test_peek_is_session_bound_and_preserves_confirmation(self):
        p=Previews()
        payload=("text",b"photo",("Сайт","https://vpn4us.ru"))
        token=p.create("session",payload,"active","",(123,))
        self.assertEqual(p.peek("session",token)[0],payload)
        with self.assertRaises(ValueError):
            p.peek("other",token)
        self.assertEqual(p.take("session",token)[0],payload)
        with self.assertRaises(ValueError):
            p.peek("session",token)

    async def test_text_and_photo_share_buttons(self):
        bot=AsyncMock()
        button=("Сайт","https://vpn4us.ru")
        await deliver_content(bot,123,"hello",None,button)
        kwargs=bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"],123)
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].url,button[1])
        await deliver_content(bot,123,"",b"jpeg",button)
        self.assertIsNone(bot.send_photo.await_args.kwargs["caption"])
        self.assertEqual(bot.send_photo.await_args.kwargs["chat_id"],123)
        self.assertEqual(bot.send_photo.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text,button[0])

    async def test_own_bot_text_and_photo_campaign_is_callback(self):
        bot=AsyncMock()
        bot.me.return_value=SimpleNamespace(username="fixture_bot")
        code="m_"+"a"*24
        url="https://t.me/fixture_bot?start="+code
        await deliver_content(bot,123,"campaign",None,("Открыть",url))
        item=bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(item.callback_data,"campaign_open_"+code)
        self.assertIsNone(item.url)
        await deliver_content(bot,123,"campaign",b"photo",("Открыть",url))
        photo_button=bot.send_photo.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(photo_button.callback_data,"campaign_open_"+code)
        self.assertIsNone(photo_button.url)
        for external in (url.replace("fixture_bot","another_bot"),url+"&x=1"):
            await deliver_content(bot,123,"campaign",None,("Открыть",external))
            self.assertEqual(bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url,external)
        bot.me.side_effect=TimeoutError
        await deliver_content(bot,123,"campaign",None,("Открыть",url))
        self.assertEqual(bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url,url)


class TestRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_only_preview_uses_server_payload_and_keeps_confirm_token(self):
        p=Previews()
        payload=("approved",b"jpeg",("Сайт","https://vpn4us.ru"),200,None)
        token=p.create("session",payload,"active","",(123,456))
        fields={"csrf":p.csrf("session"),"preview_token":token,
                "telegram_id":"999","message":"tampered"}
        @asynccontextmanager
        async def form(**kwargs):
            yield fields
        bounded=AsyncMock(return_value=SimpleNamespace(form=form))
        auth=Mock(return_value=False)
        send=AsyncMock()
        preview_page=Mock(return_value="preview")
        page=Mock(return_value="error")
        env=load_functions("admin_modules/broadcast.py",{"test_broadcast"},dict(
            Request=object,check_auth=auth,bounded_form_request=bounded,
            previews=p,test_send_lock=asyncio.Lock(),last_test_send=None,
            time=SimpleNamespace(monotonic=lambda:100),asyncio=asyncio,
            send_admin_preview=send,preview_page=preview_page,page=page,
            LOG=logging.getLogger(__name__),PlainTextResponse=PlainTextResponse,
            RedirectResponse=RedirectResponse))
        route=env["test_broadcast"]
        request=SimpleNamespace(cookies={"session_id":"session"})
        self.assertEqual((await route(request)).status_code,303)
        bounded.assert_not_awaited()
        auth.return_value=True
        fields["csrf"]="wrong"
        self.assertEqual((await route(request)).status_code,403)
        send.assert_not_awaited()
        fields["csrf"]=p.csrf("session")
        self.assertEqual(await route(request),"preview")
        send.assert_awaited_once_with(*payload[:3])
        self.assertEqual(p.peek("session",token)[0],payload)
        self.assertEqual(await route(request),"preview")
        self.assertEqual(preview_page.call_args.kwargs["status"],429)
        self.assertEqual(send.await_count,1)
        p.take("session",token)
        self.assertEqual(await route(request),"error")
        self.assertEqual(send.await_count,1)


if __name__=="__main__":
    unittest.main()
