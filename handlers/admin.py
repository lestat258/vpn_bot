"""Telegram administration. Specific handlers register before the navigation fallback."""
from runtime_config import DB_PATH
from date_display import display_date
from admin_user_list import load_users, user_card, set_user_block
from balance_ledger import admin_adjust, rubles, kopecks, MAX_KOPECKS
from admin_form_navigation import begin as form_begin, step as form_step, retry as form_retry, finish as form_finish
from admin_form_navigation import parent_for, back_keyboard, CONFIRM_TOKEN, callback_is_current, private_admin, FORM_SCREEN, SKIP_TOKEN
from screen_navigation import render_screen
from contextlib import closing
from html import escape
import logging
import sqlite3
import asyncio
from datetime import datetime
from aiogram import types, F
from aiogram.fsm.context import FSMContext
from keyboards import get_admin_keyboard, get_user_list_keyboard, get_user_action_keyboard, get_user_keys_admin_keyboard
from states import SendMessageToUser, AdminAddKey, AdminExtendKey, AdminEditKeyTerms, AdminDeposit, AdminWithdraw
from services import vpn_service
from utils import get_user_by_telegram_id
from xui_client import XUIClient
import backup_manager  # Preserve process timezone during the V24 transition.
from .admin_registry import ADMIN_ID, router

from .admin_registry import extend_temp

# ============================================================
# АДМИН: ПОЛЬЗОВАТЕЛИ
# ============================================================

@router.callback_query(F.data == "admin_users")
@router.callback_query(F.data.startswith("admin_users:"))
async def admin_users(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    parts = callback.data.split(":")
    selected, page = parts[1:] if len(parts) == 3 else ("all", "1")
    listing = await asyncio.to_thread(load_users, DB_PATH, selected, page, page_size=12)
    label = listing["filters"][listing["selected"]]
    text = (f"👥 <b>Пользователи · {label}</b>\n"
            f"Найдено: {listing['count']} из {listing['total_users']} · "
            f"Страница {listing['page']} из {listing['pages']}")
    await render_screen(callback.message,
        text,
        reply_markup=get_user_list_keyboard(listing),
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data.regexp(r"^user_[0-9]+(?::[a-z]+:[0-9]+)?$"))
async def admin_user_card(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    identity, *listing = callback.data.removeprefix("user_").split(":")
    telegram_id = int(identity)
    return_to = ":".join(["admin_users", *listing])

    await render_user_card(callback,telegram_id,return_to=return_to)


async def render_user_card(callback,telegram_id,*,return_to="admin_users",answer=True):
    result=await asyncio.to_thread(user_card,DB_PATH,telegram_id)
    if result is None:
        await callback.answer("❌ Пользователь не найден",show_alert=True)
        return
    user,keys_count=result
    _,_,username,first_name,created_at,is_blocked,balance=user
    text=(
        f"👤 <b>Карточка пользователя</b>\n\n"
        f"📛 Имя: {escape(first_name or 'Не указано')}\n"
        f"🆔 ID: {telegram_id}\n"
        f"📝 Username: @{escape(username or 'Нет')}\n"
        f"📅 Регистрация: {display_date(created_at, 'Неизвестно')}\n"
        f"🔑 Ключей: {keys_count}\n"
        f"💰 Баланс: {balance or 0:.2f} ₽\n"
        f"🚫 Статус: {'🔴 Заблокирован' if is_blocked else '🟢 Активен'}"
    )
    await render_screen(callback.message,text,
        reply_markup=get_user_action_keyboard(telegram_id,return_to=return_to,blocked=bool(is_blocked)),
        parse_mode="HTML")
    if answer:
        await callback.answer()


@router.callback_query(F.data.startswith("user_back_to_"))
async def admin_back_to_user_card(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    await render_user_card(callback,int(callback.data.removeprefix("user_back_to_")))


@router.callback_query(F.data.startswith("user_list_keys_"))
async def admin_list_keys_for_user(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    telegram_id = int(callback.data.replace("user_list_keys_", ""))

    keyboard = await asyncio.to_thread(get_user_keys_admin_keyboard, telegram_id)
    title = "Ключи пользователя" if len(keyboard.inline_keyboard) > 2 else "У пользователя нет ключей"
    await render_screen(callback.message, title, reply_markup=keyboard)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_key_detail_"))
async def admin_key_detail(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    sub_id = int(callback.data.replace("admin_key_detail_", ""))

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.id, s.xui_email, s.end_date, t.name, s.xui_client_uid,
               s.start_date, s.traffic_used_gb, s.telegram_id, t.traffic_gb, t.ip_limit
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.id = ?
    ''', (sub_id,))
    sub = c.fetchone()
    conn.close()

    if not sub:
        await callback.answer("❌ Ключ не найден",show_alert=True)
        return

    sub_id, email, end_date, tariff_name, client_uid, start_date, traffic_used, user_id, tariff_traffic, tariff_ip = sub
    await callback.answer()
    from subscription_traffic import usage, usage_label
    traffic_text = usage_label(await usage(DB_PATH, sub_id, user_id))
    from manual_key_terms import effective_limits, ip_limit_label
    _, ip_limit = await asyncio.to_thread(effective_limits, DB_PATH, sub_id, tariff_traffic, tariff_ip)
    from subscription_renewal import expiry_presentation
    try:
        current, expiry, remaining = expiry_presentation(end_date,path=DB_PATH,subscription_id=sub_id)
        term = (f"📅 Истекает: {expiry}\n"
                f"⏳ {('Осталось: ' if current else '')}{remaining}\n"
                if end_date else "📅 Срок действия: бессрочно\n")
    except (ValueError,TypeError):
        term="📅 Срок действия требует проверки\n"

    text = (
        f"🔑 <b>Карточка ключа</b>\n\n"
        f"📦 Тариф: {escape(tariff_name)}\n"
        f"📧 Email: <code>{escape((email or '').removeprefix('user_'))}</code>\n"
        f"📅 Создан: {display_date(start_date, 'Неизвестно')}\n"
        f"{term}"
        f"📊 Трафик: {traffic_text}\n"
        f"🌐 Лимит IP: {ip_limit_label(ip_limit)}\n"
    )

    from admin_key_removal import status as removal_status
    removed=await asyncio.to_thread(removal_status,DB_PATH,sub_id)
    if removed:
        text+="\n"+("🗑️ Ключ удалён" if removed=="done" else "⚠️ Удаление требует сверки")
    extend = [[types.InlineKeyboardButton(text="🔄 Продлить", callback_data=f"admin_extend_key_{sub_id}")]] if end_date and not removed else []
    delete = [] if removed else [[types.InlineKeyboardButton(text="🗑️ Удалить ключ", callback_data=f"admin_delete_key_confirm_{sub_id}|{user_id}")]]
    edit = [] if removed else [[types.InlineKeyboardButton(text="✏️ Изменить параметры", callback_data=f"admin_edit_key_terms_{sub_id}|{user_id}")]]
    show = [] if removed else [[types.InlineKeyboardButton(text="Показать карточку ключа", callback_data=f"admin_show_key_{sub_id}")]]
    kb = types.InlineKeyboardMarkup(inline_keyboard=show + extend + edit + delete + [
        [types.InlineKeyboardButton(text="⬅️ Назад к ключам", callback_data=f"user_list_keys_{user_id}")]
    ])

    await render_screen(callback.message,
        text,
        reply_markup=kb,
        parse_mode="HTML"
    )


@router.callback_query(F.data.startswith("admin_show_key_"))
async def admin_show_key(callback: types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальную карточку ключа.",show_alert=True)
        return
    try:
        sid=int(callback.data.removeprefix("admin_show_key_"))
        if not 0<sid<2**63:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный ключ.",show_alert=True)
        return
    from .profile import render_key_detail
    await callback.answer()
    await render_key_detail(callback,sid,admin_view=True)


def admin_issue_tariff(tariff_id):
    from web_key_issue import selected_tariff
    from web_key_issue import grant_context
    with closing(sqlite3.connect(DB_PATH)) as db:
        from tariff_device_limits import get
        from manual_key_terms import admin_tariff
        row=admin_tariff(db,tariff_id)
        return (*row,get(db,tariff_id,manual=True)) if row else None


def admin_issue_owner(user_id):
    from web_key_issue import owner_available
    return owner_available(DB_PATH, user_id)


@router.callback_query(F.data.startswith("user_add_key_"))
async def admin_add_key_for_user(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    try:
        user_id=int(callback.data.removeprefix("user_add_key_"))
        if user_id<=0 or not admin_issue_owner(user_id):
            raise ValueError
    except ValueError:
        await callback.answer("Пользователь недоступен",show_alert=True)
        return
    from manual_key_terms import admin_tariffs, is_admin_tariff
    with closing(sqlite3.connect(DB_PATH)) as db:
        tariffs=admin_tariffs(db)
    if not tariffs:
        await callback.answer("Нет доступных тарифов",show_alert=True)
        return
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=(f"🛡️ {t[1]} — только администратор" if is_admin_tariff(t[1]) else f"{t[1]} — {t[2]}₽ / {t[3]} дн."),
            callback_data=f"admin_tariff_select_{t[0]}|{user_id}")] for t in tariffs])
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,AdminAddKey.tariff_id,
        f"🔑 Выдача нового ключа пользователю {user_id}\nВыберите тариф:",fields={"user_id":user_id},keyboard=kb)


@router.callback_query(F.data.startswith("admin_tariff_select_"))
async def admin_add_key_tariff(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    data=await state.get_data()
    try:
        raw=callback.data.removeprefix("admin_tariff_select_").split("|")
        tariff_id,user_id=map(int,raw)
        if user_id!=data.get("user_id") or not admin_issue_owner(user_id):
            raise ValueError
    except ValueError:
        await callback.answer("Выберите пользователя заново",show_alert=True)
        return
    tariff=admin_issue_tariff(tariff_id)
    if not tariff:
        await callback.answer("Тариф недоступен",show_alert=True)
        return
    await form_begin(callback,state,AdminAddKey.days,
        "Введите срок в днях (0 — бессрочно):",
        fields={"user_id":user_id,"tariff_id":tariff_id,"tariff":tariff})


@router.message(AdminAddKey.days)
async def admin_add_key_days(message: types.Message, state: FSMContext, *, callback=None):
    from manual_key_terms import parse_term
    data=await state.get_data()
    from web_key_issue import grant_context
    try:
        tariff=grant_context(DB_PATH,data["user_id"],data["tariff_id"],expected=data["tariff"],include_devices=len(data["tariff"])==7)
    except ValueError:
        await form_finish(message,state,"Пользователь или тариф изменились. Откройте форму заново.",callback=callback)
        return
    try:
        days=parse_term(('/skip' if callback is not None else message.text),tariff[3],"days")
    except (ValueError,TypeError):
        await form_retry(message,state,"❌ Введите целое число от 0 до 36500.",callback=callback)
        return
    await form_step(message,state,AdminAddKey.traffic,
        "Введите лимит трафика в ГБ.\n0 — без ограничений.",callback=callback,days=days)


@router.message(AdminAddKey.traffic)
async def admin_add_key_traffic(message: types.Message, state: FSMContext, *, callback=None):
    from manual_key_terms import parse_term
    data=await state.get_data()
    from web_key_issue import grant_context
    try:
        tariff=grant_context(DB_PATH,data["user_id"],data["tariff_id"],expected=data["tariff"],include_devices=len(data["tariff"])==7)
    except ValueError:
        await form_finish(message,state,"Пользователь или тариф изменились. Откройте форму заново.",callback=callback)
        return
    try:
        traffic_gb=parse_term(('/skip' if callback is not None else message.text),tariff[4],"traffic")
    except (ValueError,TypeError):
        await form_retry(message,state,"❌ Введите число от 0 до 1000000.",callback=callback)
        return
    await form_step(message,state,AdminAddKey.ip_limit,
        "Введите лимит IP.\n0 — без ограничений.",callback=callback,traffic_gb=traffic_gb)


@router.message(AdminAddKey.ip_limit)
async def admin_add_key_ip(message: types.Message, state: FSMContext, *, callback=None):
    from manual_key_terms import parse_term, validate_terms, limit_label
    data=await state.get_data()
    from web_key_issue import grant_context
    try:
        tariff=grant_context(DB_PATH,data["user_id"],data["tariff_id"],expected=data["tariff"],include_devices=len(data["tariff"])==7)
    except ValueError:
        await form_finish(message,state,"Пользователь или тариф изменились. Откройте форму заново.",callback=callback)
        return
    try:
        ip_limit=parse_term(('/skip' if callback is not None else message.text),tariff[5],"ip")
        days, traffic_gb, ip_limit=validate_terms(data["days"],data["traffic_gb"],ip_limit)
    except (ValueError,TypeError):
        await form_retry(message,state,"❌ Введите целое число от 0 до 100000.",callback=callback)
        return
    await form_step(message,state,AdminAddKey.device_limit,
        "Введите лимит устройств (0–100).\n0 — без ограничения.",callback=callback,ip_limit=ip_limit)


@router.message(AdminAddKey.device_limit)
async def admin_add_key_devices(message: types.Message,state: FSMContext,*,callback=None):
    from manual_key_terms import validate_terms,limit_label
    from web_key_issue import grant_context
    from tariff_device_limits import validate,label
    data=await state.get_data()
    try:
        tariff=grant_context(DB_PATH,data["user_id"],data["tariff_id"],expected=data["tariff"],include_devices=True)
        days,traffic_gb,ip_limit=validate_terms(data["days"],data["traffic_gb"],data["ip_limit"])
        devices=validate("/skip" if callback is not None else message.text,tariff[6])
    except (ValueError,TypeError,KeyError):
        await form_retry(message,state,"Проверьте лимит устройств и актуальность тарифа.",callback=callback)
        return
    duration="Бессрочно" if days==0 else f"{days} дн."
    await form_step(message,state,AdminAddKey.confirm,
        f"Подтвердите выдачу нового ключа\n\nПользователь: {data['user_id']}\n"
        f"Тариф: {escape(str(tariff[1]))}\nСрок: {duration}\nТрафик: {limit_label(traffic_gb,' ГБ')}\n"
        f"Лимит устройств: {label(devices)}\nТехнический IP: {limit_label(ip_limit)}\n\nОплата не списывается.",callback=callback,device_limit=devices)


@router.callback_query(F.data.startswith("user_send_message_"))
async def send_message_from_user_card(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    try:
        telegram_id=int(callback.data.removeprefix("user_send_message_"))
        if telegram_id<=0:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный пользователь",show_alert=True)
        return
    user=get_user_by_telegram_id(telegram_id)
    if not user:
        await callback.answer("Пользователь не найден",show_alert=True)
        return
    user_name=user[2] or user[3] or str(telegram_id)
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,SendMessageToUser.message_text,
        f"💬 <b>Отправка сообщения пользователю</b>\nШаг 1 из 1\n\n👤 Пользователь: {escape(str(user_name))}\n"
        f"🆔 ID: {telegram_id}\nТекст: —\n\nВведите текст сообщения (поддерживается HTML). "
        "После ввода сообщение будет отправлено сразу.",
        fields={"user_id":telegram_id,"user_name":user_name})


@router.message(SendMessageToUser.message_text)
async def send_message_process(message: types.Message, state: FSMContext):
    data=await state.get_data()
    user_id=data.get("user_id")
    if type(user_id) is not int or user_id<=0 or not get_user_by_telegram_id(user_id):
        await form_finish(message,state,"Пользователь не найден. Сообщение не отправлено.")
        return
    if len(message.text.encode("utf-16-le"))//2>3900:
        await form_retry(message,state,"❌ Сообщение слишком длинное (до 3900 символов UTF-16).")
        return
    # Never retry an ambiguous Telegram send; preserve the recipient-specific back button.
    try:
        await message.bot.send_message(chat_id=user_id,
            text=f"📨 <b>Сообщение от администратора</b>\n\n{message.text}",parse_mode="HTML")
    except Exception as exc:
        logging.warning("Admin message delivery requires review: %s",type(exc).__name__)
        await form_finish(message,state,"Не удалось подтвердить отправку. Проверьте доставку перед повтором.")
        return
    await form_finish(message,state,f"✅ Сообщение отправлено пользователю {data.get('user_name',user_id)}.")


def admin_balance_keyboard(telegram_id, *, review=False):
    buttons = []
    if not review:
        buttons.extend([
            [types.InlineKeyboardButton(text="💰 Пополнить", callback_data=f"user_deposit_{telegram_id}")],
            [types.InlineKeyboardButton(text="💸 Списать", callback_data=f"user_withdraw_{telegram_id}")]
        ])
    else:
        buttons.append([types.InlineKeyboardButton(text="🔍 Проверить баланс", callback_data=f"user_balance_{telegram_id}")])
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад", callback_data=f"user_back_to_{telegram_id}")])
    return types.InlineKeyboardMarkup(inline_keyboard=buttons)


@router.callback_query(F.data.startswith("user_balance_"))
async def admin_user_balance(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    telegram_id = int(callback.data.replace("user_balance_", ""))
    await render_admin_balance(callback, telegram_id)


async def render_admin_balance(callback, telegram_id, *, canceled=False):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT balance FROM users WHERE telegram_id = ?', (telegram_id,))
    user = c.fetchone()
    conn.close()

    if not user:
        await callback.answer("❌ Пользователь не найден",show_alert=True)
        return

    balance = user[0] or 0

    kb = admin_balance_keyboard(telegram_id)

    await render_screen(callback.message,
        ("❌ Операция отменена\n\n" if canceled else "") +
        f"💰 <b>Баланс пользователя</b>\n\n"
        f"Текущий баланс: <b>{balance:.2f} ₽</b>\n\n"
        f"Выберите действие:",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

def admin_balance_snapshot(owner):
    with closing(sqlite3.connect(DB_PATH)) as db:
        row=db.execute("SELECT balance FROM users WHERE telegram_id=?",(owner,)).fetchone()
    return kopecks(row[0] or 0) if row else None


async def admin_balance_start(callback,state,*,withdraw):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальный баланс пользователя.",show_alert=True)
        return
    prefix="user_withdraw_" if withdraw else "user_deposit_"
    try:
        owner=int(callback.data.removeprefix(prefix))
        if owner<=0:
            raise ValueError
        balance=admin_balance_snapshot(owner)
        if balance is None:
            raise ValueError
    except (ValueError,TypeError,OverflowError):
        await callback.answer("Пользователь или баланс недоступен.",show_alert=True)
        return
    extend_temp.pop(callback.from_user.id,None)
    label="Списание" if withdraw else "Пополнение"
    group=AdminWithdraw if withdraw else AdminDeposit
    await form_begin(callback,state,group.amount,
        f"<b>{label} баланса</b>\nШаг 1 из 1\n\nПользователь: {owner}\nТекущий баланс: {rubles(balance):.2f} ₽\nСумма: —\n\n"
        "Введите сумму в рублях:",fields={"user_id":owner})


@router.callback_query(F.data.startswith("user_deposit_"))
async def admin_deposit_start(callback: types.CallbackQuery,state: FSMContext):
    await admin_balance_start(callback,state,withdraw=False)


@router.callback_query(F.data.startswith("user_withdraw_"))
async def admin_withdraw_start(callback: types.CallbackQuery,state: FSMContext):
    await admin_balance_start(callback,state,withdraw=True)


async def admin_balance_operation(message,state,*,withdraw):
    if not private_admin(message,ADMIN_ID):
        await state.clear()
        from screen_navigation import technical_notice
        await technical_notice(message,"⛔ Доступ запрещён")
        return
    data=await state.get_data()
    owner=data.get("user_id")
    if type(owner) is not int or owner<=0:
        await form_finish(message,state,"Пользователь не выбран. Откройте карточку заново.")
        return
    try:
        n=kopecks((message.text or "").strip().replace(",","."),positive=True,maximum=MAX_KOPECKS)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите сумму от 0,01 до 100000 ₽, не более двух знаков после запятой.")
        return
    balance=admin_balance_snapshot(owner)
    if balance is None:
        await form_finish(message,state,"Пользователь не найден.")
        return
    if withdraw and n>balance:
        await form_retry(message,state,f"❌ Недостаточно средств. Текущий баланс: {rubles(balance):.2f} ₽.")
        return
    label="Списание" if withdraw else "Пополнение"
    sign="−" if withdraw else "+"
    group=AdminWithdraw if withdraw else AdminDeposit
    await form_step(message,state,group.confirm,
        f"Подтвердите операцию: {label.lower()}\n\nПользователь: {owner}\n"
        f"Сумма: {sign}{rubles(n):.2f} ₽\nБаланс на момент проверки: {rubles(balance):.2f} ₽\n\n"
        "Это ручная корректировка внутреннего баланса. Банковский платёж или возврат не создаётся.",
        amount=f"{rubles(n):.2f}")


@router.message(AdminDeposit.amount)
async def admin_deposit_process(message: types.Message,state: FSMContext):
    await admin_balance_operation(message,state,withdraw=False)


@router.message(AdminWithdraw.amount)
async def admin_withdraw_process(message: types.Message,state: FSMContext):
    await admin_balance_operation(message,state,withdraw=True)


@router.callback_query(F.data.startswith("admin_balance_apply_"))
async def admin_balance_apply(callback: types.CallbackQuery,state: FSMContext):
    current=await state.get_state()
    data=await state.get_data()
    if (current not in (AdminDeposit.confirm.state,AdminWithdraw.confirm.state)
            or not private_admin(callback,ADMIN_ID) or not callback_is_current(callback)
            or data.get(FORM_SCREEN)!=getattr(callback.message,"message_id",None)
            or callback.data!=data.get(CONFIRM_TOKEN)):
        await callback.answer("Подтверждение устарело.",show_alert=True)
        return
    owner=data.get("user_id")
    if type(owner) is not int or owner<=0:
        await state.clear()
        await callback.answer("Пользователь не выбран.",show_alert=True)
        return
    withdraw=current==AdminWithdraw.confirm.state
    # Close the form before attempting any financial write. The same token
    # is also the durable ledger identity, independent of callback/message ID.
    token=callback.data
    await state.clear()
    await callback.answer()
    review=False
    try:
        amount=data["amount"]
        n=kopecks(amount,positive=True,maximum=MAX_KOPECKS)
        balance,changed=await asyncio.to_thread(admin_adjust,DB_PATH,
            "admin-confirm:"+token,owner,callback.from_user.id,amount,withdraw=withdraw)
        label="Списание" if withdraw else "Пополнение"
        text=(f"✅ {label}: {rubles(n):.2f} ₽\nПользователь: {owner}\n"
              f"Баланс после операции: {rubles(balance):.2f} ₽")
        if not changed:
            text="Операция уже учтена.\n"+text
    except (ValueError,KeyError,TypeError):
        text="Операция недоступна: проверьте сумму, остаток и наличие блокировки средств."
    except Exception:
        logging.error("Administrative balance operation requires review")
        text="Результат операции не подтверждён. Проверьте журнал перед повтором."
        review=True
    await render_screen(callback.message,text,reply_markup=admin_balance_keyboard(owner,review=review))


@router.callback_query(F.data.startswith("user_block_"))
async def admin_block_user(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    identity,sep,state=callback.data.removeprefix("user_block_").partition(":")
    if not identity.isdigit() or not sep or state not in ("0","1"):
        await callback.answer("Откройте карточку заново",show_alert=True)
        return
    telegram_id=int(identity)
    expected=state=="1"
    try:
        blocked=await asyncio.to_thread(set_user_block,DB_PATH,telegram_id,not expected,expected=expected)
    except ValueError as exc:
        await callback.answer(str(exc),show_alert=True)
        return
    await callback.answer("✅ Пользователь "+("заблокирован" if blocked else "разблокирован"),show_alert=True)
    await render_user_card(callback,telegram_id,answer=False)


from . import admin_tariffs as _tariffs  # Register before the fallback handler.

# ============================================================
# АДМИН: ПРОДЛЕНИЕ КЛЮЧА (ИСПРАВЛЕНО: ИСПОЛЬЗУЕТ vpn_service)
# ============================================================

def admin_renew_target(sub_id):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return db.execute("""SELECT s.id,s.telegram_id,s.tariff_id,s.end_date,s.server_id,s.xui_client_uid,s.xui_subid,s.xui_email
            FROM subscriptions s JOIN users u ON u.telegram_id=s.telegram_id JOIN servers v ON v.id=s.server_id
            WHERE s.id=? AND s.is_active=1 AND s.managed_by_vpn4us=1 AND u.is_blocked=0 AND v.is_active=1""",
            (sub_id,)).fetchone()


@router.callback_query(F.data.startswith("admin_extend_key_"))
async def admin_extend_key_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    try:
        sub_id=int(callback.data.removeprefix("admin_extend_key_"))
        if sub_id<=0:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный ключ",show_alert=True)
        return
    target=admin_renew_target(sub_id)
    if not target:
        await callback.answer("Ключ недоступен для продления",show_alert=True)
        return
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,AdminExtendKey.days,
        f"<b>Продление ключа</b>\nШаг 1 из 1\n\nКлюч: {escape(target[-1] or 'без имени')}\nПользователь: {target[1]}\nСрок до: {display_date(target[3])}\nДобавить дней: —\n\n"
        "Введите количество дней (или 0 для отмены):",
        fields={"subscription_id":sub_id,"target":target})


@router.message(AdminExtendKey.days)
async def admin_extend_key_process(message: types.Message, state: FSMContext):
    data=await state.get_data()
    try:
        days=int(message.text)
        if not 0<=days<=36500:
            raise ValueError
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите целое число от 1 до 36500.")
        return
    if days==0:
        await form_finish(message,state,"Продление отменено.")
        return
    target=admin_renew_target(data["subscription_id"])
    if not target or tuple(data["target"])!=target:
        await form_finish(message,state,"Ключ изменился. Откройте карточку заново.")
        return
    await form_step(message,state,AdminExtendKey.confirm,
        f"Подтвердите продление ключа {escape(target[-1] or 'без имени')}\n\nПользователь: {target[1]}\n"
        f"Добавить: {days} дн.\n\nОплата не списывается.",days=days)


@router.callback_query(F.data.startswith("admin_edit_key_terms_"))
async def admin_edit_key_terms_start(callback: types.CallbackQuery, state: FSMContext):
    from admin_key_edit import read
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальную карточку ключа",show_alert=True)
        return
    try:
        sid,owner=map(int,callback.data.removeprefix("admin_edit_key_terms_").split("|"))
        if min(sid,owner)<=0:
            raise ValueError("Invalid identity")
        snapshot=await asyncio.to_thread(read,DB_PATH,sid,owner,XUIClient)
    except Exception as exc:
        logging.warning("Key edit unavailable: %s",type(exc).__name__)
        await callback.answer("Редактирование недоступно. Проверьте принадлежность ключа и версию панели.",show_alert=True)
        return
    await form_begin(callback,state,AdminEditKeyTerms.days,
        "Введите срок в днях с текущего дня.\n0 — бессрочно.",
        fields={"subscription_id":sid,"snapshot":snapshot})


@router.message(AdminEditKeyTerms.days)
async def admin_edit_key_terms_days(message: types.Message,state: FSMContext, *, callback=None):
    from manual_key_terms import parse_term,limit_label
    data=await state.get_data()
    try:
        days="/skip" if ('/skip' if callback is not None else message.text)=="/skip" else parse_term(('/skip' if callback is not None else message.text),None,"days")
    except (ValueError,TypeError):
        await form_retry(message,state,"Введите целое число от 0 до 36500.",callback=callback)
        return
    await form_step(message,state,AdminEditKeyTerms.traffic,
        "Введите трафик в ГБ.\n0 — безлимит.",callback=callback,days=days)


@router.message(AdminEditKeyTerms.traffic)
async def admin_edit_key_terms_traffic(message: types.Message,state: FSMContext, *, callback=None):
    from manual_key_terms import parse_term,limit_label
    data=await state.get_data()
    try:
        traffic=parse_term(('/skip' if callback is not None else message.text),data["snapshot"]["traffic_gb"],"traffic")
    except (ValueError,TypeError):
        await form_retry(message,state,"Введите число от 0 до 1000000.",callback=callback)
        return
    await form_step(message,state,AdminEditKeyTerms.ip_limit,
        "Введите лимит IP.\n0 — без ограничений.",callback=callback,traffic_gb=traffic)


@router.message(AdminEditKeyTerms.ip_limit)
async def admin_edit_key_terms_ip(message: types.Message,state: FSMContext, *, callback=None):
    from admin_key_edit import prepare
    from manual_key_terms import parse_term,limit_label
    data=await state.get_data()
    try:
        ip=parse_term(('/skip' if callback is not None else message.text),data["snapshot"]["ip_limit"],"ip")
        plan=prepare(data["snapshot"],data["days"],data["traffic_gb"],ip)
    except (ValueError,TypeError):
        await form_retry(message,state,"Проверьте значения. Лимит трафика должен превышать уже использованный. Можно вернуться назад.",callback=callback)
        return
    expiry="Бессрочно" if plan["end"]=="" else display_date(plan["end"],with_time=True)
    await form_step(message,state,AdminEditKeyTerms.confirm,
        f"Подтвердите параметры ключа {escape(data['snapshot']['email'].removeprefix('user_'))}\n"
        f"Срок: {expiry}\nТрафик: {limit_label(plan['traffic_gb'],' ГБ')}\n"
        f"IP: {limit_label(plan['ip_limit'])}\n\nСсылка и идентификаторы сохраняются. Оплата не списывается.",
        callback=callback,ip_limit=ip,plan=plan)


@router.callback_query(F.data.startswith("admin_key_skip_"))
async def admin_key_skip(callback: types.CallbackQuery,state: FSMContext):
    fields=await state.get_data()
    current=await state.get_state()
    handler={
        AdminAddKey.days.state:admin_add_key_days,
        AdminAddKey.traffic.state:admin_add_key_traffic,
        AdminAddKey.ip_limit.state:admin_add_key_ip,
        AdminAddKey.device_limit.state:admin_add_key_devices,
        AdminEditKeyTerms.days.state:admin_edit_key_terms_days,
        AdminEditKeyTerms.traffic.state:admin_edit_key_terms_traffic,
        AdminEditKeyTerms.ip_limit.state:admin_edit_key_terms_ip,
    }.get(current)
    if (handler is None or not private_admin(callback,ADMIN_ID)
            or not callback_is_current(callback)
            or fields.get(FORM_SCREEN)!=getattr(callback.message,"message_id",None)
            or callback.data!=fields.get(SKIP_TOKEN)):
        await callback.answer("Кнопка устарела.",show_alert=True)
        return
    await handler(callback.message,state,callback=callback)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_key_apply_"))
async def admin_apply_key_operation(callback: types.CallbackQuery,state: FSMContext):
    current=await state.get_state()
    data=await state.get_data()
    if (current not in (AdminAddKey.confirm.state,AdminExtendKey.confirm.state,AdminEditKeyTerms.confirm.state)
            or not private_admin(callback,ADMIN_ID) or not callback_is_current(callback)
            or data.get(FORM_SCREEN)!=getattr(callback.message,"message_id",None)
            or callback.data!=data.get(CONFIRM_TOKEN)):
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    parent=parent_for(current,data)
    # One confirmation, one service attempt. Clear before any external mutation.
    await state.clear()
    await callback.answer()
    if current==AdminEditKeyTerms.confirm.state:
        from admin_key_edit import apply
        try:
            outcome=await asyncio.to_thread(apply,DB_PATH,data["plan"],XUIClient)
        except Exception as exc:
            logging.warning("Key parameter edit rejected: %s",type(exc).__name__)
            outcome="blocked"
        result_text={"done":"✅ Параметры ключа сохранены.",
                     "unchanged":"Параметры не изменились.",
                     "review":"⚠️ Результат требует сверки. Повтор и продление заблокированы.",
                     "blocked":"⚠️ Изменение не выполнено. Проверьте ключ и панель."}[outcome]
        result_text += "\nКлюч: " + escape(data["plan"]["snapshot"]["email"].removeprefix("user_"))
        await render_screen(callback.message,result_text,reply_markup=back_keyboard(parent))
        return
    days=data["days"]
    if current==AdminAddKey.confirm.state:
        user_id=data["user_id"]
        from web_key_issue import GrantConflict, issue, notify_recipient
        plan=(user_id,tuple(data["tariff"]),(days,data["traffic_gb"],data["ip_limit"],data["device_limit"]))
        try:
            if plan[1][0]!=data["tariff_id"]:
                raise GrantConflict("Tariff selection changed")
            result=await issue(DB_PATH,plan,vpn_service)
            if result.get("success"):
                date="Бессрочно" if days==0 else result["end_date"].strftime("%d.%m.%Y")
                result_text=f"✅ Ключ создан: {escape((result.get('email') or 'без имени').removeprefix('user_'))}\nПользователь: {user_id}\nТариф: {escape(plan[1][1])}\nДо: {date}\n\n{escape(result['link'])}"
                if not await notify_recipient(callback.bot,plan,result):
                    result_text+="\nНе удалось подтвердить доставку уведомления."
            else:
                result_text="Выдача не подтверждена. Проверьте ключи и журнал выдачи перед повтором."
        except GrantConflict:
            result_text="Пользователь или тариф изменились. Откройте форму заново."
        except Exception as exc:
            logging.warning("Manual key issuance requires review: %s",type(exc).__name__)
            result_text="Выдача не подтверждена. Проверьте ключи и журнал выдачи перед повтором."
    else:
        target=admin_renew_target(data["subscription_id"])
        if not target or tuple(data["target"])!=target:
            result_text="Ключ изменился. Откройте карточку заново."
        else:
            try:
                result=await vpn_service.extend_subscription(subscription_id=target[0],days_to_add=days,tariff_id=target[2])
                result_text=(f"✅ Ключ {escape(target[-1] or 'без имени')} продлён на {days} дн.\nНовая дата: {result['new_end_date'].strftime('%d.%m.%Y')}"
                    if result.get("success") else "Продление не подтверждено. Проверьте ключ и панель перед повтором.")
            except Exception as exc:
                logging.warning("Manual renewal requires review: %s",type(exc).__name__)
                result_text="Продление не подтверждено. Проверьте ключ и панель перед повтором."
    await render_screen(callback.message,result_text,reply_markup=back_keyboard(parent))


# ============================================================
# АДМИН: УДАЛЕНИЕ КЛЮЧА
# ============================================================

# One active, short-lived confirmation per admin; restart invalidates it.
_delete_confirmation = None

@router.callback_query(F.data.startswith("admin_delete_key_confirm_"))
async def admin_delete_key_confirm(callback: types.CallbackQuery):
    global _delete_confirmation
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальную карточку ключа",show_alert=True)
        return
    _delete_confirmation=None
    import secrets,time
    from admin_key_removal import preview, preview_error
    try:
        sid,owner=map(int,callback.data.removeprefix("admin_delete_key_confirm_").split("|"))
        if min(sid,owner)<=0:raise ValueError("Invalid identity")
        expected=await asyncio.to_thread(preview,DB_PATH,sid,owner)
    except Exception as exc:
        await callback.answer(preview_error(exc),show_alert=True)
        return
    token="admin_remove_apply_"+secrets.token_hex(16)
    _delete_confirmation=(token,sid,owner,expected,time.monotonic()+180)
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🗑️ Подтвердить удаление",callback_data=token)],
        [types.InlineKeyboardButton(text="⬅️ Отмена",callback_data=f"admin_key_detail_{sid}")]
    ])
    await render_screen(callback.message,
        f"Удалить ключ {escape(expected[0]['xui_email'].removeprefix('user_'))}?\n\nДоступ будет прекращён. Если клиент существует, он будет удалён из 3x-ui. Если его отсутствие подтверждено во всех настроенных панелях, будет закрыта только подписка в базе. История платежей сохранится. Возврат денег автоматически не выполняется. Не оплачивайте ранее выставленные счета на продление этого ключа.",
        reply_markup=kb)
    await callback.answer()

@router.callback_query(F.data.startswith("admin_remove_apply_"))
async def admin_remove_apply(callback: types.CallbackQuery):
    global _delete_confirmation
    import time
    from admin_key_removal import remove
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    data=_delete_confirmation
    if not data or data[0]!=callback.data or time.monotonic()>=data[4]:
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    _delete_confirmation=None
    _,sid,owner,expected,_=data
    await callback.answer("Проверяю и удаляю ключ")
    try:
        outcome=await asyncio.to_thread(remove,DB_PATH,sid,owner,expected,XUIClient)
    except Exception:
        outcome="blocked"
    message={"done":"✅ Ключ удалён. История платежей сохранена.",
             "absent":"✅ Клиент уже отсутствовал в 3x-ui. Подписка закрыта в базе бота. История платежей сохранена.",
             "review":"⚠️ Результат удаления требует сверки. Повторное удаление и продление заблокированы.",
             "held":"⚠️ Операция уже зарегистрирована. Требуется сверка.",
             "blocked":"⚠️ Удаление не подтверждено. Проверьте принадлежность ключа и незавершённые операции."}[outcome]
    message += "\nКлюч: " + escape(expected[0]["xui_email"].removeprefix("user_"))
    await render_screen(callback.message,message,reply_markup=back_keyboard(f"user_list_keys_{owner}"))

@router.callback_query(F.data.startswith("admin_delete_execute_"))
async def admin_delete_key_execute(callback: types.CallbackQuery):
    await callback.answer("Подтверждение устарело. Откройте карточку ключа.",show_alert=True)


from . import admin_servers as _servers  # Register before the fallback handler.

from . import admin_operations as _operations  # Register before the fallback handler.

# ============================================================
# ВОЗВРАТ В АДМИН-МЕНЮ
# ============================================================

@router.callback_query(F.data == "admin_back_to_menu")
async def admin_back_to_menu(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    await render_screen(callback.message,
        "⚙️ <b>Админ-панель</b>\n\nВыберите раздел для управления:",
        reply_markup=get_admin_keyboard(),
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "admin_section_keys")
@router.callback_query(F.data == "admin_section_service")
async def admin_group_menu(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню", show_alert=True)
        return
    sections = {
        "admin_section_keys": ("🔑 <b>Ключи и серверы</b>", [
            ("🔁 Синхронизация", "admin_sync_menu"),
            ("🖥️ Серверы", "admin_servers_menu"),
        ]),
        "admin_section_service": ("🔧 <b>Обслуживание</b>", [
            ("🔄 Проверить обновления", "admin_check_updates"),
            ("🗄️ Бэкап", "admin_backup_menu"),
            ("📊 Статистика", "admin_stats"),
        ]),
    }
    title, rows = sections[callback.data]
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=text, callback_data=data)] for text,data in rows
    ] + [[types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_back_to_menu")]])
    await render_screen(callback.message, title+"\n\nВыберите раздел:",
                        reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "admin_settings_menu")
async def admin_settings_menu(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="📦 Тарифы", callback_data="admin_tariffs")],
        [types.InlineKeyboardButton(text="💬 Тексты", callback_data="admin_texts")],
        [types.InlineKeyboardButton(text="⚡ Автоматизация", callback_data="admin_automation")],
        [types.InlineKeyboardButton(text="🧾 Налоги", callback_data="admin_tax")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_back_to_menu")]
    ])

    await render_screen(callback.message,
        "⚙️ <b>Настройки бота</b>\n\nВыберите раздел для управления:",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()


from . import admin_releases as _releases  # Register before the fallback handler.

from . import admin_sync as _sync  # Register before the fallback handler.

from admin_broadcast_flow import register as register_broadcast_flow
register_broadcast_flow(router, ADMIN_ID)

# Final navigation safety-net. Registered last to avoid shadowing real actions.
@router.callback_query()
async def unknown_callback_help(callback: types.CallbackQuery):
    await callback.answer(
        "Эта кнопка устарела. Откройте главное меню командой /menu.",
        show_alert=True,
    )


@router.message(F.text)
async def unknown_message_help(message: types.Message):
    from screen_navigation import technical_notice
    if message.text and message.text.startswith("/"):
        await technical_notice(message,"Неизвестная команда. Используйте /menu или /help.")
    else:
        await technical_notice(message,"Не поняла сообщение. Выберите нужный раздел на клавиатуре или отправьте /help.")


