from runtime_config import DB_PATH
from date_display import display_date
from subscription_traffic import usage as live_subscription_usage, usage_label
import subscription_devices
from screen_navigation import render_screen, render_command, render_photo_screen
from form_navigation import FORM_SCREEN, is_current_screen, current_deposit_input
import asyncio
import hashlib
from balance_ledger import validate_deposit_amount, deposit_metadata, register_deposit, rubles
from subscription_renewal import expiry_presentation, renewable_subscriptions, renewal_tariff
from services.vpn_service import vpn_service
"""
Обработчики профиля и ключей
"""
import logging
import sqlite3
from datetime import datetime, timedelta
from html import escape
from aiogram.exceptions import TelegramBadRequest
from payment_fulfillment import _subscription_qr
from aiogram import Router, types, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.filters import Command

from database import get_setting, set_setting
from keyboards import (
    get_keys_keyboard,
    get_profile_keyboard,
    get_tariffs_keyboard,
    get_main_keyboard,
    get_confirmation_keyboard,
    get_back_keyboard
)
from states import EnterPromocode, AdminAddKey, UserExtendKey, CustomDeposit
from utils import (
    get_user_balance,
    get_subscription_details,
    get_tariff_by_id
)
from xui_client import XUIClient

router = Router()

ADMIN_ID = int(get_setting('admin_id') or 0)


# ============ ПРОФИЛЬ ============

@router.message(Command("profile"))
@router.message(F.text == "Профиль")
@router.message(F.text == "👤 Профиль")
async def profile(message: types.Message, *, callback=None):
    owner = callback.from_user.id if callback is not None else message.from_user.id
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute('SELECT first_name, created_at, referrer_id, balance FROM users WHERE telegram_id = ?', (owner,))
    user = c.fetchone()

    c.execute('SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ? AND is_active = 1 AND (end_date = "" OR datetime(end_date) > datetime("now"))', (owner,))
    active_subs_count = c.fetchone()[0]

    from admin_key_removal import visible_clause
    c.execute(f'SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ? AND {visible_clause(conn,"subscriptions")}', (owner,))
    total_subs_count = c.fetchone()[0]

    c.execute('SELECT COUNT(*) FROM users WHERE referrer_id = ?', (owner,))
    ref_count = c.fetchone()[0]

    conn.close()

    from customer_texts import render
    profile_text = render(DB_PATH,"text_profile",name=user[0] if user and user[0] else "Не указано",
        created_date=display_date(user[1] if user else None,"Неизвестно"),invited=ref_count,
        balance=f"{user[3] if user else 0:.2f}",active_keys=active_subs_count,total_keys=total_subs_count)


    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT COUNT(*) FROM promocodes WHERE is_active = 1 AND (valid_until IS NULL OR valid_until > datetime("now"))')
    has_promocodes = c.fetchone()[0] > 0
    conn.close()

    renderer = render_screen if callback is not None else render_command
    options = {} if callback is not None else {"keyboard": get_main_keyboard(owner)}
    await renderer(message,profile_text, **options,
        reply_markup=get_profile_keyboard(has_promocodes),
        parse_mode="HTML",
        disable_web_page_preview=True
    )

@router.callback_query(F.data == "back_to_profile")
async def back_to_profile(callback: types.CallbackQuery):
    await profile(callback.message,callback=callback)
    await callback.answer()

# ============ БАЛАНС И АВТО-ПРОДЛЕНИЕ ============

@router.callback_query(F.data == "balance_auto_renew")
async def balance_auto_renew_menu(callback: types.CallbackQuery):
    telegram_id = callback.from_user.id
    balance = get_user_balance(telegram_id)

    from customer_texts import render, Fragment
    from auto_renewal import enabled
    from contextlib import closing
    with closing(sqlite3.connect(DB_PATH)) as db:
        available=enabled(db)
    status="доступно" if available else "временно недоступно"
    text=render(DB_PATH,"text_balance",balance=f"{balance:.2f}",
        subscriptions=Fragment(f"<b>Автопродление:</b> {status}"))

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="💰 Пополнить баланс", callback_data="deposit")],
        [types.InlineKeyboardButton(text="🔄 Автопродление", callback_data="autorenew_menu")],
        [types.InlineKeyboardButton(text="Как это работает", callback_data="balance_help")],
        [types.InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="back_to_profile")]
    ])

    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "balance_help")
async def balance_help(callback: types.CallbackQuery):
    from customer_texts import render
    text=render(DB_PATH,"text_balance_help")

    kb = get_back_keyboard("balance_auto_renew")
    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

# ============ КЛЮЧИ ============

@router.callback_query(F.data == "my_keys")
async def show_my_keys(callback: types.CallbackQuery):
    from customer_texts import render

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ? AND is_active = 1', (callback.from_user.id,))
    count = c.fetchone()[0]
    conn.close()

    if count == 0:
        kb = get_back_keyboard("back_to_tariffs")
        await render_screen(callback.message, 
            render(DB_PATH,"text_no_keys"),
            reply_markup=kb,
            parse_mode="HTML"
        )
    else:
        await render_screen(callback.message, 
            render(DB_PATH,"text_my_keys"),
            reply_markup=get_keys_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
    await callback.answer()

@router.callback_query(F.data.startswith("key_"))
async def show_key_detail(callback: types.CallbackQuery):
    sub_id = int(callback.data.split("_")[1])
    await callback.answer()
    await render_key_detail(callback, sub_id)


async def render_key_detail(callback: types.CallbackQuery, sub_id: int, *, admin_view=False):
    if admin_view:
        from admin_form_navigation import private_admin, callback_is_current
        from admin_key_removal import status as removal_status
        if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
            return
        if await asyncio.to_thread(removal_status,DB_PATH,sub_id):
            await render_screen(callback.message,"Карточка недоступна.",reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(text="Назад",callback_data=f"admin_key_detail_{sub_id}")]]))
            return
    sub = get_subscription_details(sub_id)

    if not sub or (not admin_view and sub[8] != callback.from_user.id):
        await render_screen(callback.message, "❌ Подписка не найдена", parse_mode="HTML")
        return
    from admin_key_removal import status as removal_status
    if await asyncio.to_thread(removal_status,DB_PATH,sub_id)=="done":
        await render_screen(callback.message,"Ключ уже удалён.",reply_markup=get_back_keyboard("my_keys"))
        return

    sub_id, email, end_date, tariff_name, xui_client_uid, traffic_used, tariff_id, start_date, user_id = sub
    current, expiry_label, remaining = expiry_presentation(end_date,path=DB_PATH,subscription_id=sub_id)
    tariff = get_tariff_by_id(tariff_id)
    traffic_limit = tariff[4] if tariff else 0
    ip_limit = tariff[5] if tariff else 3
    from manual_key_terms import effective_limits
    traffic_limit, ip_limit = effective_limits(DB_PATH, sub_id, traffic_limit, ip_limit)
    if admin_view:
        traffic_text = usage_label(await live_subscription_usage(DB_PATH, sub_id, user_id))
        device_data = None
    else:
        traffic, device_data = await asyncio.gather(
            live_subscription_usage(DB_PATH, sub_id, user_id),
            subscription_devices.registry(DB_PATH, sub_id, user_id))
        traffic_text = usage_label(traffic)
    traffic_limit_str = f"{traffic_limit:.0f} ГБ" if traffic_limit > 0 else "∞"

    # Never query the shared panel or invent a link from an unrelated server.
    link = await vpn_service.get_subscription_link(sub_id)
    has_link = isinstance(link, str) and link.startswith("https://")
    if not has_link:
        link = "Ссылка недоступна — обратитесь в поддержку"

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT auto_renew,is_active FROM subscriptions WHERE id = ? AND telegram_id=?', (sub_id,user_id))
    auto_renew_row = c.fetchone()
    conn.close()
    auto_renew_enabled = auto_renew_row[0] == 1 if auto_renew_row else False
    auto_renew_text = "✅" if auto_renew_enabled else "❌"
    user_balance = get_user_balance(user_id)

    available = bool(auto_renew_row and auto_renew_row[1] == 1)
    current = current and available
    buttons = [
        [types.InlineKeyboardButton(text="🔄 Продлить", callback_data=f"renew_from_key_{sub_id}")],
        [types.InlineKeyboardButton(text=f"🔄 Автопродление {auto_renew_text}", callback_data=f"toggle_auto_renew_{sub_id}")],
    ] if available and end_date else []
    if current:
        buttons.insert(0,[types.InlineKeyboardButton(text="📥 Установить ключ", callback_data=f"install_key_{sub_id}")])
    if available and not admin_view:
        buttons.append([types.InlineKeyboardButton(text="📱 Мои устройства", callback_data=f"hwdevices_{sub_id}_0")])
        buttons.append([types.InlineKeyboardButton(text="🗑️ Удалить ключ", callback_data=f"delete_key_{sub_id}")])
    buttons.extend([
        [types.InlineKeyboardButton(text="⬅️ Назад к ключам", callback_data="my_keys")],
        [types.InlineKeyboardButton(text="🏠 На главную", callback_data="back_to_main")]
    ])
    if admin_view:
        buttons = [[types.InlineKeyboardButton(text="Назад",callback_data=f"admin_key_detail_{sub_id}")]]
    kb = types.InlineKeyboardMarkup(inline_keyboard=buttons)
    status_label = ("Истекает" if current else "Истёк" if available else "Окончание")
    remaining_label = ("Осталось: " + remaining if current else
                       "Срок действия истёк" if available and end_date else "Доступ отключён")
    if not end_date:
        status_label = "Срок действия"
        if current:
            remaining_label = remaining

    from subscription_renewal import display_key_name
    key_name_line = f"🔑 Имя ключа: <code>{escape(display_key_name(email))}</code>\n\n" if email else ""
    from customer_texts import render, Fragment
    text=render(DB_PATH,"text_key_card",tariff=tariff_name,key_name_line=Fragment(key_name_line),
        created_date=display_date(start_date,"Неизвестно"),status_label=status_label,
        end_date=expiry_label,remaining=remaining_label,traffic_used=traffic_text,
        traffic_limit=traffic_limit_str,ip_limit="∞" if ip_limit == 0 else ip_limit,balance=f"{user_balance:.2f}",
        auto_renew=auto_renew_text,subscription_url=link)
    if available and not admin_view:
        text += "\n📱 Устройства (занято мест): <b>" + escape(subscription_devices.summary(device_data)) + "</b>"

    message = callback.message
    if has_link:
        photo = types.BufferedInputFile(_subscription_qr(link), filename="subscription.png")
        if len(text.encode("utf-16-le")) // 2 <= 1024:
            media = types.InputMediaPhoto(media=photo, caption=text, parse_mode="HTML")
            await render_photo_screen(message,media,reply_markup=kb)
            return
        # A long caption cannot fit a QR card. Keep one tracked text screen
        # with the subscription link rather than leave an orphan QR photo.
    await render_screen(message,text,reply_markup=kb,parse_mode="HTML")

def device_callback_current(callback):
    message=callback.message
    return (message is not None and message.chat.type=="private"
            and message.chat.id==callback.from_user.id
            and is_current_screen(message,getattr(message,"message_id",None)))


async def render_device_list(callback,sid,page=0,notice=None):
    data=await subscription_devices.registry(DB_PATH,sid,callback.from_user.id)
    text,page,pages=subscription_devices.screen(data,page)
    if notice:
        text+="\n\n"+notice
    buttons=[]
    if data and data[0]:
        for number,d in enumerate(data[1][page*8:page*8+8],start=page*8+1):
            if not d["blocked"] and d["stamp"]:
                buttons.append([types.InlineKeyboardButton(text=subscription_devices.device_button(d,number),
                    callback_data=f"hwfree_{sid}_{d['id']}_{d['stamp']}")])
    nav=[]
    if page>0:
        nav.append(types.InlineKeyboardButton(text="◀",callback_data=f"hwdevices_{sid}_{page-1}"))
    if page+1<pages:
        nav.append(types.InlineKeyboardButton(text="▶",callback_data=f"hwdevices_{sid}_{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.extend([
        [types.InlineKeyboardButton(text="🔄 Обновить список",callback_data=f"hwdevices_{sid}_{page}")],
        [types.InlineKeyboardButton(text="⬅️ К карточке ключа",callback_data=f"key_{sid}")]
    ])
    await render_screen(callback.message,text,
                        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")


@router.callback_query(F.data.regexp(r"^hwid_notice_[1-9][0-9]{0,9}$"))
async def open_device_notice(callback: types.CallbackQuery):
    from callback_navigation import notice_button
    message=callback.message
    if (not message or message.chat.type!="private" or message.chat.id!=callback.from_user.id
            or not notice_button(message,callback.data)):
        await callback.answer("Откройте список ключей.",show_alert=True)
        return
    sid=int(callback.data.rsplit("_",1)[1])
    sub=get_subscription_details(sid)
    if not sub or sub[8]!=callback.from_user.id:
        await callback.answer("Подписка не найдена.",show_alert=True)
        return
    await callback.answer()
    await render_device_list(callback,sid)

@router.callback_query(F.data.regexp(r"^hwdevices_[0-9]{1,10}_[0-9]{1,5}$"))
async def show_key_devices(callback: types.CallbackQuery):
    if not device_callback_current(callback):
        await callback.answer("Откройте актуальную карточку ключа.",show_alert=True)
        return
    _,raw_sid,raw_page=callback.data.split("_")
    sid,page=int(raw_sid),int(raw_page)
    sub=get_subscription_details(sid)
    if not sub or sub[8]!=callback.from_user.id:
        await callback.answer("Подписка не найдена.",show_alert=True)
        return
    await callback.answer()
    await render_device_list(callback,sid,page)


@router.callback_query(F.data.regexp(r"^hwfree_[0-9]{1,10}_[0-9]{1,19}_[0-9a-f]{16}$"))
async def confirm_device_release(callback: types.CallbackQuery):
    if not device_callback_current(callback):
        await callback.answer("Откройте актуальную карточку ключа.",show_alert=True)
        return
    _,raw_sid,raw_id,stamp=callback.data.split("_")
    sid,did=int(raw_sid),int(raw_id)
    await callback.answer()
    data=await subscription_devices.registry(DB_PATH,sid,callback.from_user.id)
    device=subscription_devices.selected_device(data,did,stamp)
    if device is None:
        await render_device_list(callback,sid,notice="Устройство не найдено. Проверьте список.")
        return
    name=escape(subscription_devices.device_label(device)+" · "+subscription_devices.app_label(device["app"]))
    text=("Освободить место для нового устройства?\n\n<b>"+name+"</b>\n\n"
          "Сначала удалите подписку из VPN-приложения на этом устройстве. "
          "Затем подтвердите освобождение места.")
    buttons=[
        [types.InlineKeyboardButton(text="Подтвердить",callback_data=f"hwconfirm_{sid}_{did}_{stamp}")],
        [types.InlineKeyboardButton(text="Отмена",callback_data=f"hwdevices_{sid}_0")]
    ]
    await render_screen(callback.message,text,
                        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")


@router.callback_query(F.data.regexp(r"^hwconfirm_[0-9]{1,10}_[0-9]{1,19}_[0-9a-f]{16}$"))
async def release_device(callback: types.CallbackQuery):
    if not device_callback_current(callback):
        await callback.answer("Откройте актуальный список устройств.",show_alert=True)
        return
    _,raw_sid,raw_id,stamp=callback.data.split("_")
    sid,did=int(raw_sid),int(raw_id)
    await callback.answer()
    result=await subscription_devices.remove(DB_PATH,sid,callback.from_user.id,did,stamp)
    notice={"removed":"Место освобождено. Можно добавить новое устройство.",
            "stale":"Запись изменилась или недоступна.",
            "unknown":"Результат не подтверждён. Проверьте обновлённый список."}[result]
    await render_device_list(callback,sid,notice=notice)


# ============ ПРОДЛЕНИЕ КЛЮЧА ============

def expiry_renewal_choices(path, owner):
    from contextlib import closing
    with closing(sqlite3.connect(path)) as db:
        tariffs = dict(db.execute("SELECT id,tariff_id FROM subscriptions WHERE telegram_id=?", (owner,)))
    from subscription_renewal import owned_key_names
    names = owned_key_names(path, owner)
    buttons = []
    for sid, end, name in renewable_subscriptions(path, owner):
        try:
            current, label, _ = expiry_presentation(end,path=path,subscription_id=sid)
        except (ValueError, TypeError):
            continue
        tariff = renewal_tariff(path, tariffs.get(sid))
        from subscription_renewal import key_button_label
        caption = key_button_label(names.get(sid),end,path=path,subscription_id=sid)
        if tariff:
            action = f"extend_tariff_{tariff[0]}_{sid}"
        else:
            action = f"renew_from_key_{sid}"
        buttons.append([types.InlineKeyboardButton(text=caption, callback_data=action)])
    return buttons


@router.callback_query(F.data == "expiry_renew_select")
async def expiry_renew_select(callback: types.CallbackQuery):
    buttons = await asyncio.to_thread(expiry_renewal_choices, DB_PATH, callback.from_user.id)
    from customer_texts import render
    text = (render(DB_PATH,"text_renew_select")
            if buttons else "Нет доступных ключей для продления. Обратитесь в поддержку.")
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="back_to_profile")])
    await render_screen(callback.message, text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("renew_from_key_"))
async def renew_from_key(callback: types.CallbackQuery):
    try:
        sub_id = int(callback.data.removeprefix("renew_from_key_"))
        if sub_id <= 0:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный ключ", show_alert=True)
        return
    from payment_ledger import waiting_renewal, WAITING_RENEWAL_TEXT
    if waiting_renewal(DB_PATH,callback.from_user.id,sub_id):
        await callback.answer(WAITING_RENEWAL_TEXT,show_alert=True)
        return
    rows = renewable_subscriptions(DB_PATH, callback.from_user.id, sub_id)
    if not rows:
        await callback.answer("⛔ Продление недоступно. Обратитесь в поддержку.", show_alert=True)
        return
    _, end_date, name = rows[0]
    current, date_label, _ = expiry_presentation(end_date,path=DB_PATH,subscription_id=sub_id)
    status = "до" if current else "истёк"
    from customer_texts import render
    from subscription_renewal import owned_key_names
    from subscription_renewal import display_key_name
    key_name=display_key_name(owned_key_names(DB_PATH,callback.from_user.id).get(sub_id))
    await render_screen(callback.message,
        render(DB_PATH,"text_renew_tariff",key_id=key_name,status=status,end_date=date_label),
        reply_markup=get_tariffs_keyboard(subscription_id=sub_id,telegram_id=callback.from_user.id),
        parse_mode="HTML"
    )
    await callback.answer()

# ============ УДАЛЕНИЕ КЛЮЧА ============

from admin_broadcast import Previews as KeyRemovalPreviews
_user_key_removals=KeyRemovalPreviews()


def _private_current_key_action(callback):
    from admin_form_navigation import private_admin, callback_is_current
    return private_admin(callback,callback.from_user.id) and callback_is_current(callback)


@router.callback_query(F.data.startswith("delete_key_"))
async def user_delete_key(callback: types.CallbackQuery):
    from admin_key_removal import preview, preview_error
    from subscription_renewal import display_key_name
    if not _private_current_key_action(callback):
        await callback.answer("Откройте актуальную карточку ключа",show_alert=True)
        return
    owner=callback.from_user.id
    try:
        sid=int(callback.data.removeprefix("delete_key_"))
        expected=await asyncio.to_thread(preview,DB_PATH,sid,owner)
        if expected[0]["is_active"]!=1:
            raise ValueError("Key unavailable")
        token=_user_key_removals.create(str(owner),expected,"remove",sid,owner)
    except Exception as exc:
        await callback.answer(preview_error(exc),show_alert=True)
        return
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🗑️ Подтвердить удаление",callback_data=f"confirm_delete_key_{token}")],
        [types.InlineKeyboardButton(text="Отмена",callback_data=f"key_{sid}")],
    ])
    await render_screen(callback.message,
        f"Удалить ключ <code>{escape(display_key_name(expected[0]['xui_email']))}</code>?\n\n"
        "Доступ будет прекращён. Оставшиеся оплаченные дни будут потеряны. "
        "Автоматического возврата средств нет. Не оплачивайте ранее выставленные счета на продление этого ключа.",
        reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("confirm_delete_key_"))
async def user_confirm_delete_key(callback: types.CallbackQuery):
    from admin_key_removal import remove
    if not _private_current_key_action(callback):
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    owner=callback.from_user.id
    try:
        expected,kind,sid,confirmed_owner=_user_key_removals.take(str(owner),callback.data.removeprefix("confirm_delete_key_"))
        if kind!="remove" or owner!=confirmed_owner or expected[0]["telegram_id"]!=owner:
            raise ValueError("Invalid owner")
    except (ValueError,TypeError,KeyError):
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    await callback.answer("Проверяю и удаляю ключ")
    try:
        outcome=await asyncio.to_thread(remove,DB_PATH,sid,owner,expected,XUIClient)
    except Exception:
        outcome="blocked"
    message={
        "done":"Ключ удалён.",
        "absent":"Ключ уже отсутствовал в панели и удалён из списка.",
        "review":"Удаление не подтверждено панелью. Обратитесь в поддержку.",
        "held":"Операция уже зарегистрирована. Обратитесь в поддержку.",
        "blocked":"Ключ не удалён. Проверьте незавершённые операции или обратитесь в поддержку.",
    }[outcome]
    await render_screen(callback.message,message,reply_markup=get_back_keyboard("my_keys"))


# ============ ПОПОЛНЕНИЕ БАЛАНСА ============

def deposit_menu_content(owner, notice=""):
    balance = get_user_balance(owner)
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="100 ₽", callback_data="deposit_100")],
        [types.InlineKeyboardButton(text="200 ₽", callback_data="deposit_200")],
        [types.InlineKeyboardButton(text="500 ₽", callback_data="deposit_500")],
        [types.InlineKeyboardButton(text="1000 ₽", callback_data="deposit_1000")],
        [types.InlineKeyboardButton(text="✏️ Своя сумма", callback_data="deposit_custom")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="balance_auto_renew")]
    ])
    from customer_texts import render
    text=render(DB_PATH,"text_deposit_menu",balance=f"{balance:.2f}")
    return (f"{notice}\n\n{text}" if notice else text), kb


@router.callback_query(F.data == "deposit")
async def deposit_menu(callback: types.CallbackQuery):
    text, kb = deposit_menu_content(callback.from_user.id)
    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


DEPOSIT_PROMPT = (
    "<b>Пополнение баланса</b>\nШаг 1 из 1\n\nСумма: —\n\n"
    "Минимальная сумма: <b>10 ₽</b>\n"
    "Максимальная сумма: <b>100000 ₽</b>\n\n"
    "Введите число (например: 150, 250.50):"
)


@router.callback_query(F.data == "deposit_custom")
async def deposit_custom(callback: types.CallbackQuery, state: FSMContext):
    if await state.get_state() is not None:
        await callback.answer("Сначала завершите текущий ввод.", show_alert=True)
        return
    if not is_current_screen(callback.message, getattr(callback.message, "message_id", None)):
        await callback.answer("Откройте актуальное меню пополнения.", show_alert=True)
        return
    from form_navigation import cancel_form_keyboard
    result = await render_screen(callback.message, DEPOSIT_PROMPT,
        reply_markup=cancel_form_keyboard("cancel_custom_deposit"), parse_mode="HTML")
    screen_id = getattr(result, "message_id", None)
    if not is_current_screen(callback.message, screen_id):
        await callback.answer("Не удалось открыть форму. Попробуйте ещё раз.", show_alert=True)
        return
    await state.set_data({FORM_SCREEN: screen_id})
    await state.set_state(CustomDeposit.amount)
    await callback.answer()


@router.callback_query(F.data == "cancel_custom_deposit")
async def cancel_custom_deposit(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if (await state.get_state() != CustomDeposit.amount.state
            or data.get(FORM_SCREEN) != getattr(callback.message, "message_id", None)
            or not is_current_screen(callback.message, data.get(FORM_SCREEN))):
        await callback.answer("Ввод уже завершён", show_alert=True)
        return
    await state.clear()
    text, kb = deposit_menu_content(callback.from_user.id, "Пополнение отменено.")
    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


async def create_deposit_payment(bot, owner, amount, request_key):
    from payment_provider import get_yookassa_client
    from promo_checkout import payment_link, provider_fields
    username=(await bot.get_me()).username
    if not username:
        raise RuntimeError("Bot username unavailable")
    value=rubles(amount)
    # Deterministic for repeated delivery of the same Telegram event.
    key=hashlib.sha256(f"vpn4us-deposit:{owner}:{request_key}".encode()).hexdigest()
    metadata = deposit_metadata(owner, amount)
    provider=await asyncio.to_thread(get_yookassa_client,DB_PATH)
    payment=await asyncio.to_thread(provider.create,{
        "amount":{"value":f"{value:.2f}","currency":"RUB"},
        "confirmation":{"type":"redirect","return_url":f"https://t.me/{username}"},
        "capture":True,"description":f"Пополнение баланса на {value:.2f} ₽",
        "metadata":metadata
    },key)
    payment_id = provider_fields(payment, metadata, amount)
    await asyncio.to_thread(register_deposit, DB_PATH, payment_id, owner, amount)
    url = payment_link(payment)
    if not url:
        raise RuntimeError("Invalid confirmation URL")
    return types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=f"💳 Оплатить {value:.2f} ₽",url=url)],
        [types.InlineKeyboardButton(text="⬅️ Назад",callback_data="deposit")]
    ]), payment_id


@router.message(CustomDeposit.amount)
async def deposit_custom_amount(message: types.Message, state: FSMContext):
    if not await current_deposit_input(message, state):
        await state.clear()
        # Do not edit an unrelated active screen or create a payment.
        from screen_navigation import technical_notice
        await technical_notice(message,"Ввод суммы завершён. Откройте пополнение заново.")
        return
    raw = (message.text or "").strip()
    if raw.lower() in ("/cancel", "отмена", "cancel"):
        await state.clear()
        text, kb = deposit_menu_content(message.from_user.id, "Пополнение отменено.")
        await render_command(message, text, reply_markup=kb, parse_mode="HTML", clean_cancel=True)
        return
    try:
        amount = validate_deposit_amount(raw.replace(",", "."))
    except ValueError:
        from form_navigation import cancel_form_keyboard
        result = await render_command(message,
            "❌ Введите сумму от 10 до 100000 ₽, не более двух знаков после запятой.\n\n" + DEPOSIT_PROMPT,
            reply_markup=cancel_form_keyboard("cancel_custom_deposit"), parse_mode="HTML")
        # A deleted screen may have been replaced while reporting the error.
        screen_id = getattr(result, "message_id", None)
        if screen_id is not None:
            await state.update_data({FORM_SCREEN: screen_id})
        return

    # Stop accepting amounts before the provider request; a failed render
    # must never cause a second automatic payment creation.
    await state.clear()
    try:
        kb, payment_id = await create_deposit_payment(message.bot, message.from_user.id, amount,
                                           f"message:{message.chat.id}:{message.message_id}")
    except Exception:
        logging.error("Deposit creation failed")
        await render_command(message, "Не удалось подготовить платёж. Обратитесь в поддержку.",
                             reply_markup=get_back_keyboard("deposit"))
        return
    await render_command(message, f"💳 Пополнение баланса: {rubles(amount):.2f} ₽\nНажмите кнопку для оплаты.",
                         reply_markup=kb,checkout_payment_id=payment_id)


@router.callback_query(F.data.startswith("deposit_"))
async def deposit_process(callback: types.CallbackQuery):
    if callback.data=="deposit_custom":
        return
    try:
        amount=validate_deposit_amount(callback.data.removeprefix("deposit_"))
        kb,payment_id=await create_deposit_payment(callback.bot,callback.from_user.id,amount,f"callback:{callback.id}")
        await render_screen(callback.message, f"💳 Пополнение баланса: {rubles(amount):.2f} ₽\nНажмите кнопку для оплаты.",reply_markup=kb,checkout_payment_id=payment_id)
    except Exception:
        logging.error("Deposit creation failed")
        await render_screen(callback.message, "Не удалось подготовить платёж. Обратитесь в поддержку.")
    await callback.answer()


# ============ АВТО-ПРОДЛЕНИЕ ============

def autorenew_content(owner):
    from contextlib import closing
    with closing(sqlite3.connect(DB_PATH)) as db:
        rows=db.execute("""SELECT s.id,t.name,s.end_date,s.auto_renew,t.price_rub,s.xui_email
            FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id
            JOIN servers v ON v.id=s.server_id JOIN users u ON u.telegram_id=s.telegram_id
            WHERE s.telegram_id=? AND s.is_active=1 AND s.managed_by_vpn4us=1
            AND v.is_active=1 AND u.is_blocked=0 AND t.is_active=1 AND t.price_rub>0
            ORDER BY s.id""",(owner,)).fetchall()
        from auto_renewal import enabled
        available=enabled(db)
    lines=["\nАвтопродление доступно." if available else "\nАвтопродление пока недоступно. Настройки сохраняются, списаний не будет."]
    buttons=[]
    for sid,name,end,optin,price,email in rows:
        from subscription_renewal import display_key_name
        _,date,_=expiry_presentation(end,path=DB_PATH,subscription_id=sid)
        buttons.append([types.InlineKeyboardButton(
            text=f"{'✅' if optin else '❌'} {display_key_name(email)} · {date} · {price:.2f} ₽",
            callback_data=f"autorenew_set:{sid}:{0 if optin else 1}")])
    if not rows:
        lines.append("\nНет подписок с доступным автопродлением.")
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="balance_auto_renew")])
    from customer_texts import render, Fragment
    return render(DB_PATH,"text_autorenew_menu",subscriptions=Fragment("\n".join(lines))),types.InlineKeyboardMarkup(inline_keyboard=buttons)


@router.callback_query(F.data == "autorenew_menu")
async def autorenew_menu(callback: types.CallbackQuery):
    text,kb=autorenew_content(callback.from_user.id)
    await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML")
    await callback.answer()


def set_autorenew_preference(owner,sid,value):
    from contextlib import closing
    if type(value) is not int or value not in (0,1):
        return False
    with closing(sqlite3.connect(DB_PATH)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        cur=db.execute("""UPDATE subscriptions SET auto_renew=?
            WHERE id=? AND telegram_id=? AND is_active=1 AND managed_by_vpn4us=1
            AND EXISTS(SELECT 1 FROM users u WHERE u.telegram_id=? AND u.is_blocked=0)
            AND EXISTS(SELECT 1 FROM servers v WHERE v.id=subscriptions.server_id AND v.is_active=1)
            AND EXISTS(SELECT 1 FROM tariffs t WHERE t.id=subscriptions.tariff_id AND t.is_active=1 AND t.price_rub>0)
            """,(value,sid,owner,owner))
        return cur.rowcount==1


@router.callback_query(F.data.startswith("autorenew_set:"))
async def autorenew_set(callback: types.CallbackQuery):
    try:
        _,sid,value=callback.data.split(":")
        changed=set_autorenew_preference(callback.from_user.id,int(sid),int(value))
    except (ValueError,sqlite3.Error):
        changed=False
    if not changed:
        await callback.answer("Подписка недоступна",show_alert=True)
        return
    text,kb=autorenew_content(callback.from_user.id)
    await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML")
    await callback.answer("Настройка сохранена")


@router.callback_query(F.data.startswith("toggle_auto_renew_"))
async def toggle_auto_renew(callback: types.CallbackQuery):
    sub_id = int(callback.data.replace("toggle_auto_renew_", ""))
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT telegram_id, auto_renew FROM subscriptions WHERE id = ?', (sub_id,))
    sub = c.fetchone()

    if not sub or sub[0] != callback.from_user.id:
        await callback.answer("⛔ Доступ запрещён")
        conn.close()
        return

    current_status = sub[1] or 0
    new_status = 0 if current_status else 1
    conn.close()
    if not set_autorenew_preference(callback.from_user.id,sub_id,new_status):
        await callback.answer("Автопродление недоступно для этого ключа",show_alert=True)
        return

    status_text = "✅ Включено" if new_status else "❌ Выключено"
    await callback.answer(f"Автопродление: {status_text}", show_alert=True)

    await render_key_detail(callback, sub_id)

# ============ ПРОМОКОДЫ И ДОСТИЖЕНИЯ ============

def promo_menu_content(owner):
    """Build the same parent menu for callbacks and text cancellation."""
    from trigger_manager import trigger_manager
    from datetime import datetime

    trigger_manager.cleanup_expired_promocodes(owner)

    active = trigger_manager.get_user_promocodes(owner)

    text = ""
    from promo_reservations import open_reservation, manual_discount_status, archive_info
    pending = open_reservation(DB_PATH,owner)
    from marketing_checkout import open_claim
    campaign_pending=open_claim(DB_PATH,owner)
    archived = archive_info(DB_PATH,owner) if pending else None
    manual = manual_discount_status(DB_PATH,owner)
    if archived and archived["archived"]:
        text += "📁 Счёт со скидкой отложен. Резерв сохранён.\n\n"
    elif pending:
        text += "⏳ Скидка зарезервирована в ожидающем счёте.\n\n"

    if manual:
        discount, deadline = manual
        text += f"🏷️ Ручной промокод: <b>{escape(discount)}</b>\n"
        if deadline:
            text += f"Срок действия: {escape(display_date(deadline))}\n"
        text += "\n"
    if active:
        text += "🟢 <b>Ранее выданные промокоды:</b>\n\n"
        for promo in active:
            days_left = (datetime.fromisoformat(promo['expires_at']) - datetime.now()).days
            if promo['discount_percent'] > 0:
                discount_text = f"{promo['discount_percent']}%"
            else:
                discount_text = f"{promo['discount_amount']}₽"
            text += f"📌 <b>{escape(promo['code'])}</b> — {discount_text} (ещё {days_left} дн.)\n"
        text += "\n💡 Нажмите «Мои промокоды» для управления\n\n"
    else:
        text += "ℹ️ <b>Нет ранее выданных активных промокодов</b>\n\n"

    from customer_texts import render, Fragment
    text=render(DB_PATH,"text_promo_menu",promo_details=Fragment(text))

    buttons = [
        [types.InlineKeyboardButton(text="🎫 Мои промокоды", callback_data="my_promocodes")],
        [types.InlineKeyboardButton(text="🎫 Ввести промокод", callback_data="profile_promocode")],
    ]
    if campaign_pending:
        buttons.append([types.InlineKeyboardButton(text="🎁 Акционный счёт",callback_data="campaign_check")])
    if pending:
        buttons.append([types.InlineKeyboardButton(
            text="📁 Отложенный счёт со скидкой" if archived and archived["archived"] else "🧾 Ожидающий счёт со скидкой",
            callback_data="promo_pending")])
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="back_to_profile")])
    kb = types.InlineKeyboardMarkup(inline_keyboard=buttons)

    return text, kb


@router.callback_query(F.data == "promo_achievements")
async def promo_achievements_menu(callback: types.CallbackQuery, state: FSMContext=None):
    if state is not None and await state.get_state()==EnterPromocode.waiting.state:
        await state.clear()
    text, kb = promo_menu_content(callback.from_user.id)
    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "my_promocodes")
async def show_my_promocodes(callback: types.CallbackQuery):
    """Мои промокоды (уровень 2)"""
    from trigger_manager import trigger_manager
    from datetime import datetime

    trigger_manager.cleanup_expired_promocodes(callback.from_user.id)
    active = trigger_manager.get_user_promocodes(callback.from_user.id)
    used = trigger_manager.get_user_used_promocodes(callback.from_user.id)

    text = "🎫 <b>Мои промокоды</b>\n\n"

    if not active and not used:
        text += "У вас пока нет промокодов.\n"
        text += "Введите промокод, если получили его от администратора."
        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="promo_achievements")]
        ])
        await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
        await callback.answer()
        return

    buttons = []

    if active:
        for promo in active:
            days_left = (datetime.fromisoformat(promo['expires_at']) - datetime.now()).days
            discount_text = f"{promo['discount_percent']}%" if promo['discount_percent'] > 0 else f"{promo['discount_amount']}₽"
            expires_date = datetime.fromisoformat(promo['expires_at']).strftime("%d.%m.%Y")
            
            is_expired = days_left < 0
            status_emoji = "✅" if not is_expired else "❌"
            
            buttons.append([types.InlineKeyboardButton(
                text=f"{status_emoji} {promo['code']} ({discount_text}) до {expires_date}",
                callback_data=f"apply_promo_{promo['id']}"
            )])

    if used:
        text += "🔒 <b>Использованные:</b>\n\n"
        for promo in used[:5]:
            discount_text = f"{promo['discount_percent']}%" if promo['discount_percent'] > 0 else f"{promo['discount_amount']}₽"
            text += f"📌 {promo['code']} ({discount_text}) — {display_date(promo['used_at'])}\n"
        text += "\n"

    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад", callback_data="promo_achievements")])

    await render_screen(callback.message, 
        text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("apply_promo_"))
async def apply_promo_confirm(callback: types.CallbackQuery):
    """Подтверждение применения промокода (уровень 3)"""
    from trigger_manager import trigger_manager
    from datetime import datetime

    promo_id = int(callback.data.replace("apply_promo_", ""))
    promos = trigger_manager.get_user_promocodes(callback.from_user.id)
    promo = next((p for p in promos if p['id'] == promo_id), None)

    if not promo:
        await callback.answer("❌ Промокод не найден", show_alert=True)
        await show_my_promocodes(callback)
        return

    discount_text = f"{promo['discount_percent']}%" if promo['discount_percent'] > 0 else f"{promo['discount_amount']}₽"
    days_left = (datetime.fromisoformat(promo['expires_at']) - datetime.now()).days

    from customer_texts import render
    text=render(DB_PATH,"text_promo_detail",promo_code=promo["code"],discount=discount_text,remaining_days=days_left)

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="📦 К тарифам", callback_data="back_to_tariffs")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="my_promocodes")]
    ])

    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("confirm_apply_promo_"))
async def confirm_apply_promo(callback: types.CallbackQuery):
    """Подтверждение применения промокода (уровень 4)"""
    from trigger_manager import trigger_manager
    promo_id = int(callback.data.replace("confirm_apply_promo_", ""))

    if trigger_manager.use_promocode(callback.from_user.id, promo_id):
        await callback.answer("Награда доступна. Скидка определяется при покупке.", show_alert=True)
    else:
        await callback.answer("❌ Не удалось применить", show_alert=True)
    await show_my_promocodes(callback)


@router.callback_query(F.data.in_({"my_achievements","achievements_help"}))
async def retired_achievements(callback: types.CallbackQuery):
    await promo_achievements_menu(callback)


PROMO_PROMPT = (
    "<b>Ввод промокода</b>\nШаг 1 из 1\n\nПромокод: —\n\n"
    "Введите промокод, чтобы получить скидку на подписку.\n"
    "Промокоды действуют ограниченное время.\n\n"
    "✏️ Отправьте код промокода в этом чате."
)


@router.callback_query(F.data == "profile_promocode")
async def profile_promocode(callback: types.CallbackQuery, state: FSMContext):
    if await state.get_state() is not None:
        await callback.answer("Сначала завершите текущий ввод.", show_alert=True)
        return
    if not is_current_screen(callback.message, getattr(callback.message, "message_id", None)):
        await callback.answer("Откройте актуальное меню промокодов.", show_alert=True)
        return
    from form_navigation import cancel_form_keyboard
    result = await render_screen(callback.message, PROMO_PROMPT,
        reply_markup=cancel_form_keyboard("promo_achievements"), parse_mode="HTML")
    mid = getattr(result, "message_id", None)
    if not is_current_screen(callback.message, mid):
        await callback.answer("Не удалось открыть форму. Попробуйте ещё раз.", show_alert=True)
        return
    await state.set_data({FORM_SCREEN: mid})
    await state.set_state(EnterPromocode.waiting)
    await callback.answer()
