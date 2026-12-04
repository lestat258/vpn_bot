import os
import unittest
from unittest.mock import AsyncMock,Mock,patch
import sqlite3
import tempfile
from pathlib import Path
from aiogram.types import InlineKeyboardButton,InlineKeyboardMarkup,KeyboardButton,ReplyKeyboardMarkup
from aiogram.methods import SendMessage
from aiogram.exceptions import TelegramBadRequest
from bot_icons import decorate_button,decorate_markup,decorate_html,decorate_method,IconSkin,ICONS,skin_enabled,attach_icon_skin

class IconTests(unittest.TestCase):
    def test_exact_callbacks_and_links(self):
        for b in (InlineKeyboardButton(text="🔑 Мои ключи",callback_data="nav:abc"),
                  InlineKeyboardButton(text="📥 Установить ключ",url="https://example.invalid/x")):
            result=decorate_button(b)
            self.assertEqual(result.callback_data,b.callback_data)
            self.assertEqual(result.url,b.url)
            self.assertNotEqual(result.text,b.text)
            self.assertIsNone(b.icon_custom_emoji_id)

    def test_semantics_and_colors(self):
        for title,style,kind in (("✅ Да, удалить","danger","trash"),("❌ Отмена",None,"cancel"),
                                ("📥 Установить ключ","primary","download"),("✅ Подтвердить","success","check")):
            b=decorate_button(InlineKeyboardButton(text=title,callback_data="x"))
            self.assertEqual(b.style,style)
            self.assertEqual(b.icon_custom_emoji_id,ICONS[kind])

    def test_release_rollback_icon_is_monochrome(self):
        from bot_icons import clean_label
        for label in ("↩️ Откатить обновление","↩ Откатить обновление","Откатить обновление"):
            with self.subTest(label=label):
                result=decorate_button(InlineKeyboardButton(text=label,callback_data="upd_ask_r_"+"a"*40))
                self.assertEqual(result.text,"Откатить обновление")
                self.assertEqual(result.icon_custom_emoji_id,ICONS["back"])
                self.assertEqual(result.callback_data,"upd_ask_r_"+"a"*40)
        self.assertEqual(clean_label("↩️ Отмена"),"Отмена")
        self.assertIn(ICONS["back"],decorate_html("↩️ Откат"))
        self.assertEqual(clean_label("БД → панель"),"БД → панель")

    def test_information_sign_and_new_button_labels(self):
        for label,expected,kind in (
            ("ℹ️ Как это работает","Как это работает","info"),
            ("Пропустить","Пропустить","next"),
            ("Показать карточку ключа","Показать карточку ключа","file"),
            ("Снять тариф с продажи","Снять тариф с продажи","archive"),
        ):
            b=decorate_button(InlineKeyboardButton(text=label,callback_data="x"))
            self.assertEqual(b.text,expected)
            self.assertEqual(b.icon_custom_emoji_id,ICONS[kind])
        self.assertIn(ICONS["info"],decorate_html("ℹ️ Информация"))

    def test_reply_compatibility(self):
        b=KeyboardButton(text="👤 Профиль")
        result=decorate_button(b,True)
        self.assertEqual(result.text,"Профиль")
        self.assertEqual(result.icon_custom_emoji_id,ICONS["profile"])

    def test_html_keeps_content_and_protected_fields(self):
        text="✅ <b>Подписка продлена!</b>\n<code>🔗 test</code>\n<a href=\"https://example.invalid/\">🔗 URL</a>\n📅 Дата"
        out=decorate_html(text)
        self.assertIn('<tg-emoji emoji-id="'+ICONS["check"]+'">✅</tg-emoji>',out)
        self.assertIn("<code>🔗 test</code>",out)
        self.assertIn('href="https://example.invalid/">🔗 URL',out)
        self.assertEqual(decorate_html(out),out)

    def test_missing_icons_and_middle_status(self):
        for label,kind in (("🏆 Все уровни и условия","award"),("✋ Ручные (0)","hand"),
                           ("🧹 Проверить очистку","clean"),("Архивировать ключ","archive"),
                           ("БД → панель: исправление срока","edit")):
            b=decorate_button(InlineKeyboardButton(text=label,callback_data="x"))
            self.assertEqual(b.icon_custom_emoji_id,ICONS[kind])
        text="Раздел «💳 Купить ключ». — ✅ автопродление"
        out=decorate_html(text)
        self.assertIn(ICONS["money"],out)
        self.assertIn(ICONS["check"],out)
        self.assertEqual(decorate_html(out),out)

    def test_media_caption(self):
        from aiogram.methods import EditMessageMedia
        from aiogram.types import InputMediaPhoto
        m=EditMessageMedia(chat_id=1,message_id=2,media=InputMediaPhoto(media="file_id",caption="✅ Ключ",parse_mode="HTML"))
        updated=decorate_method(m)
        self.assertIn(ICONS["check"],updated.media.caption)
        self.assertEqual(updated.media.media,m.media.media)
        self.assertEqual(m.media.caption,"✅ Ключ")

    def test_plain_numbering(self):
        self.assertEqual(decorate_html("1️⃣ <b>Вопрос</b>\n2️⃣ Ответ"),"1. <b>Вопрос</b>\n2. Ответ")
        self.assertEqual(decorate_html("<code>1️⃣ x</code>"),"<code>1️⃣ x</code>")

    def test_plain_parse_mode_safe(self):
        m=SendMessage(chat_id=1,text="✅ Текст <x> & ссылка")
        result=decorate_method(m)
        self.assertEqual(result.parse_mode,"HTML")
        self.assertIn(ICONS["check"],result.text)
        self.assertIn("&lt;x&gt; &amp;",result.text)
        plain=SendMessage(chat_id=1,text="Текст")
        self.assertIs(decorate_method(plain),plain)

    def test_nested_and_trailing_icons_removed_from_buttons(self):
        from bot_icons import EMOJI
        for label in ("✏️ 🎉 Приветственное: 🎉 Добро пожаловать",
                      "Далее ➡️","✏️ 🍎 iOS инструкция","🚫 Заблокировать"):
            original=InlineKeyboardButton(text=label,callback_data="unchanged")
            result=decorate_button(original)
            self.assertFalse(EMOJI.search(result.text),result.text)
            self.assertEqual(result.callback_data,"unchanged")
            self.assertIn(result.icon_custom_emoji_id,ICONS.values())

    def test_profile_and_stored_templates(self):
        from bot_icons import template_preview
        self.assertIn(ICONS["profile"],decorate_html("📛 Имя: Тест"))
        self.assertEqual(template_preview("🎉 <b>Добро пожаловать</b>"),"Добро пожаловать")
        self.assertEqual(template_preview(""),"(пусто)")
        self.assertEqual(decorate_html("<b>1️⃣ Вопрос</b>"),"<b>1. Вопрос</b>")
        self.assertEqual(decorate_html("🇩🇪 Германия"),"DE Германия")
        self.assertIn(ICONS["next"],decorate_html("Далее ➡️"))
        self.assertNotIn("🦄",decorate_html("🦄 Тест"))
        self.assertIn(ICONS["profile"],decorate_html("&#128219; Имя"))
    
    def test_all_default_templates_have_no_unstyled_ui_glyphs(self):
        import re
        from bot_text_defaults import DEFAULT_TEXTS
        from bot_icons import EMOJI,TEXT_SYMBOLS
        for key,source in DEFAULT_TEXTS.items():
            with self.subTest(template=key):
                styled=decorate_html(source)
                visible=re.sub(r"<(tg-emoji|code|pre|a)\b[^>]*>.*?</\1>", "", styled, flags=re.S)
                visible=re.sub(r"<[^>]+>","",visible)
                self.assertFalse(any(m.group() not in TEXT_SYMBOLS and not
                    (len(m.group())==1 and 0x2300<=ord(m.group())<=0x23ff)
                    for m in EMOJI.finditer(visible)),key)
                self.assertEqual(decorate_html(styled),styled)

    def test_callback_alert_uses_plain_text(self):
        from aiogram.methods import AnswerCallbackQuery
        result=decorate_method(AnswerCallbackQuery(callback_query_id="x",text="⛔ Доступ запрещён",show_alert=True))
        self.assertEqual(result.text,"Доступ запрещён")
        self.assertTrue(result.show_alert)

class IconMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_rejection_falls_back_once(self):
        m=SendMessage(chat_id=1,text="✅ Текст",parse_mode="HTML")
        with patch.dict(os.environ,{"VPN4US_IOS_ICONS":"1"}):
            skin=IconSkin()
        request=AsyncMock(side_effect=[TelegramBadRequest(method=m,message="BUTTON_ICON_INVALID"),"ok"])
        self.assertEqual(await skin(request,None,m),"ok")
        self.assertEqual(request.await_count,2)
        self.assertIs(request.await_args.args[1],m)
        self.assertFalse(skin.enabled)

    async def test_ambiguous_network_failure_not_retried(self):
        m=SendMessage(chat_id=1,text="✅ Текст",parse_mode="HTML")
        with patch.dict(os.environ,{"VPN4US_IOS_ICONS":"1"}):
            skin=IconSkin()
        request=AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):await skin(request,None,m)
        self.assertEqual(request.await_count,1)

class SharedSkinTests(unittest.TestCase):
    def test_database_setting_and_environment_override(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"data.db"
            with patch.dict(os.environ,{},clear=True):
                self.assertFalse(skin_enabled(path))
                self.assertFalse(path.exists())
                with sqlite3.connect(path) as db:
                    db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
                    db.execute("INSERT INTO settings VALUES('ios_icons_enabled','true')")
                self.assertTrue(skin_enabled(path))
                with patch.dict(os.environ,{"VPN4US_IOS_ICONS":"0"}):
                    self.assertFalse(skin_enabled(path))
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE settings SET value='false'")
                self.assertFalse(skin_enabled(path))
                with patch.dict(os.environ,{"VPN4US_IOS_ICONS":"1"}):
                    self.assertTrue(skin_enabled(path))

    def test_register_on_new_bot_only_when_enabled(self):
        bot=Mock()
        with patch("bot_icons.skin_enabled",return_value=False):
            self.assertIs(attach_icon_skin(bot),bot)
            bot.session.middleware.register.assert_not_called()
        with patch("bot_icons.skin_enabled",return_value=True):
            self.assertIs(attach_icon_skin(bot),bot)
            bot.session.middleware.register.assert_called_once()
            self.assertTrue(bot.session.middleware.register.call_args.args[0].enabled)

    def test_payment_photo_preserves_notice_callback(self):
        from aiogram.methods import SendPhoto
        markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="📥 Установить ключ",callback_data="notice_install_key_87")]])
        original=SendPhoto(chat_id=1,photo="file-id",caption="✅ <b>Ваш VPN-ключ!</b>",
                           parse_mode="HTML",reply_markup=markup)
        styled=decorate_method(original)
        self.assertIn(ICONS["check"],styled.caption)
        self.assertEqual(styled.reply_markup.inline_keyboard[0][0].callback_data,"notice_install_key_87")
        self.assertEqual(styled.photo,original.photo)
        self.assertEqual(original.caption,"✅ <b>Ваш VPN-ключ!</b>")
