from bot_text_defaults import DEFAULT_TEXTS
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
import screen_navigation as nav


class PersistentNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p=patch.object(nav,"NAV_DB_PATH",Path(tmp.name)/"nav.db")
        p.start()
        self.addCleanup(p.stop)
        self.bot=SimpleNamespace(id=100,edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),edit_message_reply_markup=AsyncMock())
        self.chat=SimpleNamespace(id=42,type="private")
        self.key=(100,42)

    def message(self,mid=1,*,command=False,text="Menu",result_id=2,markup=None):
        result=SimpleNamespace(message_id=result_id)
        return SimpleNamespace(chat=self.chat,bot=self.bot,message_id=mid,
            from_user=SimpleNamespace(id=42 if command else 100),text=text,caption=None,
            reply_markup=markup,edit_text=AsyncMock(return_value=SimpleNamespace(message_id=mid)),
            answer=AsyncMock(return_value=result),delete=AsyncMock(),
            edit_reply_markup=AsyncMock(),edit_media=AsyncMock(return_value=SimpleNamespace(message_id=mid)),
            answer_photo=AsyncMock(return_value=result))

    def payment_db(self):
        import sqlite3
        path=nav.NAV_DB_PATH.parent/"payments.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,status TEXT)")
            db.executemany("INSERT INTO payments VALUES(?,?,?)",
                           [("paid",42,"paid"),("pending",42,"pending"),
                            ("foreign",43,"paid"),("canceled",42,"canceled")])
        return path

    async def test_checkout_cleanup_is_exact_and_preserves_pending_orders(self):
        path=self.payment_db()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="pending")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_not_awaited()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="foreign")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_not_awaited()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="paid")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=7)
        self.assertIsNone(nav._read(self.key))
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_awaited_once()

    async def test_verified_deferred_checkout_is_retired_but_unpaid_is_preserved(self):
        import sqlite3
        path=self.payment_db()
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE payment_processing(payment_id TEXT,payment_state TEXT,is_legacy INTEGER,refund_state TEXT,vpn_state TEXT)")
            db.execute("CREATE TABLE deferred_payment_outbox(payment_id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO payments VALUES('waiting',42,'pending')")
            db.execute("INSERT INTO payment_processing VALUES('waiting','verified',0,'none','not_started')")
            db.execute("INSERT INTO deferred_payment_outbox VALUES('waiting')")
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="pending")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_not_awaited()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="waiting")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=7)
        self.assertIsNone(nav._read(self.key))

    async def test_navigation_reusing_message_cannot_be_deleted_by_old_payment(self):
        path=self.payment_db()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="paid")
        await nav.render_command(self.message(command=True),"Profile")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(nav._read(self.key),(7,"text"))

    async def test_command_checkout_cancellation_removes_only_current_screen(self):
        path=self.payment_db()
        await nav.render_command(self.message(command=True,result_id=7),"Checkout",
                                 checkout_payment_id="canceled")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=7)

    async def test_checkout_cleanup_removes_link_if_telegram_refuses_deletion(self):
        path=self.payment_db()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="paid")
        self.bot.delete_message.side_effect=TelegramBadRequest(method=None,message="message can't be deleted")
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=42,message_id=7,reply_markup=None)
        self.assertIsNone(nav._read(self.key))
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_awaited_once()

    async def test_checkout_cleanup_retries_after_network_failure(self):
        path=self.payment_db()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="paid")
        error=TelegramNetworkError(method=None,message="timeout")
        self.bot.delete_message.side_effect=error
        self.bot.edit_message_reply_markup.side_effect=error
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.assertEqual(nav._read(self.key),(7,"text"))
        self.bot.delete_message.side_effect=None
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.assertIsNone(nav._read(self.key))
        self.assertEqual(self.bot.delete_message.await_count,2)

    async def test_checkout_cleanup_does_not_touch_keyboard_anchor(self):
        path=self.payment_db()
        await nav.render_screen(self.message(mid=7),"Checkout",checkout_payment_id="paid")
        nav._save_anchor(self.key,7)
        await nav.prune_checkout_screens(self.bot,db_path=path)
        self.bot.delete_message.assert_not_awaited()
        self.bot.edit_message_reply_markup.assert_not_awaited()

    async def test_technical_notice_deleted_after_delay_not_active_screen(self):
        user=self.message(command=True,text="unknown",result_id=9)
        with patch.object(nav.time,"time",return_value=1000):
            await nav.technical_notice(user,"Help")
        await nav.prune_technical_notices(self.bot,now=1014)
        self.bot.delete_message.assert_not_awaited()
        await nav.prune_technical_notices(self.bot,now=1015)
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=9)
        await nav.prune_technical_notices(self.bot,now=1020)
        self.bot.delete_message.assert_awaited_once()
        user.delete.assert_not_awaited()

    async def test_technical_queue_never_retires_active_or_keyboard(self):
        user=self.message(command=True,result_id=9)
        with patch.object(nav.time,"time",return_value=1000):
            await nav.technical_notice(user,"Help")
            user.answer.return_value=SimpleNamespace(message_id=10)
            await nav.technical_notice(user,"Help")
        nav._save(self.key,9,"text")
        nav._save_anchor(self.key,10)
        await nav.prune_technical_notices(self.bot,now=1020)
        self.bot.delete_message.assert_not_awaited()

    async def test_form_cleanup_is_scoped_to_private_user_input(self):
        user=self.message(command=True,text="100")
        await nav.clean_form_input(user)
        user.delete.assert_awaited_once()
        bot_message=self.message(text="Payment")
        await nav.clean_form_input(bot_message)
        bot_message.delete.assert_not_awaited()
        user.delete.reset_mock()
        user.chat.type="group"
        await nav.clean_form_input(user)
        user.delete.assert_not_awaited()

    async def test_command_creates_then_reuses_screen(self):
        user=self.message(command=True,result_id=9)
        await nav.render_command(user,"Profile")
        self.assertEqual(nav._read(self.key),(9,"text"))
        await nav.render_command(user,"Buy")
        self.bot.edit_message_text.assert_awaited_once_with(text="Buy",chat_id=42,message_id=9)
        user.answer.assert_awaited_once()
        user.delete.assert_not_awaited()

    async def test_tracking_callback_and_command_share_screen(self):
        m=self.message(mid=7)
        await nav.render_screen(m,"Profile")
        self.assertEqual(nav._read(self.key),(7,"text"))
        await nav.render_command(self.message(command=True),"Buy")
        self.bot.edit_message_text.assert_awaited_once_with(text="Buy",chat_id=42,message_id=7)

    async def test_qr_then_command_replaces_known_photo(self):
        m=self.message(mid=7)
        await nav.render_photo_screen(m,object())
        self.assertEqual(nav._read(self.key),(7,"photo"))
        user=self.message(command=True,result_id=10)
        await nav.render_command(user,"Buy")
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=7)
        self.assertEqual(nav._read(self.key),(10,"text"))
        user.delete.assert_not_awaited()

    async def test_reply_keyboard_replaces_screen(self):
        nav._save(self.key,7,"text")
        kb=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Profile")]])
        await nav.render_command(self.message(command=True,result_id=10),"Menu",reply_markup=kb)
        self.bot.edit_message_text.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=7)

    async def test_unavailable_edit_replaces_screen(self):
        nav._save(self.key,7,"text")
        self.bot.edit_message_text.side_effect=TelegramBadRequest(method=None,message="message to edit not found")
        await nav.render_command(self.message(command=True,result_id=10),"Buy")
        self.assertEqual(nav._read(self.key),(10,"text"))

    async def test_failed_edit_not_replayed(self):
        nav._save(self.key,7,"text")
        self.bot.edit_message_text.side_effect=TelegramNetworkError(method=None,message="timeout")
        user=self.message(command=True)
        with self.assertRaises(TelegramNetworkError):
            await nav.render_command(user,"Buy")
        user.answer.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(nav._read(self.key),(7,"text"))

    async def test_notification_preserved_and_old_menu_retired(self):
        nav._save(self.key,7,"text")
        m=self.message(mid=8,text="✅ Подписка продлена!",result_id=10)
        await nav.render_screen(m,"Guide")
        m.edit_text.assert_not_awaited()
        m.delete.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=7)
        self.assertEqual(nav._read(self.key),(10,"text"))

    async def test_update_notice_becomes_single_active_screen(self):
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from callback_navigation import consume
        target="a"*40
        value="upd_notice_"+target
        old=7
        nav._save(self.key,old,"text")
        notice=self.message(mid=8,text="📦 Доступно обновление VPN4US · TEST\n\nНовая версия: "+target[:12]+"\n",
            markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Обновить",callback_data=value)]]))
        confirmation=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Подтвердить",callback_data="upd_do_i_"+target)]])
        await nav.render_update_notice(notice,value,"Подтвердить?",reply_markup=confirmation)
        notice.edit_text.assert_awaited_once()
        notice.answer.assert_not_awaited()
        notice.delete.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=old)
        self.assertEqual(nav._read(self.key),(8,"text"))
        token=notice.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.assertEqual(consume(self.key,8,token)[token],"upd_do_i_"+target)
        with self.assertRaises(ValueError):
            await nav.render_update_notice(notice,value,"Подтвердить?",reply_markup=confirmation)
        notice.edit_text.assert_awaited_once()

    async def test_update_notice_failed_edit_no_duplicate_send(self):
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        target="a"*40
        value="upd_notice_"+target
        nav._save(self.key,7,"text")
        notice=self.message(mid=8,text="📦 Доступно обновление VPN4US · TEST\n\nНовая версия: "+target[:12]+"\n",
            markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Обновить",callback_data=value)]]))
        notice.edit_text.side_effect=TelegramNetworkError(method=None,message="timeout")
        with self.assertRaises(TelegramNetworkError):
            await nav.render_update_notice(notice,value,"Подтвердить?")
        notice.answer.assert_not_awaited()
        notice.delete.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(nav._read(self.key),(7,"text"))

    async def test_update_notice_cannot_promote_other_notification(self):
        m=self.message(mid=8,text="✅ Подписка продлена!")
        with self.assertRaises(ValueError):
            await nav.render_update_notice(m,"upd_notice_"+"a"*40,"Confirm")
        m.answer.assert_not_awaited()
        m.edit_text.assert_not_awaited()

    async def test_callback_replacement_no_duplicate_delete(self):
        nav._save(self.key,7,"photo")
        m=self.message(mid=7,text=None,result_id=10)
        await nav.render_screen(m,"Menu")
        m.delete.assert_awaited_once()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(nav._read(self.key),(10,"text"))

    async def test_chat_and_bot_isolation_and_persistence(self):
        nav._save(self.key,7,"text")
        nav._save((101,42),8,"photo")
        nav._save((100,43),9,"text")
        self.assertEqual(nav._read(self.key),(7,"text"))
        self.assertEqual(nav._read((101,42)),(8,"photo"))
        self.assertEqual(nav._read((100,43)),(9,"text"))
        self.assertIsNone(nav._read((101,43)))

    async def test_non_private_command_is_not_tracked(self):
        user=self.message(command=True)
        user.chat.type="group"
        await nav.render_command(user,"Menu")
        self.assertIsNone(nav._read(self.key))
        user.delete.assert_not_awaited()


    def keyboard(self):
        return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="👤 Профиль")]],is_persistent=True)

    async def test_first_menu_command_separates_keyboard_and_active_screen(self):
        user=self.message(command=True,text="👤 Профиль")
        user.answer.side_effect=[SimpleNamespace(message_id=20),SimpleNamespace(message_id=21)]
        nav._save(self.key,7,"text")
        await nav.render_command(user,"Profile",keyboard=self.keyboard())
        self.assertEqual(nav._read_anchor(self.key),20)
        self.assertEqual(nav._read(self.key),(21,"text"))
        self.assertEqual(user.answer.await_count,2)
        self.assertTrue(user.answer.await_args_list[0].kwargs["reply_markup"].is_persistent)
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=7)
        user.delete.assert_awaited_once()

    async def test_campaign_deep_link_forces_visible_new_screen(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(mid=24,command=True,text="/start m_"+"a"*24,result_id=25)
        await nav.render_command(user,"Campaign",keyboard=self.keyboard(),force_new=True)
        self.bot.edit_message_text.assert_not_awaited()
        user.answer.assert_awaited_once_with("Campaign")
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=21)
        self.assertEqual(nav._read(self.key),(25,"text"))

    async def test_switch_menu_opens_at_bottom_and_preserves_keyboard(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(mid=24,command=True,text="📋 Купить ключ",result_id=25)
        await nav.render_command(user,"Buy",keyboard=self.keyboard())
        self.bot.edit_message_text.assert_not_awaited()
        user.answer.assert_awaited_once_with("Buy")
        user.delete.assert_awaited_once()
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=21)
        self.assertEqual(nav._read_anchor(self.key),20)
        self.assertEqual(nav._read(self.key),(25,"text"))

    async def test_menu_command_refreshes_keyboard_without_tracking_anchor(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(command=True,text="/menu")
        user.answer.side_effect=[SimpleNamespace(message_id=30),SimpleNamespace(message_id=31)]
        kb=self.keyboard()
        await nav.render_command(user,"Menu",keyboard=kb,refresh_keyboard=True,reply_markup=kb)
        self.assertEqual(nav._read_anchor(self.key),30)
        self.assertEqual(nav._read(self.key),(31,"text"))
        self.assertEqual([c.kwargs["message_id"] for c in self.bot.delete_message.await_args_list],[20,21])
        self.assertNotIn("reply_markup",user.answer.await_args.kwargs)
        user.delete.assert_awaited_once()

    async def test_back_to_main_does_not_replace_existing_keyboard(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        m=self.message(mid=21)
        await nav.render_screen(m,"Menu",reply_markup=self.keyboard())
        m.edit_text.assert_awaited_once_with("Menu")
        m.answer.assert_not_awaited()
        m.delete.assert_not_awaited()
        self.assertEqual(nav._read_anchor(self.key),20)

    async def test_first_callback_main_menu_creates_separate_anchor(self):
        nav._save(self.key,7,"text")
        m=self.message(mid=7)
        m.answer.side_effect=[SimpleNamespace(message_id=20),SimpleNamespace(message_id=21)]
        await nav.render_screen(m,"Menu",reply_markup=self.keyboard())
        self.assertEqual(nav._read_anchor(self.key),20)
        self.assertEqual(nav._read(self.key),(21,"text"))
        m.delete.assert_awaited_once()
        self.bot.delete_message.assert_not_awaited()

    async def test_unrecognized_messages_not_deleted(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        for raw in ("100","HELLO","/start unknown_payload","Some message"):
            user=self.message(command=True,text=raw)
            await nav.render_command(user,"Menu",keyboard=self.keyboard())
            user.delete.assert_not_awaited()

    async def test_supported_start_payload_is_removed(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        for raw in ("/start ref_123","/start m_"+"a"*24):
            user=self.message(command=True,text=raw)
            await nav.render_command(user,"Menu",keyboard=self.keyboard())
            user.delete.assert_awaited_once()

    async def test_failed_render_does_not_delete_command(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(command=True,text="/profile")
        user.answer.side_effect=TelegramNetworkError(method=None,message="timeout")
        with self.assertRaises(TelegramNetworkError):
            await nav.render_command(user,"Profile",keyboard=self.keyboard())
        user.delete.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(nav._read(self.key),(21,"text"))

    async def test_repeated_menu_command_still_opens_at_bottom(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(mid=22,command=True,text="/profile",result_id=23)
        await nav.render_command(user,"Profile",keyboard=self.keyboard())
        user.delete.assert_awaited_once()
        user.answer.assert_awaited_once_with("Profile")
        self.bot.edit_message_text.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=21)

    async def test_cleanup_failure_does_not_replay_screen(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(mid=22,command=True,text="/profile",result_id=23)
        user.delete.side_effect=TelegramBadRequest(method=None,message="message can't be deleted")
        await nav.render_command(user,"Profile",keyboard=self.keyboard())
        self.bot.edit_message_text.assert_not_awaited()
        user.answer.assert_awaited_once()
        self.assertEqual(nav._read(self.key),(23,"text"))


    async def test_start_rebuilds_even_when_old_ids_still_editable(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(command=True,text="/start")
        user.answer.side_effect=[SimpleNamespace(message_id=30),SimpleNamespace(message_id=31)]
        await nav.render_command(user,"Welcome",keyboard=self.keyboard(),refresh_keyboard=True)
        self.bot.edit_message_text.assert_not_awaited()
        self.assertEqual(nav._read_anchor(self.key),30)
        self.assertEqual(nav._read(self.key),(31,"text"))
        self.assertEqual([c.kwargs["message_id"] for c in self.bot.delete_message.await_args_list],[20,21])
        user.delete.assert_awaited_once()

    async def test_start_recovers_when_previous_messages_are_missing(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"photo")
        self.bot.delete_message.side_effect=TelegramBadRequest(method=None,message="message to delete not found")
        self.bot.edit_message_reply_markup.side_effect=TelegramBadRequest(method=None,message="message to edit not found")
        user=self.message(command=True,text="/start")
        user.answer.side_effect=[SimpleNamespace(message_id=30),SimpleNamespace(message_id=31)]
        await nav.render_command(user,"Welcome",keyboard=self.keyboard(),refresh_keyboard=True)
        self.assertEqual(nav._read_anchor(self.key),30)
        self.assertEqual(nav._read(self.key),(31,"text"))
        self.bot.edit_message_text.assert_not_awaited()
        user.delete.assert_awaited_once()

    async def test_start_does_not_remove_command_if_welcome_send_fails(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(command=True,text="/start")
        user.answer.side_effect=[SimpleNamespace(message_id=30),TelegramNetworkError(method=None,message="timeout")]
        with self.assertRaises(TelegramNetworkError):
            await nav.render_command(user,"Welcome",keyboard=self.keyboard(),refresh_keyboard=True)
        self.assertEqual(nav._read(self.key),(21,"text"))
        user.delete.assert_not_awaited()

    async def test_real_start_handler_forces_recovery_for_existing_user(self):
        import logging
        import sqlite3
        from test_renewal_checkout import load_functions
        path=str(nav.NAV_DB_PATH.parent/"commercial.db")
        with sqlite3.connect(path) as db:
            db.executescript("""CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,username TEXT,first_name TEXT);
                INSERT INTO users VALUES(42,'old','Old');""")
        render=AsyncMock()
        kb=self.keyboard()
        env=load_functions("handlers/users.py",{"cmd_start"},
            dict(DEFAULT_TEXTS=DEFAULT_TEXTS, types=SimpleNamespace(Message=object,InlineKeyboardMarkup=lambda **kw:kw,
                                       InlineKeyboardButton=lambda **kw:kw),
                 sqlite3=sqlite3,DB_PATH=path,logging=logging,
                 get_setting=lambda k:None,get_main_keyboard=lambda uid:kb,render_home=render))
        user=self.message(command=True,text="/start")
        user.from_user.username="new"
        user.from_user.first_name="New"
        await env["cmd_start"](user)
        render.assert_awaited_once()
        self.assertNotIn("reply_markup",render.await_args.kwargs)
        self.assertIn("Добро пожаловать",render.await_args.args[1])
        self.assertIs(render.await_args.kwargs["keyboard"],kb)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT * FROM users").fetchall(),[(42,"new","New")])


    async def test_home_is_one_message_and_retires_previous_ui(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"photo")
        user=self.message(command=True,text="/start",result_id=30)
        kb=self.keyboard()
        await nav.render_home(user,"Welcome",keyboard=kb,parse_mode="HTML")
        user.answer.assert_awaited_once_with("Welcome",reply_markup=kb,parse_mode="HTML")
        self.assertEqual(nav._read_anchor(self.key),30)
        self.assertIsNone(nav._read(self.key))
        self.assertEqual([c.kwargs["message_id"] for c in self.bot.delete_message.await_args_list],[20,21])
        self.bot.edit_message_text.assert_not_awaited()
        user.delete.assert_awaited_once()

    async def test_first_section_after_home_preserves_welcome(self):
        start=self.message(command=True,text="/start",result_id=30)
        await nav.render_home(start,"Welcome",keyboard=self.keyboard())
        profile=self.message(command=True,text="👤 Профиль",result_id=31)
        await nav.render_command(profile,"Profile",keyboard=self.keyboard())
        profile.answer.assert_awaited_once_with("Profile")
        self.assertEqual(nav._read_anchor(self.key),30)
        self.assertEqual(nav._read(self.key),(31,"text"))
        self.bot.delete_message.assert_not_awaited()
        buy=self.message(mid=32,command=True,text="📋 Купить ключ",result_id=33)
        await nav.render_command(buy,"Buy",keyboard=self.keyboard())
        self.bot.edit_message_text.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(chat_id=42,message_id=31)
        self.assertEqual(nav._read(self.key),(33,"text"))

    async def test_failed_home_send_preserves_previous_ui(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        user=self.message(command=True,text="/start")
        user.answer.side_effect=TelegramNetworkError(method=None,message="timeout")
        with self.assertRaises(TelegramNetworkError):
            await nav.render_home(user,"Welcome",keyboard=self.keyboard())
        self.assertEqual(nav._read_anchor(self.key),20)
        self.assertEqual(nav._read(self.key),(21,"text"))
        self.bot.delete_message.assert_not_awaited()
        user.delete.assert_not_awaited()

    async def test_real_menu_handler_uses_one_home_message(self):
        from test_renewal_checkout import load_functions
        render=AsyncMock()
        kb=self.keyboard()
        env=load_functions("handlers/users.py",{"refresh_menu"},
            dict(DEFAULT_TEXTS=DEFAULT_TEXTS, types=SimpleNamespace(Message=object),get_main_keyboard=lambda uid:kb,render_home=render))
        user=self.message(command=True,text="/menu")
        await env["refresh_menu"](user)
        render.assert_awaited_once_with(user,"Главное меню VPN4US",keyboard=kb)


    async def test_paid_notice_between_menu_and_next_command_is_not_deleted(self):
        nav._save_anchor(self.key,20)
        nav._save(self.key,21,"text")
        # Message 22 is an external paid-key card, 23 is a receipt.
        user=self.message(mid=24,command=True,text="👤 Профиль",result_id=25)
        events=[]
        async def send(*a,**kw):
            events.append("send")
            return SimpleNamespace(message_id=25)
        async def retire(**kw):
            events.append(("delete",kw["message_id"]))
        user.answer.side_effect=send
        self.bot.delete_message.side_effect=retire
        await nav.render_command(user,"Profile",keyboard=self.keyboard())
        self.assertEqual(events,["send",("delete",21)])
        self.assertEqual(nav._read(self.key),(25,"text"))
        self.assertEqual(nav._read_anchor(self.key),20)
        self.bot.edit_message_text.assert_not_awaited()
        # Subsequent inline navigation still edits the new screen in place.
        m=self.message(mid=25)
        await nav.render_screen(m,"My keys")
        m.edit_text.assert_awaited_once_with("My keys")
        m.answer.assert_not_awaited()
        self.assertEqual(nav._read(self.key),(25,"text"))


    async def test_registration_notices_use_real_line_breaks(self):
        import logging
        import sqlite3
        import sys
        from html import escape
        from test_renewal_checkout import load_functions
        path=str(nav.NAV_DB_PATH.parent/"registration.db")
        with sqlite3.connect(path) as db:
            db.executescript("""CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,username TEXT,first_name TEXT);
                INSERT INTO users VALUES(42,'referrer','Referrer');""")
        referral=SimpleNamespace(referral_manager=SimpleNamespace(add_referral=lambda uid,parent:True))
        trigger=SimpleNamespace(trigger_manager=SimpleNamespace(check_and_apply_triggers=lambda *a:[
            {"current_value":1,"promocode":{"code":"A&B"}}]))
        render=AsyncMock()
        env=load_functions("handlers/users.py",{"cmd_start"},
            dict(DEFAULT_TEXTS=DEFAULT_TEXTS, types=SimpleNamespace(Message=object),sqlite3=sqlite3,DB_PATH=path,
                 logging=logging,escape=escape,get_setting=lambda k:None,
                 get_main_keyboard=lambda uid:self.keyboard(),render_home=render))
        user=self.message(command=True,text="/start ref_42")
        user.from_user.id=43
        user.from_user.username="friend"
        user.from_user.first_name="Friend"
        self.bot.send_message=AsyncMock()
        with patch.dict(sys.modules,{"referral":referral,"trigger_manager":trigger}):
            await env["cmd_start"](user)
        self.assertEqual(self.bot.send_message.await_count,1)
        for call in self.bot.send_message.await_args_list:
            self.assertEqual(call.kwargs["chat_id"],42)
            self.assertIn("\n\n",call.kwargs["text"])
            self.assertNotIn(r"\n",call.kwargs["text"])
        self.assertIn("Новый реферал!",self.bot.send_message.await_args_list[0].kwargs["text"])
        self.assertNotIn("Достижение",self.bot.send_message.await_args_list[0].kwargs["text"])
        render.assert_awaited_once()
