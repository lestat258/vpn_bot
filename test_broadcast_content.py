"""Offline test delivery and button policy."""
import unittest
from unittest.mock import AsyncMock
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


if __name__=="__main__":
    unittest.main()
