import os
import unittest
from unittest.mock import AsyncMock,patch
from aiogram.types import InlineKeyboardButton,InlineKeyboardMarkup,KeyboardButton,ReplyKeyboardMarkup
from aiogram.methods import SendMessage
from aiogram.exceptions import TelegramBadRequest
from bot_icons import decorate_button,decorate_markup,decorate_html,decorate_method,IconSkin,ICONS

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

    def test_plain_parse_mode_untouched(self):
        m=SendMessage(chat_id=1,text="✅ Текст")
        self.assertIs(decorate_method(m),m)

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
