"""Shared renderer for bot-owned interactive callback screens.

Text screens are edited in place. Media-to-text and reply keyboards need a
replacement. Send first, then retire the old interactive screen. Never erase
payment/issuance notifications and never retry an ambiguous send.
"""
import logging
import asyncio
import sqlite3
import time
from contextlib import closing
from weakref import WeakValueDictionary
from runtime_config import DATA_DIR, DB_PATH
from callback_navigation import prepare_buttons, invalidate, remember, NOTICE_PREFIXES, KEY_NOTICE_PREFIXES, durable_install_markup, PURCHASE_NOTICE_PREFIXES
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import ReplyKeyboardMarkup, ReplyKeyboardRemove, ForceReply

LOG=logging.getLogger(__name__)


def significant_message(message):
    text=getattr(message,"text",None) or getattr(message,"caption",None) or ""
    if text.startswith(KEY_NOTICE_PREFIXES + NOTICE_PREFIXES + PURCHASE_NOTICE_PREFIXES + ("Оплата получена\n\nСумма: ",)):
        return True
    if durable_install_markup(message):
        return True
    markup=getattr(message,"reply_markup",None)
    return any(getattr(button,"callback_data",None)=="paid_key_guide"
               for row in (getattr(markup,"inline_keyboard",None) or []) for button in row)


async def retire_screen(message):
    try:
        await message.delete()
    except TelegramAPIError:
        # A replacement already exists. Do not retry the send or report that
        # the business operation failed just because cleanup was unavailable.
        try:
            await message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            LOG.warning("Old navigation screen could not be retired")


async def _render_screen(message,text,**kwargs):
    """Render one screen. Only use for navigation from a bot-owned message."""
    if significant_message(message):
        return await message.answer(text,**kwargs)
    reply=kwargs.get("reply_markup")
    needs_replacement=(getattr(message,"text",None) is None or
                       isinstance(reply,(ReplyKeyboardMarkup,ReplyKeyboardRemove,ForceReply)))
    if not needs_replacement:
        try:
            result=await message.edit_text(text,**kwargs)
            return message if result is True else result
        except TelegramBadRequest as exc:
            reason=str(exc).lower()
            if "message is not modified" in reason:
                return message
            if not any(part in reason for part in
                       ("message can't be edited","message to edit not found","there is no text in the message to edit")):
                raise
    new=await message.answer(text,**kwargs)
    await retire_screen(message)
    return new


# Only explicit navigation screens are registered, not business notifications.
NAV_DB_PATH = DATA_DIR / "navigation.db"
_locks = WeakValueDictionary()


def _key(message, *, command=False):
    chat=getattr(message,"chat",None)
    bot=getattr(message,"bot",None)
    actor=getattr(message,"from_user",None)
    if getattr(chat,"type",None)!="private" or bot is None:
        return None
    expected=chat.id if command else bot.id
    if getattr(actor,"id",None)!=expected:
        return None
    return (bot.id,chat.id)


def _lock(key):
    lock=_locks.get(key)
    if lock is None:
        lock=asyncio.Lock()
        _locks[key]=lock
    return lock


def _screen_db():
    db=sqlite3.connect(NAV_DB_PATH,timeout=5)
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS active_screens(
            bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('text','photo')),
            PRIMARY KEY(bot_id,chat_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS checkout_screens(
            bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL, payment_id TEXT NOT NULL,
            PRIMARY KEY(bot_id,chat_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS technical_messages(
            bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            delete_after INTEGER NOT NULL, expires_at INTEGER NOT NULL,
            PRIMARY KEY(bot_id,chat_id,message_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS release_screen_requests(
            bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            action TEXT NOT NULL, revision TEXT NOT NULL, requested_at REAL NOT NULL,
            buttons TEXT NOT NULL, PRIMARY KEY(bot_id,chat_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS keyboard_anchors(
            bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY(bot_id,chat_id))""")
    except Exception:
        db.close()
        raise
    return db


def _read(key):
    with closing(_screen_db()) as db:
        return db.execute("SELECT message_id,kind FROM active_screens WHERE bot_id=? AND chat_id=?",key).fetchone()


def _save(key,mid,kind):
    with closing(_screen_db()) as db,db:
        db.execute("""INSERT INTO active_screens(bot_id,chat_id,message_id,kind)
            VALUES(?,?,?,?) ON CONFLICT(bot_id,chat_id) DO UPDATE
            SET message_id=excluded.message_id,kind=excluded.kind""",(*key,mid,kind))


def _forget_checkout(key):
    with closing(_screen_db()) as db,db:
        db.execute("DELETE FROM checkout_screens WHERE bot_id=? AND chat_id=?",key)


def _track_checkout(key,mid,payment_id):
    # Only the exact private screen carrying a verified provider link is tracked.
    if not isinstance(payment_id,str) or not payment_id or not isinstance(mid,int) or mid<=0:
        return
    with closing(_screen_db()) as db,db:
        db.execute("""INSERT OR REPLACE INTO checkout_screens
            (bot_id,chat_id,message_id,payment_id) VALUES(?,?,?,?)""",(*key,mid,payment_id))


async def prune_checkout_screens(bot,*,db_path=None):
    """Retire only a still-current checkout for its owner's terminal local order.

    Run in the bot process under the same lock as screen rendering. A webhook
    never deletes a Telegram message by a stale ID. No payment state is changed.
    """
    with closing(_screen_db()) as db:
        rows=db.execute("""SELECT chat_id,message_id,payment_id FROM checkout_screens
            WHERE bot_id=?""",(bot.id,)).fetchall()
    if not rows:
        return
    with closing(sqlite3.connect(db_path or DB_PATH,timeout=5)) as db:
        # A verified deferred renewal is paid even though fulfillment is
        # pending. Retire only the exact tracked order, not another checkout.
        has_deferred=bool(db.execute("""SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='deferred_payment_outbox'""").fetchone())
        due=[]
        for chat_id,mid,pid in rows:
            terminal=db.execute("""SELECT 1 FROM payments WHERE payment_id=? AND telegram_id=?
                AND status IN ('paid','canceled','refunded')""",(pid,chat_id)).fetchone()
            deferred=has_deferred and db.execute("""SELECT 1 FROM payments p
                JOIN payment_processing j USING(payment_id)
                JOIN deferred_payment_outbox d USING(payment_id)
                WHERE p.payment_id=? AND p.telegram_id=? AND p.status='pending'
                  AND j.payment_state='verified' AND j.is_legacy=0
                  AND j.refund_state='none' AND j.vpn_state IN ('not_started','processing','needs_review')""",
                (pid,chat_id)).fetchone()
            if terminal or deferred:
                due.append((chat_id,mid,pid))
    for chat_id,mid,pid in due[:25]:
        key=(bot.id,chat_id)
        async with _lock(key):
            with closing(_screen_db()) as db:
                current=db.execute("""SELECT message_id,payment_id FROM checkout_screens
                    WHERE bot_id=? AND chat_id=?""",key).fetchone()
            if current!=(mid,pid):
                continue
            if _read(key)!=(mid,"text") or _read_anchor(key)==mid:
                _forget_checkout(key)
                continue
            try:
                await bot.delete_message(chat_id=chat_id,message_id=mid)
            except TelegramAPIError:
                # A stale link must be disabled even if Telegram refuses deletion.
                try:
                    await bot.edit_message_reply_markup(chat_id=chat_id,message_id=mid,reply_markup=None)
                except TelegramBadRequest as exc:
                    reason=str(exc).lower()
                    if not any(x in reason for x in ("message to edit not found","message is not modified")):
                        continue
                except TelegramAPIError:
                    continue
            invalidate(key)
            with closing(_screen_db()) as db,db:
                db.execute("DELETE FROM checkout_screens WHERE bot_id=? AND chat_id=?",key)
                db.execute("DELETE FROM active_screens WHERE bot_id=? AND chat_id=? AND message_id=?",(*key,mid))


def _read_anchor(key):
    with closing(_screen_db()) as db:
        row=db.execute("SELECT message_id FROM keyboard_anchors WHERE bot_id=? AND chat_id=?",key).fetchone()
        return row[0] if row else None


def _save_anchor(key,mid):
    with closing(_screen_db()) as db,db:
        db.execute("""INSERT INTO keyboard_anchors(bot_id,chat_id,message_id)
            VALUES(?,?,?) ON CONFLICT(bot_id,chat_id) DO UPDATE
            SET message_id=excluded.message_id""",(*key,mid))


async def _ensure_keyboard(message,key,keyboard,*,refresh=False):
    """Send a dedicated keyboard message, never register it as a screen."""
    previous=_read_anchor(key)
    if previous is not None and not refresh:
        return False
    anchor=await message.answer(
        "Главное меню VPN4US",
        reply_markup=keyboard)
    mid=getattr(anchor,"message_id",None)
    if not isinstance(mid,int) or mid<=0:
        raise RuntimeError("Keyboard message ID unavailable")
    _save_anchor(key,mid)
    if previous is not None and previous!=mid:
        await _retire_id(message.bot,key[1],previous)
    return True


async def render_home(message,text,*,keyboard,welcome_banner=False,**kwargs):
    """One visible home message doubles as the durable keyboard anchor.

    Always send a fresh home on /start or /menu, even after local history
    deletion. Create the active inline screen only on the next navigation.
    """
    async def send_home():
        if welcome_banner:
            from welcome_banner import send_welcome
            return await send_welcome(message, text, keyboard, kwargs)
        return await message.answer(text,reply_markup=keyboard,**kwargs)

    key=_key(message,command=True)
    if key is None:
        return await send_home()
    async with _lock(key):
        old_anchor=_read_anchor(key)
        old_screen=_read(key)
        _forget_checkout(key)
        invalidate(key)
        anchor=await send_home()
        mid=getattr(anchor,"message_id",None)
        if not isinstance(mid,int) or mid<=0:
            raise RuntimeError("Home message ID unavailable")
        with closing(_screen_db()) as db,db:
            db.execute("""INSERT INTO keyboard_anchors(bot_id,chat_id,message_id)
                VALUES(?,?,?) ON CONFLICT(bot_id,chat_id) DO UPDATE
                SET message_id=excluded.message_id""",(*key,mid))
            db.execute("DELETE FROM active_screens WHERE bot_id=? AND chat_id=?",key)
        # Only previously registered UI messages are retired. Never treat
        # the new anchor as an editable active screen.
        retired=set()
        for old in (old_anchor,old_screen[0] if old_screen else None):
            if old is not None and old!=mid and old not in retired:
                await _retire_id(message.bot,key[1],old)
                retired.add(old)
        await _clean_command(message)
        return anchor


MENU_COMMANDS=frozenset((
    "👤 Профиль","💳 Купить ключ","📋 Купить ключ","🎁 Пригласить друга","❓ Вопросы",
    "📥 Установить VPN","⚙️ Админ-панель","🔧 Админ-панель","/start","/menu","/profile",
    "/buy","/install","/faq","/help","/referral","/admin",
    "Профиль","Купить ключ","Пригласить друга","Вопросы","Установить VPN","Админ-панель",
))


async def clean_form_input(message):
    """Only call after a verified private form has handled this exact input."""
    if _key(message,command=True) is None:
        return
    try:
        await message.delete()
    except TelegramAPIError:
        # Cleanup failure must not replay a payment or other committed action.
        LOG.info("Form input could not be removed")


async def technical_notice(message,text,*,ttl=15,**kwargs):
    """Send only an explicitly transient bot reply; never track business notices."""
    result=await message.answer(text,**kwargs)
    key=_key(message,command=True)
    mid=getattr(result,"message_id",None)
    if key is not None and type(mid) is int and mid>0:
        now=int(time.time())
        try:
            with closing(_screen_db()) as db,db:
                db.execute("INSERT OR REPLACE INTO technical_messages VALUES(?,?,?,?,?)",
                           (*key,mid,now+max(5,min(60,int(ttl))),now+47*3600))
        except sqlite3.Error:
            LOG.warning("Technical notice cleanup could not be registered")
    return result


async def prune_technical_notices(bot,*,now=None):
    """Remove only bot-owned message IDs registered by technical_notice."""
    now=int(time.time()) if now is None else int(now)
    with closing(_screen_db()) as db,db:
        db.execute("DELETE FROM technical_messages WHERE expires_at<=?",(now,))
        due=db.execute("""SELECT chat_id,message_id FROM technical_messages
            WHERE bot_id=? AND delete_after<=? ORDER BY delete_after LIMIT 25""",(bot.id,now)).fetchall()
    for chat_id,mid in due:
        key=(bot.id,chat_id)
        async with _lock(key):
            row=_read(key)
            if (row and row[0]==mid) or _read_anchor(key)==mid:
                remove=True
            else:
                try:
                    await bot.delete_message(chat_id=chat_id,message_id=mid)
                    remove=True
                except TelegramBadRequest as exc:
                    reason=str(exc).lower()
                    remove=any(x in reason for x in ("message to delete not found","message can't be deleted","message cannot be deleted"))
                except TelegramAPIError:
                    remove=False
            with closing(_screen_db()) as db,db:
                if remove:
                    db.execute("DELETE FROM technical_messages WHERE bot_id=? AND chat_id=? AND message_id=?",(*key,mid))
                else:
                    db.execute("UPDATE technical_messages SET delete_after=? WHERE bot_id=? AND chat_id=? AND message_id=?",(now+60,*key,mid))


async def technical_notice_worker(bot):
    while True:
        try:
            await prune_technical_notices(bot)
            await prune_checkout_screens(bot)
        except Exception as exc:
            LOG.warning("Technical notice cleanup unavailable: %s",type(exc).__name__)
        await asyncio.sleep(10)


async def _clean_command(message):
    # Only recognized private navigation commands and supported /start
    # payloads, after a successful screen update. Never erase arbitrary input.
    import re
    text=getattr(message,"text",None)
    if _key(message,command=True) is None:
        return
    if text not in MENU_COMMANDS:
        if not isinstance(text,str) or not re.fullmatch(
                r"/start(?:@[A-Za-z0-9_]{5,32})?(?:[ \t]+(?:m_[a-f0-9]{24}|ref_[0-9]{1,19}))?",text):
            return
    try:
        await message.delete()
    except TelegramAPIError:
        LOG.info("Navigation command could not be removed")


async def _retire_id(bot,chat_id,mid):
    try:
        await bot.delete_message(chat_id=chat_id,message_id=mid)
    except TelegramAPIError:
        try:
            await bot.edit_message_reply_markup(chat_id=chat_id,message_id=mid,reply_markup=None)
        except TelegramAPIError:
            LOG.warning("Previous active screen could not be retired")


async def _remember(key,message,result,previous,kind,*,retired_source=False,buttons=None):
    mid=getattr(result,"message_id",None)
    if not isinstance(mid,int) or mid<=0:
        return
    _save(key,mid,kind)
    remember(key,mid,buttons or {})
    if previous and previous[0]!=mid:
        if retired_source and previous[0]==message.message_id:
            return
        await _retire_id(message.bot,key[1],previous[0])


async def _edit_campaign_caption(message,text,kwargs):
    """Edit the exact photo the user tapped; never replay ambiguous edits."""
    from aiogram.types import InlineKeyboardMarkup
    if (not getattr(message,"photo",None) or significant_message(message)
            or not isinstance(text,str) or len(text.encode("utf-16-le"))//2>1024
            or not isinstance(kwargs.get("reply_markup"),InlineKeyboardMarkup)):
        return None
    opts={k:v for k,v in kwargs.items() if k in ("reply_markup","parse_mode")}
    try:
        result=await message.edit_caption(caption=text,**opts)
        return message if result is True else result
    except TelegramBadRequest as exc:
        reason=str(exc).lower()
        if "message is not modified" in reason:
            return message
        if not any(part in reason for part in ("message can't be edited","message to edit not found",
                                               "caption is too long","message caption is too long")):
            raise
        return None


async def render_screen(message,text,*,checkout_payment_id=None,campaign_caption=False,**kwargs):
    key=_key(message)
    if key is None:
        return await _render_screen(message,text,**kwargs)
    async with _lock(key):
        previous=_read(key)
        _forget_checkout(key)
        preserved=significant_message(message)
        reply=kwargs.get("reply_markup")
        keyboard_added=False
        if isinstance(reply,ReplyKeyboardMarkup):
            keyboard_added=await _ensure_keyboard(message,key,reply)
            kwargs.pop("reply_markup")
        kwargs,buttons=prepare_buttons(kwargs)
        invalidate(key)
        if keyboard_added:
            # Keep the first screen below the new keyboard anchor.
            result=await message.answer(text,**kwargs)
            if not preserved:
                await retire_screen(message)
        else:
            result=await _edit_campaign_caption(message,text,kwargs) if campaign_caption else None
            if result is None:
                result=await _render_screen(message,text,**kwargs)
                kind="text"
            else:
                kind="photo"
        if keyboard_added:
            kind="text"
        if preserved and previous and previous[0]==message.message_id:
            previous=None
        await _remember(key,message,result,previous,kind,retired_source=not preserved,buttons=buttons)
        _track_checkout(key,getattr(result,"message_id",None),checkout_payment_id)
        return result


async def render_update_notice(message, value, text, **kwargs):
    """Promote a validated availability notice into the single active screen.

    The original notice becomes the confirmation screen; previously active
    navigation is retired only after the new screen is registered. Ordinary
    business notices always retain their original preservation semantics.
    """
    from callback_navigation import notice_button
    key=_key(message)
    if key is None or not value.startswith("upd_notice_") or not notice_button(message,value):
        raise ValueError("Invalid update notice")
    async with _lock(key):
        previous=_read(key)
        if previous and previous[0]==message.message_id:
            raise ValueError("Update notice already opened")
        _forget_checkout(key)
        kwargs,buttons=prepare_buttons(kwargs)
        invalidate(key)
        try:
            result=await message.edit_text(text,**kwargs)
            if result is True:
                result=message
        except TelegramBadRequest as exc:
            reason=str(exc).lower()
            if "message is not modified" in reason:
                result=message
            elif any(part in reason for part in ("message can't be edited","message to edit not found","there is no text in the message to edit")):
                result=await message.answer(text,**kwargs)
            else:
                raise
        mid=getattr(result,"message_id",None)
        if not isinstance(mid,int) or mid<=0:
            raise RuntimeError("Update screen ID unavailable")
        await _remember(key,message,result,previous,"text",buttons=buttons)
        if mid!=message.message_id and (not previous or previous[0]!=message.message_id):
            await retire_screen(message)
        return result


async def _render_command_locked(message,key,text,kwargs,*,force_new=False,checkout_payment_id=None):
    previous=_read(key)
    _forget_checkout(key)
    reply=kwargs.get("reply_markup")
    kwargs,buttons=prepare_buttons(kwargs)
    invalidate(key)
    if not force_new and previous and previous[1]=="text" and not isinstance(reply,(ReplyKeyboardMarkup,ReplyKeyboardRemove,ForceReply)):
        try:
            result=await message.bot.edit_message_text(text=text,chat_id=key[1],
                                                        message_id=previous[0],**kwargs)
            remember(key,previous[0],buttons)
            _track_checkout(key,previous[0],checkout_payment_id)
            return result
        except TelegramBadRequest as exc:
            reason=str(exc).lower()
            if "message is not modified" in reason:
                _track_checkout(key,previous[0],checkout_payment_id)
                return None
            if not any(part in reason for part in ("message can't be edited",
                    "message to edit not found","there is no text in the message to edit")):
                raise
    result=await message.answer(text,**kwargs)
    await _remember(key,message,result,previous,"text",buttons=buttons)
    _track_checkout(key,getattr(result,"message_id",None),checkout_payment_id)
    return result


async def render_command(message,text,*,keyboard=None,refresh_keyboard=False,clean_cancel=False,checkout_payment_id=None,force_new=False,**kwargs):
    """Open a menu; optionally maintain its separate keyboard and clean the command."""
    key=_key(message,command=True)
    if key is None:
        return await message.answer(text,**kwargs)
    async with _lock(key):
        added=False
        if keyboard is not None:
            added=await _ensure_keyboard(message,key,keyboard,refresh=refresh_keyboard)
            if isinstance(kwargs.get("reply_markup"),ReplyKeyboardMarkup):
                kwargs.pop("reply_markup")
        # A reply-menu command must bring navigation below any asynchronous
        # key/receipt/renewal notices. Telegram does not scroll to edited old
        # messages. Keep inline navigation edits, and retire only the old UI.
        fresh_menu = keyboard is not None and getattr(message,"text",None) in MENU_COMMANDS
        result=await _render_command_locked(message,key,text,kwargs,force_new=force_new or added or fresh_menu,checkout_payment_id=checkout_payment_id)
        if clean_cancel and getattr(message,"text",None)=="/cancel":
            try:
                await message.delete()
            except TelegramAPIError:
                LOG.info("Cancellation command could not be removed")
        elif keyboard is not None:
            await _clean_command(message)
        return result


async def render_photo_screen(message,media,**kwargs):
    """Track a QR card, preserving a significant message if used as origin."""
    key=_key(message)
    async def show():
        if not significant_message(message):
            try:
                result=await message.edit_media(media=media,**kwargs)
                return message if result is True else result
            except TelegramBadRequest as exc:
                reason=str(exc).lower()
                if "message is not modified" in reason:
                    return message
                if not any(part in reason for part in ("message can't be edited",
                            "message to edit not found","there is no media in the message to edit")):
                    raise
        result=await message.answer_photo(photo=media.media,caption=media.caption,
                                          parse_mode=media.parse_mode,**kwargs)
        if not significant_message(message):
            await retire_screen(message)
        return result
    if key is None:
        return await show()
    async with _lock(key):
        previous=_read(key)
        _forget_checkout(key)
        preserved=significant_message(message)
        kwargs,buttons=prepare_buttons(kwargs)
        invalidate(key)
        result=await show()
        if preserved and previous and previous[0]==message.message_id:
            previous=None
        await _remember(key,message,result,previous,"photo",retired_source=not preserved,buttons=buttons)
        return result
