"""Telegram iOS Icons skin. Presentation only; no callback, URL or DB changes.

The original button and message remain the fallback. No network retries
except for an explicit Bot API rejection of the new presentation fields.
"""
import os
import re
import logging
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup

LOG=logging.getLogger(__name__)

# IDs verified against tgiosicons, chosen from the owner's actual iOS catalog.
ICONS={
    "shield":"6030445631921721471", "power":"6030537007350944596",
    "settings":"6032742198179532882", "back":"5960671702059848143",
    "next":"5895383238473421210", "sync":"6030657343744644592",
    "edit":"6039779802741739617", "search":"6032850693348399258",
    "tag":"5890727932011223292", "link":"6028171274939797252",
    "plus":"5882207227997066107", "info":"6028435952299413210",
    "help":"6030848053177486888", "warning":"6030563507299160824",
    "cancel":"5774077015388852135", "check":"5774022692642492953",
    "lock":"6037249452824072506", "unlock":"6037496202990194718",
    "trash":"6039522349517115015", "download":"6039802767931871481",
    "upload":"6039391666547201160", "archive":"6041730074376410123",
    "folder":"6039630677182254664", "announce":"6039422865189638057",
    "bell":"6039486778597970865", "time":"5983150113483134607",
    "timer":"5891211339170326418", "chat":"6034831751308644168",
    "profile":"6032693626394382504", "users":"6032609071373226027",
    "invite":"6033125983572201397", "gift":"6032644646587338669",
    "home":"5938537205847822613", "bolt":"5884428842780594914",
    "device":"6034834092065821141", "apple":"5775870512127283512",
    "monitor":"6044117517847236354", "stats":"5936143551854285132",
    "globe":"5776233299424843260", "wallet":"5769126056262898415",
    "money":"5904462880941545555", "deposit":"5890848474563352982",
    "shop":"5920332557466997677", "calendar":"5890937706803894250",
    "list":"5766994197705921104", "file":"6034969813032374911",
    "book":"6037286673010660132", "party":"6041731551845159060",
    "copy":"6034969813032374911", "block":"6035084557378654059",
    "star":"6034923938486684992", "computer":"6044356915029348425",
    "speed":"6030537810509828330", "cloud":"6028115612163641653",
    "award":"5805553606635559688", "hand":"5891184096192763888",
    "tap":"5884106131822875141", "clean":"5771847914477326786",
    "update":"6037397706505195857",
}
# Semantic labels override generic fallback emoji.
MAIN={
    "Профиль":"profile","Купить ключ":"shop","Пригласить друга":"invite",
    "Вопросы":"help","Установить VPN":"download","Админ-панель":"settings",
}
LABELS={
    **MAIN,"Мои ключи":"shield","Ключи":"shield","Мониторинг":"monitor",
    "Серверы":"globe","Платежи":"money","Тарифы":"tag","Промокоды":"tag",
    "Баланс":"wallet","Пополнить баланс":"deposit","Баланс и автопродление":"wallet",
    "Пользователи":"users","Настройки бота":"settings","Синхронизация":"sync",
    "Поддержка":"chat","Инструкции":"book","Бэкап":"archive",
    "Резервные копии":"archive","Статистика":"stats","Тексты":"file",
    "Лишние ключи":"search","Восстановить отсутствующий ключ":"sync",
    "Отмена":"cancel","Назад":"back","На главную":"home",
    "Проверить очистку":"clean","БД → панель: исправление срока":"edit",
    "Архивировать ключ":"archive","Журнал":"list","Настройки":"settings",
    "Проверить обновления":"download","Все уровни и условия":"award",
    "Ключи и серверы":"shield","Обслуживание":"settings",
    "Ввести промокод":"edit","Мои промокоды":"tag",
    "Ожидающий счёт со скидкой":"file","Отложенный счёт со скидкой":"archive",
    "Android":"device","Windows":"computer","iOS":"apple","macOS":"apple",
}
PREFIX={
    "👤":"profile","👥":"users","🔑":"shield","🛡":"shield","💳":"money",
    "💰":"wallet","💸":"money","🎁":"gift","🎫":"tag","🏷":"tag",
    "📦":"tag","🗄":"archive","📁":"folder","📂":"folder",
    "⚙":"settings","🔧":"settings","🔄":"sync","🔁":"sync","🔃":"sync",
    "⬅":"back","➡":"next","↩":"back","🏠":"home","✏":"edit",
    "✅":"check","❌":"cancel","⚠":"warning","❗":"warning","🚨":"warning",
    "❓":"help","ℹ":"info","🗑":"trash","➕":"plus","🔍":"search","🔎":"search",
    "📥":"download","📤":"upload","📢":"announce","📣":"announce",
    "🔔":"bell","⏳":"timer","🕐":"time","⏰":"time","📅":"calendar",
    "💬":"chat","🖥":"computer","💻":"computer","📱":"device","🤖":"device",
    "🍎":"apple","🍏":"apple","📊":"stats","📈":"stats","⚡":"bolt",
    "📋":"list","📝":"edit","📄":"file","🧾":"file","🔗":"link",
    "🔒":"lock","🔓":"unlock","🎉":"party","⭐":"star","☁":"cloud",
    "🌐":"globe","🚀":"bolt","🆘":"help","🛑":"cancel","🚫":"lock",
    "🏆":"award","✋":"hand","👆":"tap","☝":"tap","🧹":"clean","📌":"tag",
    "📭":"archive","📬":"archive","📫":"archive","📪":"archive",
    "💡":"info","🟢":"check","🔴":"cancel","⛔":"lock",
}
LEADING=re.compile(r"^("+"|".join(map(re.escape,sorted(PREFIX,key=len,reverse=True)))+r")[\ufe0e\ufe0f]?(?=\s|$)")
TOKENS=re.compile(r"(<[^>]*>)")
# Only known standalone UI glyphs inside prose, never arbitrary user text,
# URLs or code. Preserve their original Unicode fallback for notice routing.
INLINE=re.compile(r"(?<=[\s«(—])("+ "|".join(map(re.escape,sorted(("💳","✅","❌","🏆","👆","✋","🧹","🔄","📥","🎁","👤","❓","⚙"),key=len,reverse=True)))+r")[\ufe0e\ufe0f]?(?=\s|$|[»),.])")
PROTECTED={"code","pre","tg-emoji","a"}


def split_label(text):
    match=LEADING.match(text)
    if not match:
        return text,None
    return text[match.end():].lstrip(),PREFIX[match.group(1)]


def button_style(label):
    low=label.casefold()
    if low.startswith(("удалить ","подтвердить удаление","да, удалить","заблокировать","списать")):
        return "danger"
    if low.startswith(("подтвердить","да, подтвердить")) or low in ("да","сохранить"):
        return "success"
    if low.startswith(("оплатить","установка в 1 клик","установить ключ","установить vpn","купить ключ")):
        return "primary"
    return None


def decorate_button(button,reply=False):
    if getattr(button,"icon_custom_emoji_id",None):
        return button
    if getattr(button,"pay",False) or getattr(button,"callback_game",None) is not None:
        return button
    label,kind=split_label(button.text)
    if reply:
        kind=MAIN.get(label)
        if not kind:
            return button
    else:
        kind=LABELS.get(label,kind)
        callback=getattr(button,"callback_data",None) or ""
        if callback.startswith(("tariff_","extend_tariff_")) and kind!="gift":
            kind="tag"
        if label.startswith("Создать бэкап"):
            kind="archive"
        if not kind:
            for start,symbol in (("Удалить ","trash"),("Подтвердить удаление","trash"),("Да, удалить","trash"),
                ("Восстановить ","sync"),("Установить ","download"),("Оплатить ","money"),
                ("Назад ","back"),("В главное меню","home"),("Отмена","cancel")):
                if label.startswith(start):
                    kind=symbol
                    break
        if label.startswith(("Удалить ","Подтвердить удаление","Да, удалить")):
            kind="trash"
    if not kind or not label or "icon_custom_emoji_id" not in type(button).model_fields:
        return button
    changes={"text":label,"icon_custom_emoji_id":ICONS[kind]}
    style=button_style(label) if not reply else None
    if style and not getattr(button,"style",None) and "style" in type(button).model_fields:
        changes["style"]=style
    return button.model_copy(update=changes)


def decorate_markup(markup):
    if isinstance(markup,InlineKeyboardMarkup):
        field="inline_keyboard"
        reply=False
    elif isinstance(markup,ReplyKeyboardMarkup):
        field="keyboard"
        reply=True
    else:
        return markup
    rows=getattr(markup,field)
    changed=[[decorate_button(b,reply) for b in row] for row in rows]
    if all(a is b for old,new in zip(rows,changed) for a,b in zip(old,new)):
        return markup
    return markup.model_copy(update={field:changed})


def decorate_html(text):
    """Replace only leading decorative emoji; preserve rendered plain text,
    entities, URLs, custom emoji, code and all business notification markers.
    """
    parts=TOKENS.split(text)
    protected=[]
    beginning=True
    for i,part in enumerate(parts):
        if not part:
            continue
        if part.startswith("<") and part.endswith(">"):
            match=re.match(r"</?([a-zA-Z0-9-]+)",part)
            if match:
                tag=match.group(1).lower()
                if tag in PROTECTED:
                    if part.startswith("</"):
                        if protected and protected[-1]==tag:
                            protected.pop()
                    else:
                        protected.append(tag)
            continue
        if protected:
            beginning=part.endswith("\n")
            continue
        lines=part.split("\n")
        for j,line in enumerate(lines):
            def wrap(match):
                return f'<tg-emoji emoji-id="{ICONS[PREFIX[match.group(1)]]}">{match.group(0)}</tg-emoji>'
            # Inline glyphs are handled before adding any HTML tags.
            line=INLINE.sub(wrap,line)
            if beginning or j:
                # Plain numbering replaces colored keycap glyphs in FAQ and
                # instructions; do not touch digits inside code or links.
                line=re.sub(r"^([0-9])\ufe0f?\u20e3(?=\s)",r"\1.",line)
                line=LEADING.sub(wrap,line,count=1)
            lines[j]=line
        parts[i]="\n".join(lines)
        beginning=part.endswith("\n")
    return "".join(parts)


def decorate_method(method):
    changes={}
    markup=getattr(method,"reply_markup",None)
    styled=decorate_markup(markup)
    if styled is not markup:
        changes["reply_markup"]=styled
    if getattr(method,"parse_mode",None)=="HTML":
        for field,entities in (("text","entities"),("caption","caption_entities")):
            original=getattr(method,field,None)
            if isinstance(original,str) and not getattr(method,entities,None):
                updated=decorate_html(original)
                if original!=updated:
                    changes[field]=updated
    # editMessageMedia carries parse mode and caption on the media object.
    media=getattr(method,"media",None)
    if getattr(media,"parse_mode",None)=="HTML" and not getattr(media,"caption_entities",None):
        caption=getattr(media,"caption",None)
        if isinstance(caption,str):
            updated=decorate_html(caption)
            if updated!=caption:
                changes["media"]=media.model_copy(update={"caption":updated})
    return method.model_copy(update=changes) if changes else method


def skin_enabled(path=None):
    """The service environment overrides the shared, read-only DB setting."""
    value=os.environ.get("VPN4US_IOS_ICONS")
    if value is not None:
        return value=="1"
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    if path is None:
        from runtime_config import DB_PATH
        path=DB_PATH
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
            row=db.execute("SELECT value FROM settings WHERE key='ios_icons_enabled'").fetchone()
            return bool(row and row[0]=="true")
    except (sqlite3.Error,OSError,ValueError):
        return False


def attach_icon_skin(bot):
    """Apply one presentation middleware to a newly constructed Bot instance."""
    if skin_enabled():
        bot.session.middleware.register(IconSkin(enabled=True))
    return bot


class IconSkin:
    def __init__(self, *, enabled=None):
        self.enabled=skin_enabled() if enabled is None else bool(enabled)

    async def __call__(self,make_request,bot,method):
        if not self.enabled:
            return await make_request(bot,method)
        decorated=decorate_method(method)
        if decorated is method:
            return await make_request(bot,method)
        try:
            return await make_request(bot,decorated)
        except TelegramBadRequest as exc:
            # Retry ONLY a definitive rejection specifically of the skin.
            reason=str(exc).casefold()
            if not any(marker in reason for marker in (
                "custom emoji","custom_emoji","button_icon_invalid","icon_custom_emoji_id",
                "button_style_invalid","unsupported button style")):
                raise
            self.enabled=False
            LOG.warning("Telegram rejected icon skin; using standard presentation")
            return await make_request(bot,method)
