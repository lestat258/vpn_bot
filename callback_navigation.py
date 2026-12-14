"""Versioned one-use callbacks for tracked private navigation screens.

Only navigation.db is used. Business notifications keep a narrowly scoped,
non-financial navigation exception; URL buttons are never rewritten.
"""
import json
import logging
import re
import secrets
import sqlite3
from contextlib import closing

from aiogram import BaseMiddleware
from aiogram.types import InlineKeyboardMarkup

LOG = logging.getLogger(__name__)
PREFIX = "nav:"
STALE = "Кнопка устарела. Откройте актуальный раздел или отправьте /menu."
NOTICE_PREFIXES = (
    "⏳ Ваша подписка истекает через ",
    "🚨 Ваша подписка истекает завтра!",
    "❌ Ваша подписка истекла сегодня!",
)


EXPIRY_RENEW_PREFIXES = (
    "🔔 До окончания подписки 2 дня\n",
    "🔔 Подписка заканчивается завтра\n",
    "🔔 Сегодня заканчивается подписка\n",
)
UPDATE_NOTICE_PREFIXES = ("📦 Доступно обновление VPN4US · TEST\n", "📦 Доступно обновление VPN4US · STABLE\n")
UPDATE_RESULT_PREFIXES = (
    "✅ Обновление успешно завершено\n", "✅ Откат успешно завершён\n",
    "⚠️ Обновление: операция не выполнена\n", "⚠️ Откат: операция не выполнена\n",
    "❌ Обновление: требуется восстановление\n", "❌ Откат: требуется восстановление\n",
)
UPDATE_DISCOVERY_PREFIXES = ("📦 Новый коммит в канале VPN4US · TEST\n", "📦 Новый коммит в канале VPN4US · STABLE\n")
UPDATE_MESSAGE_PREFIXES = UPDATE_NOTICE_PREFIXES + UPDATE_RESULT_PREFIXES + UPDATE_DISCOVERY_PREFIXES
DEVICE_NOTICE_PREFIX="⚠️ Достигнут лимит устройств"
NOTICE_PREFIXES += EXPIRY_RENEW_PREFIXES + UPDATE_MESSAGE_PREFIXES + (DEVICE_NOTICE_PREFIX,)
KEY_NOTICE_PREFIXES=("✅ Пробная подписка создана!", "✅ Ваш VPN-ключ!",
                     "✅ Подписка продлена!", "🎉 Администратор выдал вам ключ!")
DURABLE_INSTALL_PREFIX="notice_install_key_"
PURCHASE_NOTICE_PREFIXES = ("Новая покупка\n\nПользователь: ", "Продление подписки\n\nПользователь: ",
                            "Продление ожидает исполнения\n\nПользователь: ")


def purchase_profile(value):
    return isinstance(value,str) and re.fullmatch(r"notice_admin_user_[1-9][0-9]{0,18}",value) is not None

def durable_install(value):
    return isinstance(value,str) and re.fullmatch(r"notice_install_key_[1-9][0-9]{0,18}",value) is not None

def durable_install_markup(message):
    markup=getattr(message,"reply_markup",None)
    return any(durable_install(getattr(b,"callback_data",None))
               for row in (getattr(markup,"inline_keyboard",None) or []) for b in row)


def prepare_buttons(kwargs):
    """Replace callback payloads with short opaque tokens, leaving URLs intact."""
    markup = kwargs.get("reply_markup")
    mapping = {}
    if not isinstance(markup, InlineKeyboardMarkup):
        return kwargs, mapping
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for button in row:
            value = button.callback_data
            if value is not None:
                token = PREFIX + secrets.token_hex(16)
                mapping[token] = value
                button = button.model_copy(update={"callback_data": token})
            new_row.append(button)
        rows.append(new_row)
    return {**kwargs, "reply_markup": markup.model_copy(update={"inline_keyboard": rows})}, mapping


def _db():
    # Lazy import avoids a cycle with the shared renderer.
    from screen_navigation import _screen_db
    db = _screen_db()
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS callback_screens(
            bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL, buttons TEXT NOT NULL,
            PRIMARY KEY(bot_id,chat_id))""")
    except Exception:
        db.close()
        raise
    return db


def invalidate(key):
    """Fail closed even if the subsequent Telegram render is ambiguous."""
    with closing(_db()) as db, db:
        db.execute("DELETE FROM callback_screens WHERE bot_id=? AND chat_id=?", key)


def remember(key, mid, mapping):
    if not mapping:
        return
    with closing(_db()) as db, db:
        db.execute("""INSERT INTO callback_screens(bot_id,chat_id,message_id,buttons)
            VALUES(?,?,?,?) ON CONFLICT(bot_id,chat_id) DO UPDATE
            SET message_id=excluded.message_id,buttons=excluded.buttons""",
            (*key, mid, json.dumps(mapping, ensure_ascii=False)))


def displayed(message, value):
    markup = getattr(message, "reply_markup", None)
    return any(getattr(b, "callback_data", None) == value
               for row in (getattr(markup, "inline_keyboard", None) or [])
               for b in row)


def campaign_notice(message,value):
    """A read-only entry point on an actual bot-owned text or photo broadcast."""
    return (isinstance(value,str) and re.fullmatch(r"campaign_open_m_[a-f0-9]{24}",value) is not None
            and (isinstance(getattr(message,"text",None),str) or bool(getattr(message,"photo",None)))
            and displayed(message,value))


def notice_button(message, value):
    """Only known non-mutating entry points from durable notifications."""
    if not displayed(message, value):
        return False
    if campaign_notice(message,value):
        return True
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    if re.fullmatch(r"hwid_notice_[1-9][0-9]{0,9}",value):
        return text.startswith(DEVICE_NOTICE_PREFIX+"\n\n")
    if value == "upd_dismiss":
        if text.startswith(UPDATE_RESULT_PREFIXES):
            return ("\nVPN4US · TEST\n" in text or "\nVPN4US · STABLE\n" in text)
        return text.startswith(UPDATE_NOTICE_PREFIXES + UPDATE_DISCOVERY_PREFIXES)
    if re.fullmatch(r"upd_notice_[0-9a-f]{40}", value):
        return text.startswith(UPDATE_NOTICE_PREFIXES) and ("\nНовая версия: " + value[-40:][:12] + "\n") in text
    if value == "expiry_renew_select" or re.fullmatch(r"expiry_renew_key_[1-9][0-9]{0,18}", value):
        return text.startswith(EXPIRY_RENEW_PREFIXES)
    if purchase_profile(value):
        return text.startswith(PURCHASE_NOTICE_PREFIXES)
    if value == "paid_key_guide" or durable_install(value):
        return True
    if re.fullmatch(r"install_key_[1-9][0-9]{0,18}",value):
        # Only read-only entry from a genuine bot notice; ownership and
        # expiry are checked again by owned_install_key before showing a key.
        return text.startswith(KEY_NOTICE_PREFIXES)
    if value in {"my_keys", "back_to_main"}:
        return text.startswith("✅ Пробная подписка создана!")
    return (value == "back_to_tariffs" and text.startswith(NOTICE_PREFIXES)
            and not text.startswith(UPDATE_MESSAGE_PREFIXES))


def consume(key, mid, token):
    """Atomically consume one current token; return its original keyboard map.

    This survives restarts and rejects older versions of the same message.
    """
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        active = db.execute("SELECT message_id FROM active_screens WHERE bot_id=? AND chat_id=?", key).fetchone()
        row = db.execute("SELECT message_id,buttons FROM callback_screens WHERE bot_id=? AND chat_id=?", key).fetchone()
        if not active or active[0] != mid or not row or row[0] != mid:
            return None
        mapping = json.loads(row[1])
        if token not in mapping:
            return None
        remaining = dict(mapping)
        del remaining[token]
        db.execute("UPDATE callback_screens SET buttons=? WHERE bot_id=? AND chat_id=?",
                   (json.dumps(remaining, ensure_ascii=False), *key))
        return mapping


def decode_markup(markup, mapping):
    rows = [[b.model_copy(update={"callback_data": mapping[b.callback_data]})
             if b.callback_data in mapping else b for b in row]
            for row in markup.inline_keyboard]
    return markup.model_copy(update={"inline_keyboard": rows})


class CurrentCallbackNavigation(BaseMiddleware):
    async def __call__(self, handler, event, data):
        from screen_navigation import _key
        message = getattr(event, "message", None)
        key = _key(message)
        value = getattr(event, "data", None)
        actor = getattr(event, "from_user", None)
        if (key is None or getattr(actor, "id", None) != key[1]
                or not isinstance(value, str) or not displayed(message, value)):
            await event.answer(STALE, show_alert=True)
            return
        if not value.startswith(PREFIX):
            if notice_button(message, value):
                if durable_install(value):
                    # Only the read-only installation entry point is decoded.
                    # Keep the original marker on the message for preservation.
                    event=event.model_copy(update={"data":value.removeprefix("notice_")})
                elif re.fullmatch(r"expiry_renew_key_[1-9][0-9]{0,18}", value):
                    # Only open a targeted tariff screen. No invoice or mutation.
                    event=event.model_copy(update={"data":"renew_from_key_" + value.removeprefix("expiry_renew_key_")})
                elif purchase_profile(value):
                    # Route to the existing administrator-only profile handler.
                    event=event.model_copy(update={"data":"user_" + value.removeprefix("notice_admin_user_")})
                return await handler(event, data)
            await event.answer(STALE, show_alert=True)
            return
        try:
            mapping = consume(key, message.message_id, value)
        except (sqlite3.Error, ValueError, TypeError):
            LOG.warning("Callback navigation registry unavailable")
            mapping = None
        if not mapping:
            await event.answer(STALE, show_alert=True)
            return
        # Preserve the existing FSM/router/checkout checks: they still see
        # logical callback_data and its original button in the message.
        decoded = message.model_copy(update={"reply_markup": decode_markup(message.reply_markup, mapping)})
        event = event.model_copy(update={"data": mapping[value], "message": decoded})
        return await handler(event, data)
