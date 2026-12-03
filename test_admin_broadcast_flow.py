"""V23 Telegram composer safety tests: mocks only, no live Telegram."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from handlers.admin_broadcast_flow import LimitedBuffer, read_content, draft_fresh, summary
from broadcast_media import MAX_PHOTO_BYTES


class BroadcastFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_text_is_escaped(self):
        message=SimpleNamespace(photo=None,document=None,text="<b>& hello")
        self.assertEqual(await read_content(message),("&lt;b&gt;&amp; hello",None))

    async def test_reject_command_or_empty_input(self):
        for text in ("/start",None,"   "):
            with self.assertRaises(ValueError):
                await read_content(SimpleNamespace(photo=None,document=None,text=text))

    async def test_reject_oversized_before_download(self):
        bot=SimpleNamespace(download=AsyncMock())
        msg=SimpleNamespace(photo=[SimpleNamespace(file_size=MAX_PHOTO_BYTES+1)],document=None,bot=bot)
        with self.assertRaises(ValueError):
            await read_content(msg)
        bot.download.assert_not_awaited()

    def test_buffer_limit(self):
        with LimitedBuffer() as buf:
            buf.write(b"x"*MAX_PHOTO_BYTES)
            with self.assertRaises(ValueError):
                buf.write(b"x")

    def test_expiry(self):
        with patch("handlers.admin_broadcast_flow.time.monotonic",return_value=2000):
            self.assertTrue(draft_fresh({"started":1999}))
            self.assertFalse(draft_fresh({"started":0}))
            self.assertFalse(draft_fresh({}))

    def test_summary_does_not_render_admin_supplied_html(self):
        out=summary({"message":"&lt;script&gt;","photo":None,"kind":"active","targets":(1,2),
                     "button":("Сайт < test","https://vpn4us.ru/?a=1&b=2")})
        self.assertIn("&lt;script&gt;",out)
        self.assertIn("· 2",out)
        self.assertIn("&amp;b=2",out)


if __name__=="__main__":
    unittest.main()
