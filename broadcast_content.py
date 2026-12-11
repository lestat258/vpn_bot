"""Shared content delivery for text/photo broadcasts and admin-only test sends."""
from urllib.parse import urlsplit
import re
from broadcast_personalization import URL_TAGS, recipient_content


def validate_button(label, url):
    if not isinstance(label,str) or not isinstance(url,str):
        raise ValueError("Некорректная кнопка")
    if len(label)>128 or len(url)>2048:
        raise ValueError("Слишком длинная кнопка")
    label,url=label.strip(),url.strip()
    if not label and not url:
        return None
    if not label or not url or len(label.encode("utf-16-le"))//2>64:
        raise ValueError("Укажите текст кнопки (до 64 символов) и ссылку")
    if any(ord(c)<32 or ord(c)==127 for c in label+url) or any(c.isspace() for c in url) or "\\" in url:
        raise ValueError("Некорректный текст или ссылка")
    if url in URL_TAGS:
        return label,url
    if "{referral_" in url:
        raise ValueError("Укажите тег ссылки целиком: {referral_link} или {referral_share}")
    try:
        parts=urlsplit(url)
        port=parts.port
        if (parts.scheme!="https" or not parts.hostname or parts.username is not None
                or parts.password is not None or port not in (None,443)):
            raise ValueError()
    except ValueError:
        raise ValueError("Для кнопки нужна корректная HTTPS-ссылка без логина и пароля") from None
    return label,url


def configured_admin_id(value):
    """Fail closed: only the configured positive Telegram user ID."""
    raw=str(value)
    if not raw.isascii() or not raw.isdigit() or len(raw)>19 or not 0<int(raw)<2**63:
        raise ValueError("Telegram ID администратора не настроен")
    return int(raw)


async def own_campaign_callback(bot,url):
    """Convert only an exact own-bot campaign URL in private text broadcasts."""
    match=re.fullmatch(r"https://t\.me/([A-Za-z0-9_]{5,32})\?start=(m_[a-f0-9]{24})",url)
    if match is None:
        return None
    try:
        me=await bot.me()
        if isinstance(me.username,str) and me.username.casefold()==match[1].casefold():
            return "campaign_open_"+match[2]
    except Exception:
        # The original validated URL still works; do not fail a broadcast.
        pass
    return None


async def deliver_content(bot, uid, message, photo=None, button=None):
    from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
    from runtime_config import DB_PATH
    from admin_broadcast import validate_message
    if button is not None:
        button=validate_button(*button)
    message,button=await recipient_content(bot,uid,message,button,DB_PATH)
    validate_message(message,photo=photo is not None)
    kwargs={"chat_id":uid,"parse_mode":"HTML"}
    if button is not None:
        label,url=validate_button(*button)
        callback=await own_campaign_callback(bot,url) if photo is None else None
        item=InlineKeyboardButton(text=label,callback_data=callback) if callback else InlineKeyboardButton(text=label,url=url)
        kwargs["reply_markup"]=InlineKeyboardMarkup(inline_keyboard=[[item]])
    if photo is None:
        return await bot.send_message(text=message,**kwargs)
    return await bot.send_photo(photo=BufferedInputFile(photo,filename="broadcast.jpg"),
                                caption=message or None,**kwargs)
