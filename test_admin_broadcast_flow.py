"""V23 Telegram composer safety tests: mocks only, no live Telegram."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from aiogram import Router
from states import AdminBroadcast
from admin_broadcast_flow import register
from admin_broadcast_flow import LimitedBuffer, read_content, draft_fresh, summary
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
        with patch("admin_broadcast_flow.time.monotonic",return_value=2000):
            self.assertTrue(draft_fresh({"started":1999}))
            self.assertFalse(draft_fresh({"started":0}))
            self.assertFalse(draft_fresh({}))

    def test_partial_draft_card_and_skip_preserves_existing_button(self):
        from admin_broadcast_flow import draft_card,button_keyboard,content_keyboard,audiences_keyboard
        card=draft_card({"message":"&lt;demo&gt;","photo":None,"button":("Link","https://example.invalid")})
        self.assertIn("Текст: &lt;demo&gt;",card)
        self.assertIn("Кнопка: Link",card)
        self.assertIn("Получатели: —",card)
        buttons={b.text:b.callback_data for row in button_keyboard({"button":("Link","https://example.invalid")}).inline_keyboard for b in row}
        self.assertEqual(buttons["Пропустить"],"bc23_keep_button")
        self.assertEqual(buttons["Без кнопки"],"bc23_skip")
        self.assertEqual(content_keyboard({"message":"text"}).inline_keyboard[0][0].callback_data,"bc23_keep_content")
        self.assertEqual(content_keyboard({}).inline_keyboard[0][0].callback_data,"bc23_cancel")
        self.assertIn("bc23_keep_audience",[b.callback_data for row in audiences_keyboard({"kind":"active"}).inline_keyboard for b in row])

    def test_summary_does_not_render_admin_supplied_html(self):
        out=summary({"message":"&lt;script&gt;","photo":None,"kind":"active","targets":(1,2),
                     "button":("Сайт < test","https://vpn4us.ru/?a=1&b=2")})
        self.assertIn("&lt;script&gt;",out)
        self.assertIn("· 2",out)
        self.assertIn("&amp;b=2",out)


class TelegramConfirmTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        router=Router()
        register(router,42)
        self.action=router.callback_query.handlers[0].callback
        self.fields={"message":"test","photo":None,"button":None,"kind":"active",
                     "ids":"","targets":(1,2)}
        self.state=SimpleNamespace(get_state=AsyncMock(return_value=AdminBroadcast.confirm.state),
                                   get_data=AsyncMock(return_value=self.fields),
                                   clear=AsyncMock(),set_data=AsyncMock())
        self.callback=SimpleNamespace(data="bc23_send",answer=AsyncMock(),bot=object())

    async def test_changed_audience_does_not_send(self):
        with patch("admin_broadcast_flow.private_admin",return_value=True), \
             patch("admin_broadcast_flow.callback_is_current",return_value=True), \
             patch("admin_broadcast_flow.draft_fresh",return_value=True), \
             patch("admin_broadcast_flow.recipients",return_value=(1,3)), \
             patch("admin_broadcast_flow.show",new_callable=AsyncMock) as show, \
             patch("admin_broadcast_flow.enqueue_broadcast") as enqueue:
            await self.action(self.callback,self.state)
            enqueue.assert_not_called()
            self.assertEqual(show.await_args.args[2],AdminBroadcast.audience)

    async def test_test_only_sends_to_configured_admin(self):
        self.callback.data="bc23_test"
        with patch("admin_broadcast_flow.private_admin",return_value=True), \
             patch("admin_broadcast_flow.callback_is_current",return_value=True), \
             patch("admin_broadcast_flow.draft_fresh",return_value=True), \
             patch("admin_broadcast_flow.deliver_content",new_callable=AsyncMock) as deliver, \
             patch("admin_broadcast_flow.show",new_callable=AsyncMock), \
             patch("admin_broadcast_flow.enqueue_broadcast") as enqueue:
            await self.action(self.callback,self.state)
            deliver.assert_awaited_once_with(self.callback.bot,42,"test",None,None)
            enqueue.assert_not_called()
            self.state.clear.assert_not_awaited()

    async def test_unauthorized_callback_does_not_send(self):
        with patch("admin_broadcast_flow.private_admin",return_value=False), \
             patch("admin_broadcast_flow.enqueue_broadcast") as enqueue:
            await self.action(self.callback,self.state)
            enqueue.assert_not_called()
            self.state.get_state.assert_not_awaited()


if __name__=="__main__":
    unittest.main()


class RepeatFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeat_uses_shared_history_and_never_enqueues(self):
        from admin_broadcast_flow import open_broadcast
        callback=SimpleNamespace(answer=AsyncMock(),message=object())
        state=SimpleNamespace()
        saved=dict(message="{referral_link}",photo=b"jpeg",button=("Share","{referral_share}"),kind="active",ids="",legacy=False)
        with patch("admin_broadcast_flow.repeat_content",return_value=saved) as load, \
             patch("admin_broadcast_flow.show",new_callable=AsyncMock) as show, \
             patch("admin_broadcast_flow.enqueue_broadcast") as enqueue:
            await open_broadcast(callback,state,42,"bc23_repeat_7",None)
            load.assert_called_once()
            self.assertEqual(load.call_args.args[1],7)
            fields=show.await_args.args[-1]
            self.assertEqual((fields["message"],fields["photo"],fields["button"],fields["due_at"]),
                             ("{referral_link}",b"jpeg",("Share","{referral_share}"),None))
            self.assertEqual(show.await_args.args[2],AdminBroadcast.audience)
            enqueue.assert_not_called()

    async def test_cancelled_history_is_selectable(self):
        from admin_broadcast_flow import open_broadcast
        callback=SimpleNamespace(answer=AsyncMock(),message=object())
        rows=[(7,"Сохранённое сообщение","all","cancelled",0),(8,"Ожидает","all","pending",0)]
        with patch("admin_broadcast_flow.recent_history",return_value=rows), \
             patch("admin_broadcast_flow.render_screen",new_callable=AsyncMock) as screen:
            await open_broadcast(callback,object(),42,"bc23_history_0",None)
            buttons=screen.await_args.kwargs["reply_markup"].inline_keyboard
            flat=[b for row in buttons for b in row]
            self.assertTrue(any(b.callback_data=="bc23_repeat_7" for b in flat))
            self.assertFalse(any(b.callback_data=="bc23_repeat_8" for b in flat))

    async def test_repeat_blocked_when_form_active(self):
        from admin_broadcast_flow import open_broadcast
        callback=SimpleNamespace(answer=AsyncMock())
        with patch("admin_broadcast_flow.repeat_content") as load:
            await open_broadcast(callback,object(),42,"bc23_repeat_7",AdminBroadcast.confirm.state)
            load.assert_not_called()

    def test_summary_renders_same_sample_link(self):
        out=summary({"message":"{referral_link}","photo":None,"kind":"active","targets":(1,),
                     "button":("Share","{referral_share}")})
        self.assertIn("https://t.me/example_vpn_bot?start=ref_123456789",out)
        self.assertIn("https://t.me/share/url?",out)
