"""Versioned callback guard, using isolated navigation SQLite and fake Telegram."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
import screen_navigation as nav
import callback_navigation as guard


class Object(SimpleNamespace):
    def model_copy(self, *, update):
        return type(self)(**{**vars(self), **update})


class CallbackNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(nav, "NAV_DB_PATH", Path(tmp.name) / "navigation.db")
        p.start()
        self.addCleanup(p.stop)
        self.key = (100, 42)
        self.bot = Object(id=100, edit_message_text=AsyncMock(), delete_message=AsyncMock())
        self.message = Object(bot=self.bot, chat=Object(id=42, type="private"),
                              from_user=Object(id=100), message_id=7, text="Menu",
                              reply_markup=None, edit_text=AsyncMock(), answer=AsyncMock(),
                              delete=AsyncMock(), edit_reply_markup=AsyncMock())
        self.handler = AsyncMock()
        self.middleware = guard.CurrentCallbackNavigation()

    def keyboard(self, *values):
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=v, callback_data=v)] for v in values
        ] + [[InlineKeyboardButton(text="Pay", url="https://example.invalid/pay")]])

    def publish(self, *values, mid=7):
        kwargs, mapping = guard.prepare_buttons({"reply_markup": self.keyboard(*values)})
        guard.invalidate(self.key)
        nav._save(self.key, mid, "text")
        guard.remember(self.key, mid, mapping)
        self.message.message_id = mid
        self.message.reply_markup = kwargs["reply_markup"]
        return list(mapping)

    def event(self, value, **updates):
        return Object(**{"data": value, "message": self.message,
                         "from_user": Object(id=42), "answer": AsyncMock(), **updates})

    async def dispatch(self, event):
        return await self.middleware(self.handler, event, {})

    async def rejected(self, event):
        before = self.handler.await_count
        await self.dispatch(event)
        self.assertEqual(self.handler.await_count, before)
        event.answer.assert_awaited_once_with(guard.STALE, show_alert=True)

    async def test_campaign_notice_is_read_only_private_entry(self):
        value="campaign_open_m_"+"a"*24
        self.message.reply_markup=self.keyboard(value)
        await self.dispatch(self.event(value))
        self.handler.assert_awaited_once()
        await self.rejected(self.event(value,from_user=Object(id=43)))
        await self.rejected(self.event("campaign_open_m_"+"b"*24))
        self.message.reply_markup=self.keyboard("campaign_buy_m_"+"a"*24+"_tag")
        await self.rejected(self.event("campaign_buy_m_"+"a"*24+"_tag"))

    async def test_campaign_photo_stays_in_place_and_rotates_tokens(self):
        value="campaign_open_m_"+"a"*24
        self.message.text=None
        self.message.caption="Акция"
        self.message.photo=[Object(file_id="photo")]
        self.message.edit_caption=AsyncMock(return_value=self.message)
        self.message.reply_markup=self.keyboard(value)
        await self.dispatch(self.event(value))
        self.handler.assert_awaited_once()
        await nav.render_screen(self.message,"Условия",campaign_caption=True,reply_markup=self.keyboard("campaign_buy"))
        self.message.answer.assert_not_awaited()
        self.message.delete.assert_not_awaited()
        self.assertEqual(nav._read(self.key),(7,"photo"))
        self.message.reply_markup=self.message.edit_caption.await_args.kwargs["reply_markup"]
        token=self.message.reply_markup.inline_keyboard[0][0].callback_data
        await self.dispatch(self.event(token))
        self.assertEqual(self.handler.await_args.args[0].data,"campaign_buy")
        await nav.render_screen(self.message,"Счёт",campaign_caption=True,reply_markup=self.keyboard("campaign_check"),checkout_payment_id="fixture-payment")
        self.assertEqual(self.message.edit_caption.await_count,2)
        self.message.answer.assert_not_awaited()

    async def test_campaign_photo_long_caption_falls_back_to_text(self):
        self.message.text=None
        self.message.photo=[Object(file_id="photo")]
        self.message.edit_caption=AsyncMock()
        self.message.answer.return_value=self.message.model_copy(update={"message_id":8})
        await nav.render_screen(self.message,"x"*1025,campaign_caption=True,reply_markup=self.keyboard("my_keys"))
        self.message.edit_caption.assert_not_awaited()
        self.message.answer.assert_awaited_once()
        self.assertEqual(nav._read(self.key),(8,"text"))

    async def test_clean_only_valid_start_commands_in_private(self):
        for text in ("/start","/start m_"+"a"*24,"/start ref_123","/start@fixture_bot ref_42"):
            command=Object(bot=self.bot,chat=self.message.chat,from_user=Object(id=42),text=text,delete=AsyncMock())
            await nav._clean_command(command)
            command.delete.assert_awaited_once()
        for text in ("/start other","/start ref_abc","hello","100","/start m_"+"a"*23):
            command=Object(bot=self.bot,chat=self.message.chat,from_user=Object(id=42),text=text,delete=AsyncMock())
            await nav._clean_command(command)
            command.delete.assert_not_awaited()

    async def test_purchase_notice_sender_uses_owner_not_recipient(self):
        from purchase_admin_notifications import send
        with patch("payment_fulfillment._telegram_notify", new_callable=AsyncMock) as notify:
            await send(42, "Новая покупка", 123)
        self.assertEqual(notify.await_args.args, (42, "Новая покупка", None))
        self.assertFalse(notify.await_args.kwargs["include_guide"])
        button = notify.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.text, "Открыть профиль")
        self.assertEqual(button.callback_data, "notice_admin_user_123")

    async def test_purchase_notice_opens_profile_and_is_preserved(self):
        value = "notice_admin_user_123"
        for title in ("Новая покупка", "Продление подписки"):
            self.message.text = title + "\n\nПользователь: ID 123"
            self.message.reply_markup = self.keyboard(value)
            await self.dispatch(self.event(value))
            decoded = self.handler.await_args.args[0]
            self.assertEqual(decoded.data, "user_123")
            self.assertTrue(nav.significant_message(decoded.message))
            self.message.answer.return_value = self.message.model_copy(update={"message_id": 8})
            await nav._render_screen(decoded.message, "Карточка пользователя")
            self.message.edit_text.assert_not_awaited()
            self.message.delete.assert_not_awaited()
        self.assertEqual(self.handler.await_count, 2)
        await self.rejected(self.event(value, from_user=Object(id=43)))
        self.message.text = "Обычное сообщение"
        await self.rejected(self.event(value))
        self.message.text = "Новая покупка\n\nПользователь: ID 123"
        await self.rejected(self.event("notice_admin_user_456"))

    async def test_current_decoded_for_existing_handlers(self):
        token, other = self.publish("admin_balance_apply_test", "user_balance_42")
        await self.dispatch(self.event(token))
        decoded = self.handler.await_args.args[0]
        self.assertEqual(decoded.data, "admin_balance_apply_test")
        self.assertTrue(guard.displayed(decoded.message, decoded.data))
        self.assertTrue(guard.displayed(decoded.message, "user_balance_42"))
        self.assertEqual(decoded.message.reply_markup.inline_keyboard[-1][0].url,
                         "https://example.invalid/pay")

    async def test_duplicate_consumed(self):
        token, = self.publish("toggle_auto_renew_1")
        await self.dispatch(self.event(token))
        await self.rejected(self.event(token))

    async def test_other_current_button_remains_available(self):
        a,b = self.publish("read_one", "read_two")
        await self.dispatch(self.event(a))
        await self.dispatch(self.event(b))
        self.assertEqual(self.handler.await_count, 2)

    async def test_old_generation_same_message_and_action(self):
        old, = self.publish("toggle_auto_renew_1")
        previous = self.message.model_copy(update={})
        new, = self.publish("toggle_auto_renew_1")
        self.assertNotEqual(old, new)
        await self.rejected(self.event(old, message=previous))
        await self.dispatch(self.event(new))
        self.handler.assert_awaited_once()

    async def test_previous_message_rejected(self):
        old, = self.publish("admin_delete_tariff_execute_1")
        previous = self.message.model_copy(update={})
        self.publish("admin_tariffs", mid=8)
        await self.rejected(self.event(old, message=previous))

    async def test_home_invalidates_tokens(self):
        token, = self.publish("user_block_43")
        guard.invalidate(self.key)
        await self.rejected(self.event(token))

    async def test_restart_reads_persisted_tokens(self):
        token, = self.publish("my_keys")
        self.middleware = guard.CurrentCallbackNavigation()
        await self.dispatch(self.event(token))
        self.handler.assert_awaited_once()
        self.middleware = guard.CurrentCallbackNavigation()
        await self.rejected(self.event(token))

    async def test_wrong_actor_rejected_without_consuming(self):
        token, = self.publish("admin_backup_menu")
        await self.rejected(self.event(token, from_user=Object(id=43)))
        await self.dispatch(self.event(token))
        self.handler.assert_awaited_once()

    async def test_wrong_bot_rejected(self):
        token, = self.publish("my_keys")
        msg = self.message.model_copy(update={"from_user": Object(id=999)})
        await self.rejected(self.event(token, message=msg))

    async def test_group_and_missing_message_rejected(self):
        token, = self.publish("my_keys")
        msg = self.message.model_copy(update={"chat": Object(id=42,type="group")})
        await self.rejected(self.event(token,message=msg))
        await self.rejected(self.event(token,message=None))

    async def test_forged_or_absent_button_rejected(self):
        token, = self.publish("my_keys")
        await self.rejected(self.event("nav:forged"))
        msg = self.message.model_copy(update={"reply_markup": self.keyboard("other")})
        await self.rejected(self.event(token,message=msg))

    async def test_legacy_mutation_never_bypasses_guard(self):
        self.message.reply_markup = self.keyboard("admin_balance_apply_old")
        await self.rejected(self.event("admin_balance_apply_old"))

    async def test_paid_guide_notification_allowed(self):
        self.message.reply_markup = self.keyboard("paid_key_guide")
        await self.dispatch(self.event("paid_key_guide"))
        self.handler.assert_awaited_once()

    async def test_manual_install_notice_is_preserved_and_routes(self):
        self.message.text="🎉 Администратор выдал вам ключ!\nКлюч"
        self.message.reply_markup=self.keyboard("install_key_83","admin_balance_apply_old")
        self.assertTrue(nav.significant_message(self.message))
        await self.dispatch(self.event("install_key_83"))
        self.handler.assert_awaited_once()
        await self.rejected(self.event("admin_balance_apply_old"))

    async def test_custom_key_notice_marker_preserves_and_routes(self):
        self.message.text="Произвольный настроенный текст выдачи"
        self.message.reply_markup=self.keyboard("notice_install_key_83","admin_balance_apply_old")
        self.assertTrue(nav.significant_message(self.message))
        await self.dispatch(self.event("notice_install_key_83"))
        decoded=self.handler.await_args.args[0]
        self.assertEqual(decoded.data,"install_key_83")
        self.assertTrue(nav.significant_message(decoded.message))
        await self.rejected(self.event("admin_balance_apply_old"))

    async def test_old_raw_install_button_rejected(self):
        self.message.text="Old menu"
        self.message.reply_markup=self.keyboard("install_key_83")
        await self.rejected(self.event("install_key_83"))

    async def test_trial_notification_allowed(self):
        self.message.text = "✅ Пробная подписка создана!\nКлюч"
        self.message.reply_markup = self.keyboard("my_keys", "back_to_main")
        await self.dispatch(self.event("my_keys"))
        await self.dispatch(self.event("back_to_main"))
        self.assertEqual(self.handler.await_count, 2)

    async def test_reminder_notification_allowed_but_old_menu_not(self):
        self.message.reply_markup = self.keyboard("back_to_tariffs")
        await self.rejected(self.event("back_to_tariffs"))
        self.message.text = "🚨 Ваша подписка истекает завтра!"
        await self.dispatch(self.event("back_to_tariffs"))
        self.handler.assert_awaited_once()

    async def test_expiry_renewal_notice_only_allows_read_only_entry(self):
        self.message.reply_markup = self.keyboard("expiry_renew_select", "extend_tariff_1_2")
        await self.rejected(self.event("expiry_renew_select"))
        for headline in guard.EXPIRY_RENEW_PREFIXES:
            self.message.text = headline + "Ключ"
            self.assertTrue(nav.significant_message(self.message))
            await self.dispatch(self.event("expiry_renew_select"))
            await self.rejected(self.event("extend_tariff_1_2"))
        self.assertEqual(self.handler.await_count,3)
        await self.rejected(self.event("expiry_renew_select",from_user=Object(id=43)))

    async def test_targeted_expiry_notice_routes_only_to_exact_key(self):
        value="expiry_renew_key_83"
        self.message.reply_markup=self.keyboard(value,"extend_tariff_1_83")
        await self.rejected(self.event(value))
        for headline in guard.EXPIRY_RENEW_PREFIXES:
            self.message.text=headline+"Ключ 83"
            await self.dispatch(self.event(value))
            decoded=self.handler.await_args.args[0]
            self.assertEqual(decoded.data,"renew_from_key_83")
            self.assertTrue(nav.significant_message(decoded.message))
            await self.rejected(self.event("extend_tariff_1_83"))
            await self.rejected(self.event("expiry_renew_key_84"))
            await self.rejected(self.event(value,from_user=Object(id=43)))
        self.assertEqual(self.handler.await_count,3)

    async def test_update_notice_allows_confirmation_entry_only(self):
        target="a"*40
        entry="upd_notice_"+target
        direct="upd_do_i_"+target
        self.message.reply_markup=self.keyboard(entry,direct,"back_to_tariffs")
        await self.rejected(self.event(entry))
        self.message.text="📦 Доступно обновление VPN4US · TEST\n\nНовая версия: "+target[:12]+"\n"
        self.assertTrue(nav.significant_message(self.message))
        await self.dispatch(self.event(entry))
        await self.rejected(self.event(direct))
        await self.rejected(self.event("back_to_tariffs"))
        await self.rejected(self.event(entry,from_user=Object(id=43)))
        self.message.text=self.message.text.replace(target[:12],"b"*12)
        await self.rejected(self.event(entry))
        self.handler.assert_awaited_once()

    async def test_dismiss_is_limited_to_update_notifications(self):
        value="upd_dismiss"
        self.message.reply_markup=self.keyboard(value,"back_to_tariffs")
        await self.rejected(self.event(value))
        for headline in guard.UPDATE_RESULT_PREFIXES:
            self.message.text=headline+"\nVPN4US · TEST\nВерсия: abc"
            self.assertTrue(nav.significant_message(self.message))
            await self.dispatch(self.event(value))
            await self.rejected(self.event("back_to_tariffs"))
        for headline in guard.UPDATE_NOTICE_PREFIXES+guard.UPDATE_DISCOVERY_PREFIXES:
            self.message.text=headline+"\nВерсия: abc"
            await self.dispatch(self.event(value))
            await self.rejected(self.event("back_to_tariffs"))
        await self.rejected(self.event(value,from_user=Object(id=43)))
        self.message.text="✅ Обновление успешно завершено\n\nWrong service"
        await self.rejected(self.event(value))
        self.handler.assert_awaited()
        self.assertEqual(self.handler.await_count,len(guard.UPDATE_MESSAGE_PREFIXES))

    async def test_navigation_db_error_fails_closed(self):
        token, = self.publish("admin_backup_menu")
        with patch.object(guard,"consume",side_effect=__import__("sqlite3").OperationalError("locked")):
            await self.rejected(self.event(token))

    async def test_renderer_rotates_tokens_on_in_place_edit(self):
        old, = self.publish("my_keys")
        old_message = self.message.model_copy(update={})
        self.message.edit_text.return_value = self.message
        await nav.render_screen(self.message,"Next",reply_markup=self.keyboard("my_keys"))
        markup = self.message.edit_text.await_args.kwargs["reply_markup"]
        new = markup.inline_keyboard[0][0].callback_data
        self.message.reply_markup = markup
        await self.rejected(self.event(old,message=old_message))
        await self.dispatch(self.event(new))
        self.handler.assert_awaited_once()

    async def test_command_edit_rotates_tokens(self):
        old, = self.publish("my_keys")
        previous = self.message.model_copy(update={})
        command = Object(bot=self.bot,chat=self.message.chat,from_user=Object(id=42),
                         text="/profile",answer=AsyncMock(),delete=AsyncMock())
        self.bot.edit_message_text.return_value = self.message
        await nav.render_command(command,"Profile",reply_markup=self.keyboard("my_keys"))
        markup = self.bot.edit_message_text.await_args.kwargs["reply_markup"]
        self.message.reply_markup = markup
        await self.rejected(self.event(old,message=previous))
        await self.dispatch(self.event(markup.inline_keyboard[0][0].callback_data))
        self.handler.assert_awaited_once()

    async def test_ambiguous_render_disables_previous_token(self):
        old, = self.publish("my_keys")
        from aiogram.exceptions import TelegramNetworkError
        self.message.edit_text.side_effect = TelegramNetworkError(method=None,message="timeout")
        with self.assertRaises(TelegramNetworkError):
            await nav.render_screen(self.message,"Next",reply_markup=self.keyboard("my_keys"))
        await self.rejected(self.event(old))

    def test_tokens_fit_telegram_limit_and_preserve_url(self):
        original = self.keyboard("a"*64)
        kwargs, mapping = guard.prepare_buttons({"reply_markup":original})
        self.assertEqual(list(mapping.values()),["a"*64])
        self.assertLessEqual(len(next(iter(mapping)).encode()),64)
        self.assertEqual(original.inline_keyboard[0][0].callback_data,"a"*64)
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[-1][0].url,"https://example.invalid/pay")
