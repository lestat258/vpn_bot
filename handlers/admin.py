"""
Административные хендлеры бота
"""
from runtime_config import BACKUP_DIR, DB_PATH
from date_display import display_date
from admin_user_list import load_users
from balance_ledger import admin_adjust, rubles, kopecks, MAX_KOPECKS
from admin_form_navigation import begin as form_begin, step as form_step, retry as form_retry, finish as form_finish
from admin_form_navigation import parent_for, back_keyboard, CONFIRM_TOKEN, callback_is_current, private_admin, FORM_SCREEN
from screen_navigation import render_screen, render_update_notice
from contextlib import closing
from html import escape
import math
from urllib.parse import urlsplit
from encryption import encrypt
from aiogram.exceptions import TelegramAPIError
import logging
import sqlite3
import json
import asyncio
from datetime import datetime, timedelta
from aiogram import Router, types, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.filters import Command

from database import get_setting, set_setting
from keyboards import (
    get_admin_keyboard,
    get_user_list_keyboard,
    get_user_action_keyboard,
    get_user_keys_admin_keyboard,
    get_key_detail_keyboard,
    get_confirmation_keyboard,
    get_back_keyboard,
    get_main_keyboard
)
from states import (
    AddTariff,
    AddServer,
    EditText,
    SendMessageToUser,
    AdminAddKey,
    AdminExtendKey,
    AdminEditKeyTerms,
    EditTariff,
    AdminDeposit,
    AdminWithdraw
)
from services import vpn_service
from utils import (
    generate_short_email,
    get_user_by_telegram_id,
    get_tariff_by_id,
    create_vpn_client,
    get_active_subscriptions
)
from xui_client import XUIClient
from server_manager import server_manager
from backup_manager import backup_manager  # Preserve legacy process timezone initialization.

router = Router()

ADMIN_ID = int(get_setting('admin_id') or 0)

# Временное хранилище для продления
extend_temp = {}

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

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT first_name, username, created_at, is_blocked, balance FROM users WHERE telegram_id = ?', (telegram_id,))
    user = c.fetchone()
    c.execute('SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ? AND is_active = 1', (telegram_id,))
    keys_count = c.fetchone()[0]
    conn.close()

    if not user:
        await callback.answer("❌ Пользователь не найден",show_alert=True)
        return

    first_name, username, created_at, is_blocked, balance = user

    text = (
        f"👤 <b>Карточка пользователя</b>\n\n"
        f"📛 Имя: {escape(first_name or 'Не указано')}\n"
        f"🆔 ID: {telegram_id}\n"
        f"📝 Username: @{escape(username or 'Нет')}\n"
        f"📅 Регистрация: {display_date(created_at, 'Неизвестно')}\n"
        f"🔑 Ключей: {keys_count}\n"
        f"💰 Баланс: {balance or 0:.2f} ₽\n"
        f"🚫 Статус: {'🔴 Заблокирован' if is_blocked else '🟢 Активен'}"
    )

    await render_screen(callback.message,
        text,
        reply_markup=get_user_action_keyboard(telegram_id, return_to=return_to),
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data.startswith("user_back_to_"))
async def admin_back_to_user_card(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    telegram_id = int(callback.data.replace("user_back_to_", ""))

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT first_name, username, created_at, is_blocked, balance FROM users WHERE telegram_id = ?', (telegram_id,))
    user = c.fetchone()
    c.execute('SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ? AND is_active = 1', (telegram_id,))
    keys_count = c.fetchone()[0]
    conn.close()

    if not user:
        await callback.answer("❌ Пользователь не найден",show_alert=True)
        return

    first_name, username, created_at, is_blocked, balance = user

    text = (
        f"👤 <b>Карточка пользователя</b>\n\n"
        f"📛 Имя: {escape(first_name or 'Не указано')}\n"
        f"🆔 ID: {telegram_id}\n"
        f"📝 Username: @{escape(username or 'Нет')}\n"
        f"📅 Регистрация: {display_date(created_at, 'Неизвестно')}\n"
        f"🔑 Ключей: {keys_count}\n"
        f"💰 Баланс: {balance or 0:.2f} ₽\n"
        f"🚫 Статус: {'🔴 Заблокирован' if is_blocked else '🟢 Активен'}"
    )

    await render_screen(callback.message,
        text,
        reply_markup=get_user_action_keyboard(telegram_id),
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data.startswith("user_list_keys_"))
async def admin_list_keys_for_user(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    telegram_id = int(callback.data.replace("user_list_keys_", ""))

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.id, t.name, s.end_date, s.is_active
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.telegram_id = ?
        ORDER BY s.end_date DESC
    ''', (telegram_id,))
    subs = c.fetchall()
    conn.close()

    buttons = []

    if not subs:
        await render_screen(callback.message,
            "🔑 <b>У пользователя нет ключей</b>",
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[
                [types.InlineKeyboardButton(text="➕ Добавить ключ", callback_data=f"user_add_key_{telegram_id}")],
                [types.InlineKeyboardButton(text="⬅️ Назад", callback_data=f"user_back_to_{telegram_id}")]
            ]),
            parse_mode="HTML"
        )
        await callback.answer()
        return

    for s in subs:
        sub_id, tariff_name, end_date, is_active = s
        status = "✅" if is_active else "❌"
        date_str = display_date(end_date, "∞")
        buttons.append([types.InlineKeyboardButton(
            text=f"{status} {tariff_name} (до {date_str})",
            callback_data=f"admin_key_detail_{sub_id}"
        )])

    buttons.append([types.InlineKeyboardButton(text="➕ Добавить ключ", callback_data=f"user_add_key_{telegram_id}")])
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад", callback_data=f"user_back_to_{telegram_id}")])

    await render_screen(callback.message,
        f"🔑 <b>Ключи пользователя</b>\n\nВыберите ключ для управления или добавьте новый:",
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode="HTML"
    )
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
               s.start_date, s.traffic_used_gb, s.telegram_id
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.id = ?
    ''', (sub_id,))
    sub = c.fetchone()
    conn.close()

    if not sub:
        await callback.answer("❌ Ключ не найден",show_alert=True)
        return

    sub_id, email, end_date, tariff_name, client_uid, start_date, traffic_used, user_id = sub
    term = (f"📅 Истекает: {display_date(end_date)}\n"
            f"⏳ Осталось: {(datetime.fromisoformat(end_date) - datetime.now()).days} дн.\n"
            if end_date else "📅 Срок действия: бессрочно\n")

    text = (
        f"🔑 <b>Карточка ключа</b>\n\n"
        f"📦 Тариф: {escape(tariff_name)}\n"
        f"📧 Email: <code>{escape(email or '')}</code>\n"
        f"📅 Создан: {display_date(start_date, 'Неизвестно')}\n"
        f"{term}"
        f"📊 Трафик: {traffic_used or 0:.2f} ГБ\n"
    )

    from admin_key_removal import status as removal_status
    removed=await asyncio.to_thread(removal_status,DB_PATH,sub_id)
    if removed:
        text+="\n"+("🗑️ Ключ удалён" if removed=="done" else "⚠️ Удаление требует сверки")
    extend = [[types.InlineKeyboardButton(text="🔄 Продлить", callback_data=f"admin_extend_key_{sub_id}")]] if end_date and not removed else []
    delete = [] if removed else [[types.InlineKeyboardButton(text="🗑️ Удалить ключ", callback_data=f"admin_delete_key_confirm_{sub_id}|{user_id}")]]
    edit = [] if removed else [[types.InlineKeyboardButton(text="✏️ Изменить параметры", callback_data=f"admin_edit_key_terms_{sub_id}|{user_id}")]]
    kb = types.InlineKeyboardMarkup(inline_keyboard=extend + edit + delete + [
        [types.InlineKeyboardButton(text="⬅️ Назад к ключам", callback_data=f"user_list_keys_{user_id}")]
    ])

    await render_screen(callback.message,
        text,
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

def admin_issue_tariff(tariff_id):
    from manual_key_terms import admin_tariff
    with closing(sqlite3.connect(DB_PATH)) as db:
        return admin_tariff(db, tariff_id)


def admin_issue_owner(user_id):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return bool(db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(user_id,)).fetchone())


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
        f"📦 Тариф: {tariff[1]}\n📅 Дней: {tariff[3]}\n\nВведите срок в днях (0 — бессрочно) или /skip для стандартного:",
        fields={"user_id":user_id,"tariff_id":tariff_id,"tariff":tariff})


@router.message(AdminAddKey.days)
async def admin_add_key_days(message: types.Message, state: FSMContext):
    from manual_key_terms import parse_term
    data=await state.get_data()
    tariff=admin_issue_tariff(data["tariff_id"])
    if not tariff or tuple(data["tariff"])!=tariff or not admin_issue_owner(data["user_id"]):
        await form_finish(message,state,"Пользователь или тариф изменились. Откройте форму заново.")
        return
    try:
        days=parse_term(message.text,tariff[3],"days")
    except (ValueError,TypeError):
        await form_retry(message,state,"❌ Введите целое число от 0 до 36500 или /skip.")
        return
    await form_step(message,state,AdminAddKey.traffic,
        f"Введите лимит трафика в ГБ.\n0 — без ограничений.\n/skip — значение тарифа ({tariff[4]} ГБ).",days=days)


@router.message(AdminAddKey.traffic)
async def admin_add_key_traffic(message: types.Message, state: FSMContext):
    from manual_key_terms import parse_term
    data=await state.get_data()
    tariff=admin_issue_tariff(data["tariff_id"])
    if not tariff or tuple(data["tariff"])!=tariff or not admin_issue_owner(data["user_id"]):
        await form_finish(message,state,"Пользователь или тариф изменились. Откройте форму заново.")
        return
    try:
        traffic_gb=parse_term(message.text,tariff[4],"traffic")
    except (ValueError,TypeError):
        await form_retry(message,state,"❌ Введите число от 0 до 1000000 или /skip.")
        return
    await form_step(message,state,AdminAddKey.ip_limit,
        f"Введите лимит IP.\n0 — без ограничений.\n/skip — значение тарифа ({tariff[5]}).",traffic_gb=traffic_gb)


@router.message(AdminAddKey.ip_limit)
async def admin_add_key_ip(message: types.Message, state: FSMContext):
    from manual_key_terms import parse_term, validate_terms, limit_label
    data=await state.get_data()
    tariff=admin_issue_tariff(data["tariff_id"])
    if not tariff or tuple(data["tariff"])!=tariff or not admin_issue_owner(data["user_id"]):
        await form_finish(message,state,"Пользователь или тариф изменились. Откройте форму заново.")
        return
    try:
        ip_limit=parse_term(message.text,tariff[5],"ip")
        days, traffic_gb, ip_limit=validate_terms(data["days"],data["traffic_gb"],ip_limit)
    except (ValueError,TypeError):
        await form_retry(message,state,"❌ Введите целое число от 0 до 100000 или /skip.")
        return
    duration="Бессрочно" if days==0 else f"{days} дн."
    await form_step(message,state,AdminAddKey.confirm,
        f"Подтвердите выдачу нового ключа\n\nПользователь: {data['user_id']}\n"
        f"Тариф: {tariff[1]}\nСрок: {duration}\nТрафик: {limit_label(traffic_gb,' ГБ')}\n"
        f"Лимит IP: {limit_label(ip_limit)}\n\nОплата не списывается.",ip_limit=ip_limit)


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
        f"💬 Отправка сообщения пользователю\n\n👤 Пользователь: {user_name}\n"
        f"🆔 ID: {telegram_id}\n\nВведите текст сообщения (поддерживается HTML). "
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
        f"{label} баланса\n\nПользователь: {owner}\nТекущий баланс: {rubles(balance):.2f} ₽\n\n"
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

    telegram_id = int(callback.data.replace("user_block_", ""))

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT is_blocked FROM users WHERE telegram_id = ?', (telegram_id,))
    user = c.fetchone()

    if not user:
        await callback.answer("❌ Пользователь не найден")
        return

    new_status = 0 if user[0] else 1
    c.execute('UPDATE users SET is_blocked = ? WHERE telegram_id = ?', (new_status, telegram_id))
    conn.commit()
    conn.close()

    status_text = "заблокирован" if new_status else "разблокирован"
    await callback.answer(f"✅ Пользователь {status_text}", show_alert=True)

    await admin_back_to_user_card(callback)

# ============================================================
# АДМИН: ТАРИФЫ
# ============================================================

@router.callback_query(F.data == "admin_tariffs")
async def admin_tariffs(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        tariffs = conn.execute('SELECT id, name, price_rub, duration_days, traffic_gb, ip_limit, is_active FROM tariffs').fetchall()
    text = "📦 <b>Тарифы:</b>\n\n"
    for t in tariffs:
        status = "✅" if t[6] else "❌"
        tr = f"{t[4]:.0f} ГБ" if t[4] else "∞"
        text += f"{status} <b>{escape(t[1])}</b> — {t[2]:.2f}₽ / {t[3]}дн / {tr} / IP:{t[5]}\n"
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="➕ Добавить тариф", callback_data="admin_add_tariff")],
        [types.InlineKeyboardButton(text="✏️ Редактировать тариф", callback_data="admin_edit_tariff")],
        [types.InlineKeyboardButton(text="🗑️ Удалить тариф", callback_data="admin_delete_tariff")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_settings_menu")]
    ])
    await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML")
    await callback.answer()


def tariff_number(text, *, integer=False, minimum=0):
    value = int(text) if integer else float(text)
    if not math.isfinite(value) or value < minimum:
        raise ValueError("Invalid tariff value")
    return value


@router.callback_query(F.data == "admin_add_tariff")
async def admin_add_tariff_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,AddTariff.name,"Название тарифа:")


@router.message(AddTariff.name)
async def tariff_name(message: types.Message, state: FSMContext):
    await form_step(message,state,AddTariff.price,"Цена (₽):",name=message.text.strip())


@router.message(AddTariff.price)
async def tariff_price(message: types.Message, state: FSMContext):
    try:
        price=tariff_number(message.text)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное число.")
        return
    await form_step(message,state,AddTariff.days,"Дней:",price=price)


@router.message(AddTariff.days)
async def tariff_days(message: types.Message, state: FSMContext):
    try:
        days=tariff_number(message.text,integer=True,minimum=1)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите целое число больше нуля.")
        return
    await form_step(message,state,AddTariff.traffic,"Трафик (ГБ, 0=∞):",days=days)


@router.message(AddTariff.traffic)
async def tariff_traffic(message: types.Message, state: FSMContext):
    try:
        traffic=tariff_number(message.text)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное число.")
        return
    await form_step(message,state,AddTariff.ip_limit,"Лимит IP:",traffic=traffic)


@router.message(AddTariff.ip_limit)
async def tariff_ip(message: types.Message, state: FSMContext):
    try:
        ip_limit=tariff_number(message.text,integer=True)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите неотрицательное целое число.")
        return
    data=await state.get_data()
    try:
        with closing(sqlite3.connect(DB_PATH)) as conn,conn:
            conn.execute('INSERT INTO tariffs (name, price_rub, duration_days, traffic_gb, ip_limit) VALUES (?,?,?,?,?)',
                (data['name'],data['price'],data['days'],data['traffic'],ip_limit))
    except (sqlite3.Error,OverflowError):
        logging.exception("Admin tariff insert failed")
        await form_finish(message,state,"Не удалось подтвердить создание тарифа. Проверьте список перед повтором.")
        return
    await form_finish(message,state,f"✅ Тариф «{data['name']}» создан!")


@router.callback_query(F.data == "admin_edit_tariff")
async def admin_edit_tariff_select(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        tariffs=conn.execute('SELECT id, name, price_rub, duration_days, is_active FROM tariffs').fetchall()
    if not tariffs:
        await callback.answer("Нет тарифов для редактирования",show_alert=True)
        return
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=f"{'✅' if t[4] else '❌'} {t[1]} — {t[2]}₽ / {t[3]} дн.",
            callback_data=f"admin_edit_tariff_select_{t[0]}")] for t in tariffs
    ]+[[types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_tariffs")]])
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,EditTariff.tariff_id,"✏️ Выберите тариф для редактирования:",keyboard=kb)


@router.callback_query(F.data.startswith("admin_edit_tariff_select_"))
async def admin_edit_tariff_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    try:
        tariff_id=int(callback.data.removeprefix("admin_edit_tariff_select_"))
    except ValueError:
        await callback.answer("Некорректный тариф",show_alert=True)
        return
    with closing(sqlite3.connect(DB_PATH)) as conn:
        tariff=conn.execute('SELECT id, name, price_rub, duration_days, traffic_gb, ip_limit, is_active FROM tariffs WHERE id=?',
                            (tariff_id,)).fetchone()
    if not tariff:
        await callback.answer("Тариф не найден. Вернитесь назад.",show_alert=True)
        return
    text=(f"✏️ Редактирование тарифа\n\n"
          f"📛 Название: {tariff[1]}\n"
          f"💰 Цена: {tariff[2]} ₽\n"
          f"📅 Дней: {tariff[3]}\n"
          f"📊 Трафик: {tariff[4] or '∞'} ГБ\n"
          f"📱 IP: {tariff[5]}\n"
          f"📊 Статус: {'✅ Активен' if tariff[6] else '❌ Неактивен'}\n\n"
          "Введите новое название или /skip для пропуска:")
    await form_begin(callback,state,EditTariff.name,text,fields={"tariff_id":tariff_id,"tariff":tariff})


async def edit_tariff_field(message,state,target,prompt,field,index,*,integer=False,minimum=0):
    data=await state.get_data()
    try:
        value=data['tariff'][index] if message.text=="/skip" else tariff_number(message.text,integer=integer,minimum=minimum)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите допустимое число или /skip.")
        return
    await form_step(message,state,target,prompt,**{field:value})


@router.message(EditTariff.name)
async def edit_tariff_name(message: types.Message, state: FSMContext):
    data=await state.get_data()
    name=data['tariff'][1] if message.text=="/skip" else message.text.strip()
    await form_step(message,state,EditTariff.price,"💰 Введите новую цену (или /skip):",name=name)


@router.message(EditTariff.price)
async def edit_tariff_price(message: types.Message, state: FSMContext):
    await edit_tariff_field(message,state,EditTariff.days,"📅 Введите новое количество дней (или /skip):",
        "price",2)


@router.message(EditTariff.days)
async def edit_tariff_days(message: types.Message, state: FSMContext):
    await edit_tariff_field(message,state,EditTariff.traffic,"📊 Введите новый трафик (ГБ, 0 = ∞) (или /skip):",
        "days",3,integer=True,minimum=1)


@router.message(EditTariff.traffic)
async def edit_tariff_traffic(message: types.Message, state: FSMContext):
    await edit_tariff_field(message,state,EditTariff.ip_limit,"📱 Введите новый лимит IP (или /skip):",
        "traffic",4)


@router.message(EditTariff.ip_limit)
async def edit_tariff_ip_limit(message: types.Message, state: FSMContext):
    data=await state.get_data()
    old=data['tariff']
    try:
        ip_limit=old[5] if message.text=="/skip" else tariff_number(message.text,integer=True)
    except (ValueError,TypeError,OverflowError):
        await form_retry(message,state,"❌ Введите допустимое целое число или /skip.")
        return
    name,price,days,traffic=(data.get(k,old[i]) for k,i in (("name",1),("price",2),("days",3),("traffic",4)))
    try:
        with closing(sqlite3.connect(DB_PATH)) as conn,conn:
            # Do not overwrite a concurrent web-admin change or active status.
            changed=conn.execute("""UPDATE tariffs SET name=?, price_rub=?, duration_days=?, traffic_gb=?, ip_limit=?
                WHERE id=? AND name IS ? AND price_rub IS ? AND duration_days IS ? AND traffic_gb IS ?
                AND ip_limit IS ? AND is_active IS ?""",
                (name,price,days,traffic,ip_limit,*old)).rowcount
    except (sqlite3.Error,OverflowError):
        logging.exception("Admin tariff update failed")
        await form_finish(message,state,"Не удалось подтвердить обновление тарифа. Проверьте список.")
        return
    if changed!=1:
        await form_finish(message,state,"Тариф изменён или удалён в другом сеансе. Откройте его заново.")
        return
    await form_finish(message,state,
        f"✅ Тариф обновлён!\n\n📛 Название: {name}\n💰 Цена: {price} ₽\n"
        f"📅 Дней: {days}\n📊 Трафик: {traffic or '∞'} ГБ\n📱 IP: {ip_limit}")


@router.callback_query(F.data == "admin_delete_tariff")
async def admin_delete_tariff_start(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, name, price_rub, duration_days, is_active FROM tariffs')
    tariffs = c.fetchall()
    conn.close()

    if not tariffs:
        await callback.answer("📭 Нет тарифов для удаления",show_alert=True)
        return

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(
            text=f"🗑️ {'✅' if t[4] else '❌'} {t[1]} — {t[2]}₽ / {t[3]} дн.",
            callback_data=f"admin_delete_tariff_confirm_{t[0]}"
        )] for t in tariffs
    ] + [[types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_tariffs")]])

    await render_screen(callback.message,
        "🗑 <b>Выберите тариф для удаления:</b>",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data.startswith("admin_delete_tariff_confirm_"))
async def admin_delete_tariff_confirm(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    tariff_id = int(callback.data.replace("admin_delete_tariff_confirm_", ""))

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, name FROM tariffs WHERE id = ?', (tariff_id,))
    tariff = c.fetchone()
    conn.close()

    if not tariff:
        await callback.answer("❌ Тариф не найден",show_alert=True)
        return

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"admin_delete_tariff_execute_{tariff_id}")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_tariffs")]
    ])

    await render_screen(callback.message,
        f"⚠️ <b>Удаление тарифа</b>\n\n"
        f"📦 Тариф: {tariff[1]}\n\n"
        f"<b>ВНИМАНИЕ!</b> Удаление тарифа не удалит существующие подписки.\n\n"
        f"Вы уверены?",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data.startswith("admin_delete_tariff_execute_"))
async def admin_delete_tariff_execute(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    tariff_id = int(callback.data.replace("admin_delete_tariff_execute_", ""))

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('DELETE FROM tariffs WHERE id = ?', (tariff_id,))
    conn.commit()
    conn.close()

    await callback.answer("✅ Тариф удалён", show_alert=True)
    await admin_tariffs(callback)

# ============================================================
# АДМИН: ПРОДЛЕНИЕ КЛЮЧА (ИСПРАВЛЕНО: ИСПОЛЬЗУЕТ vpn_service)
# ============================================================

def admin_renew_target(sub_id):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return db.execute("""SELECT s.id,s.telegram_id,s.tariff_id,s.end_date,s.server_id,s.xui_client_uid,s.xui_subid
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
        f"📅 Продление ключа №{sub_id}\nПользователь: {target[1]}\nСрок до: {display_date(target[3])}\n\n"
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
        f"Подтвердите продление ключа №{target[0]}\n\nПользователь: {target[1]}\n"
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
    current="Бессрочно" if snapshot["end"]=="" else display_date(snapshot["end"],with_time=True)
    await form_begin(callback,state,AdminEditKeyTerms.days,
        f"✏️ Ключ №{sid}\nТекущий срок: {current}\n\nВведите срок в днях с текущего дня.\n"
        "0 — бессрочно; /skip — сохранить прежнюю дату.",
        fields={"subscription_id":sid,"snapshot":snapshot})


@router.message(AdminEditKeyTerms.days)
async def admin_edit_key_terms_days(message: types.Message,state: FSMContext):
    from manual_key_terms import parse_term,limit_label
    data=await state.get_data()
    try:
        days="/skip" if message.text=="/skip" else parse_term(message.text,None,"days")
    except (ValueError,TypeError):
        await form_retry(message,state,"Введите целое число от 0 до 36500 или /skip.")
        return
    await form_step(message,state,AdminEditKeyTerms.traffic,
        f"Текущий лимит: {limit_label(data['snapshot']['traffic_gb'],' ГБ')}\n"
        "Введите трафик в ГБ.\n0 — безлимит; /skip — сохранить.",days=days)


@router.message(AdminEditKeyTerms.traffic)
async def admin_edit_key_terms_traffic(message: types.Message,state: FSMContext):
    from manual_key_terms import parse_term,limit_label
    data=await state.get_data()
    try:
        traffic=parse_term(message.text,data["snapshot"]["traffic_gb"],"traffic")
    except (ValueError,TypeError):
        await form_retry(message,state,"Введите число от 0 до 1000000 или /skip.")
        return
    await form_step(message,state,AdminEditKeyTerms.ip_limit,
        f"Текущий лимит IP: {limit_label(data['snapshot']['ip_limit'])}\n"
        "Введите лимит IP.\n0 — без ограничений; /skip — сохранить.",traffic_gb=traffic)


@router.message(AdminEditKeyTerms.ip_limit)
async def admin_edit_key_terms_ip(message: types.Message,state: FSMContext):
    from admin_key_edit import prepare
    from manual_key_terms import parse_term,limit_label
    data=await state.get_data()
    try:
        ip=parse_term(message.text,data["snapshot"]["ip_limit"],"ip")
        plan=prepare(data["snapshot"],data["days"],data["traffic_gb"],ip)
    except (ValueError,TypeError):
        await form_retry(message,state,"Проверьте значения. Лимит трафика должен превышать уже использованный. Можно вернуться назад.")
        return
    expiry="Бессрочно" if plan["end"]=="" else display_date(plan["end"],with_time=True)
    await form_step(message,state,AdminEditKeyTerms.confirm,
        f"Подтвердите параметры ключа №{data['subscription_id']}\n"
        f"Срок: {expiry}\nТрафик: {limit_label(plan['traffic_gb'],' ГБ')}\n"
        f"IP: {limit_label(plan['ip_limit'])}\n\nСсылка и идентификаторы сохраняются. Оплата не списывается.",
        ip_limit=ip,plan=plan)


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
        await render_screen(callback.message,result_text,reply_markup=back_keyboard(parent))
        return
    days=data["days"]
    if current==AdminAddKey.confirm.state:
        user_id=data["user_id"]
        tariff=admin_issue_tariff(data["tariff_id"])
        if not tariff or tuple(data["tariff"])!=tariff or not admin_issue_owner(user_id):
            result_text="Пользователь или тариф изменились. Откройте форму заново."
        else:
            try:
                from manual_key_terms import validate_terms
                days,traffic_gb,ip_limit=validate_terms(days,data["traffic_gb"],data["ip_limit"])
                result=await vpn_service.create_subscription(telegram_id=user_id,tariff_id=tariff[0],days=days,
                    traffic_gb=traffic_gb,ip_limit=ip_limit,allow_additional_key=True,manual_issue=True)
                if result.get("success"):
                    date="Бессрочно" if days==0 else result["end_date"].strftime("%d.%m.%Y")
                    result_text=f"✅ Ключ создан!\nПользователь: {user_id}\nТариф: {tariff[1]}\nДо: {date}\n\n{result['link']}"
                    try:
                        await callback.bot.send_message(chat_id=user_id,
                            text=f"🎉 <b>Администратор выдал вам ключ!</b>\n\n📦 Тариф: {escape(tariff[1])}\n"
                                 f"📅 Действует до: {date}\n\n<code>{escape(result['link'])}</code>",
                            parse_mode="HTML",reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                                 types.InlineKeyboardButton(text="📥 Установить ключ",callback_data=f"notice_install_key_{result['subscription_id']}" if type(result.get("subscription_id")) is int and result["subscription_id"]>0 else "paid_key_guide")]]))
                    except Exception:
                        result_text+="\nНе удалось подтвердить доставку уведомления."
                else:
                    result_text="Выдача не подтверждена. Проверьте ключи и журнал выдачи перед повтором."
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
                result_text=(f"✅ Ключ продлён на {days} дн.\nНовая дата: {result['new_end_date'].strftime('%d.%m.%Y')}"
                    if result.get("success") else "Продление не подтверждено. Проверьте ключ и панель перед повтором.")
            except Exception as exc:
                logging.warning("Manual renewal requires review: %s",type(exc).__name__)
                result_text="Продление не подтверждено. Проверьте ключ и панель перед повтором."
    await render_screen(callback.message,result_text,reply_markup=back_keyboard(parent))


async def admin_list_keys_for_user_prepared(message, user_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.id, t.name, s.end_date, s.is_active
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.telegram_id = ?
        ORDER BY s.end_date DESC
    ''', (user_id,))
    subs = c.fetchall()
    conn.close()

    if not subs:
        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="➕ Добавить ключ", callback_data=f"user_add_key_{user_id}")],
            [types.InlineKeyboardButton(text="⬅️ Назад", callback_data=f"user_back_to_{user_id}")]
        ])
        await message.answer(
            "🔑 <b>У пользователя нет ключей</b>",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return

    await message.answer(
        f"🔑 <b>Ключи пользователя</b>\n\nВыберите ключ для управления:",
        reply_markup=get_user_keys_admin_keyboard(user_id),
        parse_mode="HTML"
    )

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
    from admin_key_removal import preview
    try:
        sid,owner=map(int,callback.data.removeprefix("admin_delete_key_confirm_").split("|"))
        if min(sid,owner)<=0:raise ValueError("Invalid identity")
        expected=await asyncio.to_thread(preview,DB_PATH,sid,owner)
    except Exception:
        await callback.answer("Принадлежность ключа не подтверждена или есть незавершённые операции. Удаление недоступно.",show_alert=True)
        return
    token="admin_remove_apply_"+secrets.token_hex(16)
    _delete_confirmation=(token,sid,owner,expected,time.monotonic()+180)
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🗑️ Подтвердить удаление",callback_data=token)],
        [types.InlineKeyboardButton(text="⬅️ Отмена",callback_data=f"admin_key_detail_{sid}")]
    ])
    await render_screen(callback.message,
        f"Удалить ключ №{sid}?\n\nДоступ будет прекращён. Если клиент существует, он будет удалён из 3x-ui. Если его отсутствие подтверждено во всех настроенных панелях, будет закрыта только подписка в базе. История платежей сохранится. Возврат денег автоматически не выполняется.",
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
    await render_screen(callback.message,message,reply_markup=back_keyboard(f"user_list_keys_{owner}"))

@router.callback_query(F.data.startswith("admin_delete_execute_"))
async def admin_delete_key_execute(callback: types.CallbackQuery):
    await callback.answer("Подтверждение устарело. Откройте карточку ключа.",show_alert=True)


# ============================================================
# АДМИН: СЕРВЕРЫ
# ============================================================

@router.callback_query(F.data == "admin_servers_menu")
async def admin_servers_menu(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    from server_telemetry import snapshot
    servers=await asyncio.to_thread(snapshot,DB_PATH)
    lines=["<b>Серверы и VPN-ноды</b>"]
    buttons=[]
    for panel in servers:
        lines.append(f"\n<b>{escape(panel['name'])}</b>")
        for card in panel["cards"]:
            name=escape(card["name"])
            lines.append(f"{name}: {card['state']}")
        buttons.append([types.InlineKeyboardButton(text=panel["name"][:64],callback_data=f"server_detail_{panel['id']}")])
    if not servers:
        lines.append("Серверы не добавлены")
    buttons.extend([[types.InlineKeyboardButton(text="Обновить",callback_data="servers_refresh")],
                    [types.InlineKeyboardButton(text="Добавить сервер",callback_data="admin_add_server")],
                    [types.InlineKeyboardButton(text="Назад",callback_data="admin_section_keys")]])
    await render_screen(callback.message,"\n".join(lines),reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "servers_refresh")
async def servers_refresh(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    from server_telemetry import refresh
    await callback.answer("Обновляю данные")
    try:
        await refresh(DB_PATH)
    except Exception as exc:
        logging.warning("Telemetry refresh unavailable: %s",type(exc).__name__)
    await admin_servers_menu(callback)


async def render_server_metrics(callback,server_id):
    from server_telemetry import snapshot,time_label,metric_label,traffic_label,meter
    rows=await asyncio.to_thread(snapshot,DB_PATH,server_id)
    if not rows:
        await callback.answer("Сервер не найден",show_alert=True)
        return
    panel=rows[0]
    lines=[f"<b>{escape(panel['name'])}</b>"]
    for card in panel["cards"]:
        lines.append("")
        if card["name"]!=panel["name"] or card["id"]!=0:
            lines.append(f"<b>{escape(card['name'])}</b> · {card['role']}")
        lines.append(card["state"])
        if card.get("reason"):
            lines.append(escape(card["reason"]))
        lines.extend(["","<b>Нагрузка</b>",
            f"CPU: {meter(card['cpu'])}",
            f"RAM: {meter(card['memory'])}",
            f"Диск: {meter(card['disk'])}",
            "","<b>Клиенты</b>",
            f"Онлайн: {metric_label(card['online'])}",
            f"Зарегистрировано: {metric_label(card['registered'])}",
            "","<b>Трафик</b>",
            f"↑ {traffic_label(card['up'])}    ↓ {traffic_label(card['down'])}"])
    if not panel["nodes_known"]:
        lines.append("\nСписок нод не подтверждён.")
    elif len(panel["cards"])==1:
        lines.append("\nПодключённых нод нет.")
    lines.append("\nПроверено: "+time_label(panel["checked_at"]))
    lines.append("Трафик — с последнего сброса. Онлайн — по данным 3X-UI.")
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Проверить",callback_data=f"server_check_{server_id}")],
        [types.InlineKeyboardButton(text="Удалить сервер",callback_data=f"server_delete_{server_id}")],
        [types.InlineKeyboardButton(text="Назад к списку",callback_data="admin_servers_menu")]])
    await render_screen(callback.message,"\n".join(lines),reply_markup=kb,parse_mode="HTML")


@router.callback_query(F.data.startswith("server_detail_"))
async def server_detail(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    server_id=int(callback.data.removeprefix("server_detail_"))
    await render_server_metrics(callback,server_id)
    await callback.answer()


@router.callback_query(F.data.startswith("server_check_"))
async def server_check(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ запрещён")
        return
    from server_telemetry import refresh
    server_id=int(callback.data.removeprefix("server_check_"))
    await callback.answer("Проверяю сервер")
    try:
        await refresh(DB_PATH,server_id)
    except Exception as exc:
        logging.warning("Server check unavailable: %s",type(exc).__name__)
    await render_server_metrics(callback,server_id)


@router.callback_query(F.data.startswith("server_delete_"))
async def server_delete_handler(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    data = callback.data

    if data.startswith("server_delete_execute_"):
        server_id = int(data.replace("server_delete_execute_", ""))

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('SELECT name FROM servers WHERE id = ?', (server_id,))
        server = c.fetchone()
        server_name = server[0] if server else "Сервер"

        c.execute('DELETE FROM servers WHERE id = ?', (server_id,))
        conn.commit()
        conn.close()

        await callback.answer(f"✅ Сервер «{server_name}» удалён", show_alert=True)
        await admin_servers_menu(callback)
        return

    if data.startswith("server_delete_"):
        server_id = int(data.replace("server_delete_", ""))

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('SELECT name FROM servers WHERE id = ?', (server_id,))
        server = c.fetchone()
        conn.close()

        if not server:
            await callback.answer("❌ Сервер не найден", show_alert=True)
            await admin_servers_menu(callback)
            return

        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"server_delete_execute_{server_id}")],
            [types.InlineKeyboardButton(text="❌ Отмена", callback_data=f"server_detail_{server_id}")]
        ])

        await render_screen(callback.message,
            f"⚠️ <b>Удаление сервера</b>\n\n"
            f"Сервер: <b>{server[0]}</b>\n\n"
            f"<b>ВНИМАНИЕ!</b> Это действие удалит сервер из базы данных.\n\n"
            f"Вы уверены?",
            reply_markup=kb,
            parse_mode="HTML"
        )
        await callback.answer()
        return

@router.callback_query(F.data == "admin_add_server")
async def admin_add_server_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,AddServer.name,"Название сервера:")


@router.message(AddServer.name)
async def server_name(message: types.Message, state: FSMContext):
    name=message.text.strip()
    if len(name)>100:
        await form_retry(message,state,"❌ Название должно быть не длиннее 100 символов.")
        return
    await form_step(message,state,AddServer.url,"URL панели (https:// или http://):",name=name)


def panel_url(value):
    value=value.strip()
    parsed=urlsplit(value)
    if (len(value)>2048 or any(c.isspace() for c in value)
            or parsed.scheme not in ("http","https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or parsed.port==0):
        raise ValueError("Invalid panel URL")
    return value.rstrip("/")


@router.message(AddServer.url)
async def server_url(message: types.Message, state: FSMContext):
    try:
        url=panel_url(message.text)
    except ValueError:
        await form_retry(message,state,"❌ Введите адрес панели без логина, пароля, параметров и фрагмента.")
        return
    await form_step(message,state,AddServer.token,
        "API Token (будет зашифрован в базе; бот попробует удалить сообщение с токеном):",url=url)


@router.message(AddServer.token)
async def server_token(message: types.Message, state: FSMContext):
    data=await state.get_data()
    token=message.text.strip()
    removed=True
    try:
        await message.delete()
    except TelegramAPIError:
        removed=False
    notice="" if removed else "\nУдалите сообщение с токеном вручную."
    if not token or len(token)>4096 or any(c.isspace() for c in token):
        await form_retry(message,state,"❌ Некорректный токен."+notice)
        return
    try:
        encoded=encrypt(token)
        with closing(sqlite3.connect(DB_PATH)) as conn,conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM servers WHERE rtrim(url,'/')=?",(data["url"],)).fetchone():
                result="Сервер с таким URL уже есть. Новый сервер не добавлен."
            else:
                conn.execute("INSERT INTO servers(name,url,api_token,is_active,status) VALUES(?,?,?,?,?)",
                    (data["name"],data["url"],encoded,1,"pending"))
                result=f"✅ Сервер «{data['name']}» добавлен. Проверка соединения ещё не выполнена."
    except Exception as exc:
        logging.warning("Admin server insert requires review: %s",type(exc).__name__)
        result="Не удалось подтвердить добавление сервера. Проверьте список перед повтором."
    await form_finish(message,state,result+notice)


# ============================================================
# АДМИН: СТАТИСТИКА
# ============================================================

@router.callback_query(F.data == "admin_stats")
async def admin_stats(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT COUNT(*) FROM users')
    users = c.fetchone()[0]
    c.execute('SELECT COUNT(*), SUM(amount_rub) FROM payments WHERE status="paid"')
    paid = c.fetchone()
    c.execute('SELECT COUNT(*) FROM subscriptions WHERE is_active=1')
    subs = c.fetchone()[0]
    conn.close()

    text = f"📊 <b>Статистика:</b>\n\n👤 Пользователей: {users}\n✅ Подписок: {subs}\n💰 Платежей: {paid[0] or 0} на {paid[1] or 0:.0f}₽"
    kb = get_back_keyboard("admin_section_service")

    await render_screen(callback.message,text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

# ============================================================
# АДМИН: ТЕКСТЫ
# ============================================================

ADMIN_TEXT_FIELDS = {
    'text_welcome': '🎉 Приветственное',
    'text_install_vpn': '📥 Установить VPN',
    'text_android_instruction': '🤖 Android инструкция',
    'text_ios_instruction': '🍎 iOS инструкция',
    'text_windows_instruction': '💻 Windows инструкция',
    'text_macos_instruction': '🍎 macOS инструкция',
    'text_faq': '❓ Вопросы (FAQ)'
}


@router.callback_query(F.data == "admin_texts")
async def admin_texts(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    from bot_icons import template_preview,clean_label
    buttons=[]
    for key,label in ADMIN_TEXT_FIELDS.items():
        short=template_preview(get_setting(key) or "")
        buttons.append([types.InlineKeyboardButton(text=f"✏️ {clean_label(label)}: {short}",callback_data=f"edittext_{key}")])
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_settings_menu")])
    await render_screen(callback.message,"💬 <b>Редактирование текстов</b>\nВыберите поле:",
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("edittext_"))
async def edit_text_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return
    field=callback.data.removeprefix("edittext_")
    if field not in ADMIN_TEXT_FIELDS:
        await callback.answer("Недопустимое поле",show_alert=True)
        return
    current=get_setting(field) or '(пусто)'
    preview=current[:2500]+("…" if len(current)>2500 else "")
    extend_temp.pop(callback.from_user.id,None)
    await form_begin(callback,state,EditText.waiting,
        f"✏️ {ADMIN_TEXT_FIELDS[field]}\n\nТекущий текст:\n{preview}\n\nОтправьте новый текст полностью. Поддерживается HTML.",
        fields={"field":field})


@router.message(EditText.waiting)
async def edit_text_save(message: types.Message, state: FSMContext):
    data=await state.get_data()
    field=data.get('field')
    if field not in ADMIN_TEXT_FIELDS:
        await form_finish(message,state,"Недопустимое поле. Изменения не сохранены.")
        return
    try:
        set_setting(field,message.text)
    except Exception:
        logging.exception("Admin text update failed")
        await form_finish(message,state,"Не удалось подтвердить сохранение текста. Проверьте текущее значение.")
        return
    await form_finish(message,state,f"✅ {ADMIN_TEXT_FIELDS[field]}: текст обновлён!")


# ============================================================
# АДМИН: АВТОМАТИЗАЦИЯ
# ============================================================

@router.callback_query(F.data == "admin_automation")
async def admin_automation_menu(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT value FROM settings WHERE key = 'auto_renew_enabled'")
    auto_renew = c.fetchone()
    conn.close()

    status = "✅ Включено" if auto_renew and auto_renew[0] == 'true' else "❌ Выключено"

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🔄 Автопродление", callback_data="toggle_auto_renew")],
        [types.InlineKeyboardButton(text="📊 Статус авто-уведомлений", callback_data="auto_notify_status")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_settings_menu")]
    ])

    await render_screen(callback.message,
        f"⚙️ <b>Настройки автоматизации</b>\n\n"
        f"📌 Автопродление: {status}\n"
        f"📌 Авто-уведомления: Активны\n\n"
        f"Выберите действие:",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "toggle_auto_renew")
async def toggle_auto_renew(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT value FROM settings WHERE key = 'auto_renew_enabled'")
    current = c.fetchone()

    new_value = 'false' if current and current[0] == 'true' else 'true'
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('auto_renew_enabled', ?)", (new_value,))
    conn.commit()
    conn.close()

    status = "✅ Включено" if new_value == 'true' else "❌ Выключено"

    kb = get_back_keyboard("admin_automation")

    await render_screen(callback.message,
        f"🔄 Автопродление: {status}",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "auto_notify_status")
async def auto_notify_status(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID):
        await callback.answer("⛔ Доступ запрещён", show_alert=True)
        return
    from expiry_reminders import status, KINDS
    counts, heartbeat = await asyncio.to_thread(status, DB_PATH)
    labels = {2:"За 2 дня",1:"За 1 день",0:"В день окончания"}
    lines = ["📊 Статистика уведомлений", ""]
    lines.extend(f"{labels[days]}: {counts.get(kind, 0)}" for days, kind in KINDS.items())
    lines.extend([f"Не подтверждены: {counts.get('unconfirmed', 0)}", "",
                  f"Последняя проверка: {heartbeat or 'нет данных'}"])
    await render_screen(callback.message, "\n".join(lines), reply_markup=get_back_keyboard("admin_automation"))
    await callback.answer()

# ============================================================
# АДМИН: НАЛОГИ
# ============================================================

@router.callback_query(F.data == "admin_tax")
async def admin_tax_menu(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    tax_enabled = get_setting('tax_enabled') == 'true'
    tax_inn = get_setting('tax_inn') or 'Не настроен'

    status_text = "✅ Включено" if tax_enabled else "❌ Выключено"
    inn_display = f"ИНН: {tax_inn[:4]}****{tax_inn[-4:]}" if tax_inn != 'Не настроен' and len(tax_inn) >= 12 else "ИНН: не настроен"

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🔄 Включить/Выключить", callback_data="tax_toggle")],
        [types.InlineKeyboardButton(text="📊 Статус", callback_data="tax_status")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_settings_menu")]
    ])

    await render_screen(callback.message,
        f"🧾 <b>Настройки налогов</b>\n\n"
        f"📌 Статус: {status_text}\n"
        f"📌 {inn_display}\n\n"
        f"Для настройки используйте веб-админку",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "tax_toggle")
async def tax_toggle(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    from tax_settings_policy import save as save_fiscal
    try:
        enabled = await asyncio.to_thread(save_fiscal,DB_PATH,{},toggle=True)
    except ValueError as exc:
        await callback.answer(str(exc),show_alert=True)
        return

    status = "✅ Включено" if enabled else "❌ Выключено"

    await callback.answer(f"Налоги: {status}", show_alert=True)
    await admin_tax_menu(callback)

@router.callback_query(F.data == "tax_status")
async def tax_status(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    tax_enabled = get_setting('tax_enabled') == 'true'
    tax_inn = get_setting('tax_inn') or 'Не настроен'
    from tax_settings_policy import status as fiscal_status
    fiscal = await asyncio.to_thread(fiscal_status,DB_PATH)
    has_password = fiscal["credentials_ready"]

    text = (
        f"📊 <b>Статус налоговой интеграции</b>\n\n"
        f"🔹 Включено: {'✅' if tax_enabled else '❌'}\n"
        f"🔹 ИНН: {escape(tax_inn)}\n"
        f"🔹 Пароль: {'✅ Установлен' if has_password else '❌ Не установлен'}\n\n"
    )

    if not tax_enabled:
        text += "⚠️ Интеграция отключена."
    elif not has_password:
        text += "⚠️ Не установлен пароль от «Мой налог»."
    else:
        text += "✅ Локальная конфигурация заполнена. Вход в ФНС не проверялся."

    kb = get_back_keyboard("admin_tax")

    await render_screen(callback.message,
        text,
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

# ============================================================
# АДМИН: БЭКАП
# ============================================================

@router.callback_query(F.data == "admin_backup_menu")
async def admin_backup_menu(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID):
        await callback.answer("⛔ Доступ запрещён", show_alert=True)
        return
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="📦 Создать бэкап", callback_data="backup_create")],
        [types.InlineKeyboardButton(text="📤 Отправить бэкап в Telegram", callback_data="manual_backup")],
        [types.InlineKeyboardButton(text="📋 Список бэкапов", callback_data="backup_list")],
        [types.InlineKeyboardButton(text="🔄 Восстановление", callback_data="backup_restore")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_section_service")]
    ])
    await render_screen(callback.message, "🗄️ <b>Управление бэкапами</b>\n\n"
                        "Резервные копии базы зашифрованы. Выберите действие:",
                        reply_markup=kb, parse_mode="HTML")
    await callback.answer()


async def _run_admin_backup(callback, *, deliver):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    await callback.answer("Создание резервной копии…")
    await render_screen(callback.message, "⏳ Создание зашифрованного бэкапа…")
    from backup_sender import run_backup_job
    try:
        ok = await run_backup_job(deliver=deliver)
    except Exception as exc:
        logging.warning("Admin backup failed: %s", type(exc).__name__)
        ok = False
    if ok:
        text = ("✅ Зашифрованный бэкап создан и отправлен в Telegram." if deliver
                else "✅ Зашифрованный бэкап создан. Целостность SQLite проверена.")
    else:
        text = ("❌ Создание или доставка не подтверждены. Проверьте список копий и журнал."
                if deliver else "❌ Не удалось подтвердить создание бэкапа.")
    await render_screen(callback.message, text, reply_markup=get_back_keyboard("backup_menu_back"))


@router.callback_query(F.data == "manual_backup")
async def manual_backup_callback(callback: types.CallbackQuery):
    await _run_admin_backup(callback, deliver=True)


@router.callback_query(F.data == "backup_create")
async def backup_create(callback: types.CallbackQuery):
    await _run_admin_backup(callback, deliver=False)


@router.callback_query(F.data == "backup_list")
async def backup_list(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID):
        await callback.answer("⛔ Доступ запрещён", show_alert=True)
        return
    await callback.answer()
    from backup_sender import secure_archives
    from zoneinfo import ZoneInfo
    try:
        archives = secure_archives()
        lines = ["📋 Зашифрованные бэкапы"]
        for index, archive in enumerate(archives[:10], 1):
            info = archive.stat()
            stamp = datetime.fromtimestamp(info.st_mtime, ZoneInfo("Europe/Moscow"))
            delivery = "доставлен" if archive.with_suffix(".sent").is_file() else "локальная копия / доставка не подтверждена"
            lines.append(f"{index}. {stamp:%d.%m.%Y %H:%M} МСК — {info.st_size / 1024:.1f} КБ · {delivery}")
        if not archives:
            lines.append("Нет сохранённых зашифрованных копий.")
        elif len(archives) > 10:
            lines.append(f"Всего копий: {len(archives)}")
        text = "\n\n".join(lines)
    except Exception as exc:
        logging.warning("Backup list unavailable: %s", type(exc).__name__)
        text = "❌ Не удалось получить список резервных копий."
    await render_screen(callback.message, text, reply_markup=get_back_keyboard("backup_menu_back"))


@router.callback_query(F.data == "backup_restore")
@router.callback_query(F.data.startswith("backup_restore_confirm_"))
@router.callback_query(F.data.startswith("backup_restore_execute_"))
async def backup_restore(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID):
        await callback.answer("⛔ Доступ запрещён", show_alert=True)
        return
    await callback.answer()
    await render_screen(callback.message,
        "⚠️ Восстановление рабочей базы требует отдельного обслуживания. "
        "Перед заменой необходимо остановить службы, проверить копию и сверить новые платежи. "
        "Через эту кнопку текущие данные не заменяются.",
        reply_markup=get_back_keyboard("backup_menu_back"))


@router.callback_query(F.data == "backup_menu_back")
async def backup_menu_back(callback: types.CallbackQuery):
    await admin_backup_menu(callback)


# ============================================================
# АДМИН: РАССЫЛКА ПРОМОКОДОВ
# ============================================================

@router.callback_query(F.data == "admin_broadcast_promo")
@router.callback_query(F.data == "promo_broadcast_achievements")
@router.callback_query(F.data == "promo_manual")
async def admin_broadcast_promo_menu(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID):
        await callback.answer("⛔ Доступ запрещён", show_alert=True)
        return

    from promo_broadcast_menu import available_promos
    promos = available_promos(DB_PATH)
    buttons = [
        [types.InlineKeyboardButton(text=f"🏷️ {code} ({discount}%)",
                                    callback_data=f"broadcast_promo_{code}")]
        for code, discount, _ in promos
    ]
    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_back_to_menu")])
    text = "📢 <b>Рассылка промокодов</b>\n\n"
    if promos:
        text += f"Доступно промокодов: {len(promos)}\n\nВыберите промокод для рассылки:"
    else:
        text += "Нет активных промокодов для рассылки."

    await render_screen(callback.message, text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("broadcast_promo_"))
async def broadcast_promo_confirm(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    code = callback.data.replace("broadcast_promo_", "")

    logging.info(f"🔍 Выбран промокод: {code}")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    from promo_broadcast_menu import ELIGIBLE
    c.execute("SELECT code, discount_percent, valid_until FROM promocodes WHERE upper(code) = upper(?) AND "+ELIGIBLE, (code,))
    promo = c.fetchone()
    conn.close()

    if not promo:
        await callback.answer("❌ Промокод не найден", show_alert=True)
        return

    code, discount, valid_until = promo
    valid_text = display_date(valid_until, "бессрочно")

    text = f"📢 <b>Отправить промокод?</b>\n\n"
    text += f"🏷️ {code} ({discount}%)\n"
    text += f"📅 Действует до: {valid_text}\n\n"
    text += "Сообщение будет отправлено всем пользователям."

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="✅ Отправить", callback_data=f"confirm_send_{code}")],
        [types.InlineKeyboardButton(text="❌ Отмена", callback_data="admin_broadcast_promo")]
    ])

    await render_screen(callback.message,text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data.startswith("confirm_send_"))
async def confirm_send_handler(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён")
        return

    code = callback.data.replace("confirm_send_", "")

    logging.info(f"✅ Подтверждена отправка: {code}")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    from promo_broadcast_menu import ELIGIBLE
    c.execute("SELECT code, discount_percent FROM promocodes WHERE upper(code) = upper(?) AND "+ELIGIBLE, (code,))
    promo = c.fetchone()
    conn.close()

    if not promo:
        await callback.answer("❌ Промокод не найден", show_alert=True)
        return

    code, discount = promo

    message = f"🎉 <b>Новый промокод!</b>\n\n🏷️ <b>{code}</b> — скидка {discount}%\n\n💡 Введите код в разделе «🎫 Промокоды»"

    await render_screen(callback.message,"⏳ Отправка...", parse_mode="HTML")

    from broadcast import send_broadcast_with_text
    sent = await send_broadcast_with_text(message)

    await render_screen(callback.message,
        f"✅ <b>Готово!</b>\n\n📨 Отправлено: {sent} пользователям\n🏷️ Промокод: {code}",
        reply_markup=get_back_keyboard("admin_broadcast_promo"),
        parse_mode="HTML"
    )
    await callback.answer()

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


def release_buttons(status):
    buttons = []
    if status.get("state") == "ready" and not status["recovery_required"]:
        if status["installable"]:
            buttons.append([types.InlineKeyboardButton(text="📦 Установить обновление",
                callback_data="upd_ask_i_" + status["candidate"])])
        if status["rollbackable"]:
            buttons.append([types.InlineKeyboardButton(text="↩️ Откатить обновление",
                callback_data="upd_ask_r_" + status["installed"])])
    buttons.extend([
        [types.InlineKeyboardButton(text="📋 История обновлений", callback_data="upd_history_0")],
        [types.InlineKeyboardButton(text="🔄 Проверить обновления", callback_data="admin_check_updates")],
        [types.InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_section_service")],
    ])
    return types.InlineKeyboardMarkup(inline_keyboard=buttons)


def release_status_text(discovery, status):
    import release_control_client as control
    channel = discovery["channel"] if discovery else "stable"
    lines = ["📦 Обновления VPN4US", "", "Канал: " + channel]
    if status.get("state") == "ready":
        description=control.describe(status).removeprefix("📦 Обновления VPN4US\n\n")
        if discovery and discovery["candidate"] and discovery["candidate"]!=status["installed"]:
            description=description.replace("✅ Установлена актуальная одобренная версия.","Установлена последняя одобренная версия; новая версия в GitHub ещё не допущена.")
        lines.append(description)
    else:
        if discovery:
            lines.append("Установленная версия: " + discovery["installed"][:12])
        lines.append(control.describe(status) if status else "Исполнитель недоступен.")
    if not discovery:
        lines.append("\nКанал GitHub недоступен.")
    elif discovery["candidate"] and discovery["candidate"] not in (
            status.get("candidate"), status.get("installed", discovery["installed"])):
        lines.append("\nВерсия в GitHub: " + discovery["candidate"][:12] +
                     " (не является одобренным пакетом).")
    return "\n".join(lines)


@router.callback_query(F.data == "admin_check_updates")
async def admin_check_updates(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    await callback.answer("Проверяю обновления…")
    import release_control_client as control
    from release_check import query
    discovery = None
    status = {}
    try:
        discovery = await query()
    except (OSError, ValueError, TimeoutError, RuntimeError):
        pass
    try:
        status = await control.query()
    except (OSError, ValueError, TimeoutError, RuntimeError, TypeError):
        status = {}
    refresh_notice=""
    if status.get("state")=="ready" and not status["recovery_required"]:
        if not status["installable"] or (discovery and discovery["candidate"] not in (None,status["installed"],status["candidate"])):
            try:
                outcome=await control.query("refresh")
            except (OSError,ValueError,TimeoutError,RuntimeError,TypeError):
                refresh_notice="\n\nЗапрос загрузки не подтверждён. Повторите проверку позже."
            else:
                state=outcome["state"]
                if state=="refresh_requested":
                    refresh_notice="\n\nЗагрузка подписанного пакета запрошена. Проверьте обновления после её завершения."
                elif state=="busy":
                    refresh_notice="\n\nЗагрузчик занят или действует интервал между проверками."
                else:
                    refresh_notice="\n\nРучной запрос загрузки не принят установщиком. Действует штатная проверка по расписанию."
    text = release_status_text(discovery, status)+refresh_notice
    if status.get("state")=="ready" and status["installable"] and not status["recovery_required"]:
        from release_notes import describe
        text += "\n\n" + await describe(status["installed"],status["candidate"])
    await render_screen(callback.message, text, reply_markup=release_buttons(status))


def release_action(callback_data, prefix):
    import re
    match = re.fullmatch(prefix + r"([ir])_([0-9a-f]{40})", callback_data)
    if not match:
        raise ValueError("Invalid update action")
    return ("install" if match[1] == "i" else "rollback"), match[2]


def release_action_allowed(status, action, target):
    return status.get("state") == "ready" and not status["recovery_required"] and (
        (action == "install" and status["installable"] and status["candidate"] == target) or
        (action == "rollback" and status["rollbackable"] and status["installed"] == target))


@router.callback_query(F.data == "upd_dismiss")
async def release_dismiss_notice(callback: types.CallbackQuery):
    from callback_navigation import notice_button
    if not private_admin(callback, ADMIN_ID) or not notice_button(callback.message, callback.data):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    try:
        await callback.message.delete()
    except TelegramAPIError:
        await callback.answer("Не удалось удалить сообщение. Возможно, истёк срок удаления в Telegram.", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.startswith("upd_notice_"))
async def release_notice_confirm(callback: types.CallbackQuery):
    from callback_navigation import notice_button
    if not private_admin(callback, ADMIN_ID) or not notice_button(callback.message, callback.data):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    await render_release_confirmation(callback, "install", callback.data.removeprefix("upd_notice_"), notice=True)


@router.callback_query(F.data.startswith("upd_ask_"))
async def release_confirm(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    try:
        action, target = release_action(callback.data, "upd_ask_")
    except ValueError:
        await callback.answer("Некорректная версия.", show_alert=True)
        return
    await render_release_confirmation(callback, action, target)


async def render_release_confirmation(callback, action, target, *, notice=False):
    import release_control_client as control
    try:
        control.revision(target)
        status = await control.query()
        if not release_action_allowed(status, action, target):
            raise ValueError("Not admitted")
    except (OSError, ValueError, TimeoutError, RuntimeError, TypeError):
        await callback.answer("Версия недоступна. Проверьте обновления заново.", show_alert=True)
        return
    verb = "Установить обновление" if action == "install" else "Откатить обновление"
    key = "i" if action == "install" else "r"
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"upd_do_{key}_{target}")],
        [types.InlineKeyboardButton(text="❌ Отмена", callback_data="admin_check_updates")],
    ])
    text = (f"{verb}?\n\nВерсия: {target[:12]}\n"
            "Бот временно перезапустится. База не заменяется при откате.")
    if action == "install":
        from release_notes import describe
        text += "\n\n" + await describe(status["installed"],target)
    if notice:
        try:
            await render_update_notice(callback.message, callback.data, text, reply_markup=kb)
        except ValueError:
            await callback.answer("Кнопка устарела. Откройте раздел обновлений.", show_alert=True)
            return
    else:
        await render_screen(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("upd_do_"))
async def release_execute(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    import release_control_client as control
    try:
        action, target = release_action(callback.data, "upd_do_")
    except ValueError:
        await callback.answer("Некорректная версия.", show_alert=True)
        return
    await callback.answer("Начинаю обновление…" if action == "install" else "Начинаю откат…")
    # Version is an advisory label from the current confirmation screen.
    # The exact callback SHA remains the only installation identity.
    import re
    source_text = getattr(callback.message, "text", "") or ""
    version = re.search(r"Что нового в (V[1-9][0-9]{0,5}):", source_text)
    verb = "Установка обновления" if action == "install" else "Возврат предыдущей версии"
    label = (" " + version.group(1)) if action == "install" and version else ""
    title = f"📦 Обновления VPN4US\n\n{verb}{label}\n\n"
    screen = await render_screen(callback.message,
        title + "Начинается обновление. Бот может быть временно недоступен.\n\n"
        "По завершении вы получите отдельное уведомление.",
        reply_markup=release_buttons({}))
    try:
        outcome = await control.query(action, target)
    except (OSError, ValueError, TimeoutError, RuntimeError, TypeError):
        text = "⚠️ Не удалось подтвердить начало операции. Проверьте состояние обновления перед повторной попыткой."
    else:
        if outcome["state"] == "accepted":
            # The installer may stop this very process immediately after its
            # acknowledgement. The durable screen is already in place.
            return
        text = "Не удалось начать операцию. Проверьте состояние обновлений."
    await render_screen(screen or callback.message, title + text, reply_markup=release_buttons({}))


@router.callback_query(F.data.startswith("upd_history_"))
async def release_history_screen(callback: types.CallbackQuery):
    if not private_admin(callback, ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("⛔ Доступ запрещён или кнопка устарела.", show_alert=True)
        return
    from release_history import load, page
    try:
        raw = callback.data.removeprefix("upd_history_")
        if not raw.isascii() or not raw.isdecimal() or len(raw)>6:
            raise ValueError("Invalid history page")
        events = await asyncio.to_thread(load)
        text, current, total = page(events, int(raw))
    except (OSError, ValueError, TypeError):
        text = "⚠️ История обновлений недоступна."
        current, total = 0, 1
    navigation = []
    if current>0:
        navigation.append(types.InlineKeyboardButton(text="⬅️",callback_data=f"upd_history_{current-1}"))
    if current+1<total:
        navigation.append(types.InlineKeyboardButton(text="➡️",callback_data=f"upd_history_{current+1}"))
    buttons = [navigation] if navigation else []
    buttons.append([types.InlineKeyboardButton(text="⬅️ К обновлениям",callback_data="admin_check_updates")])
    await render_screen(callback.message,text,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()


# Synchronization administration: private chat, current screen, one-use previews.
from admin_broadcast import Previews as SyncPreviews
_sync_previews=SyncPreviews()


async def _sync_show(callback,notice=""):
    import sync_admin as service
    data=await asyncio.to_thread(service.overview,DB_PATH)
    cfg=data["config"]
    lines=["🔁 Синхронизация",notice,
        f"Сверка: {cfg['sync_interval_minutes']} мин.",
        f"Исправление: {cfg['repair_interval_minutes']} мин. — {'вкл' if data['repair_active'] else 'выкл'}",
        f"Очистка: {cfg['archive_interval_hours']} ч. — {'вкл' if data['archive_active'] else 'выкл'}",
        f"Ожидание: {cfg['expired_archive_delay_days']} дн."]
    for kind,report in data["reports"].items():
        if report:
            lines.append(("Сверка" if kind=="sync" else "Очистка")+": "+report["created_at"]+" UTC · "+service.label(report["status"]))
            if kind=="sync" and report.get("unconfigured_server_ids"):
                lines.append("Есть подписки без настроенного сервера. Автоисправление заблокировано.")
            lines.extend(f"{service.label(k)}: {v}" for k,v in report["counts"].items())
            if kind=="sync":
                lines.extend(f"{service.label(k)}: {v}" for k,v in report.get("unlinked_counts",{}).items())
    lines.append(f"Резервных копий ключей: {data['snapshot_count']}")
    lines.append("Восстановление отсутствующих: "+("разрешено" if data["recovery_gate"] else "заблокировано на сервере"))
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🔍 Панель → БД: сверка и трафик",callback_data="admin_sync_scan_sync")],
        [types.InlineKeyboardButton(text="🧹 Проверить очистку",callback_data="admin_sync_scan_archive")],
        [types.InlineKeyboardButton(text="БД → панель: исправление срока",callback_data="admin_sync_list_repair_0")],
        [types.InlineKeyboardButton(text="Архивировать ключ",callback_data="admin_sync_list_archive_0")],
        [types.InlineKeyboardButton(text="Восстановить отсутствующий ключ",callback_data="admin_sync_list_recover_0")],
        [types.InlineKeyboardButton(text="🔄 Массовое восстановление",callback_data="admin_sync_batch_recover")],
        [types.InlineKeyboardButton(text="Лишние ключи",callback_data="admin_sync_orphans_0")],
        [types.InlineKeyboardButton(text="⚙️ Настройки",callback_data="admin_sync_settings"),
         types.InlineKeyboardButton(text="📋 Журнал",callback_data="admin_sync_journal")],
        [types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_section_keys")]])
    await render_screen(callback.message,"\n".join(lines),reply_markup=kb)


@router.callback_query(F.data=="admin_sync_menu")
async def admin_sync_menu(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer()
    await _sync_show(callback)


@router.callback_query(F.data.startswith("admin_sync_scan_"))
async def admin_sync_scan(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Запущена проверка")
    import sync_admin as service
    try:
        report=await asyncio.to_thread(service.scan,DB_PATH,callback.data.removeprefix("admin_sync_scan_"))
        notice=service.label(report["status"])
    except Exception:
        notice="Проверка недоступна"
    await _sync_show(callback,notice)


@router.callback_query(F.data.startswith("admin_sync_list_"))
async def admin_sync_list(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    try:
        action,page=callback.data.removeprefix("admin_sync_list_").split("_")
        page=int(page)
        if action not in ("repair","archive","recover") or page<0:
            raise ValueError()
        data=await asyncio.to_thread(service.overview,DB_PATH)
        report=data["reports"]["archive" if action=="archive" else "sync"] or {}
        wanted={"repair":"EXPIRY_DIFFERS","archive":"WOULD_ARCHIVE","recover":"ABSENT_ON_CHECKED_PANELS"}[action]
        candidates=[r["subscription_id"] for r in report.get("subscriptions",[]) if r["status"]==wanted]
    except Exception:
        await callback.answer("Отчёт недоступен",show_alert=True)
        return
    rows=[[types.InlineKeyboardButton(text=f"Ключ №{sid}",callback_data=f"admin_sync_preview_{action}_{sid}")] for sid in candidates[page*8:page*8+8]]
    if page:
        rows.append([types.InlineKeyboardButton(text="← Предыдущие",callback_data=f"admin_sync_list_{action}_{page-1}")])
    if len(candidates)>(page+1)*8:
        rows.append([types.InlineKeyboardButton(text="Следующие →",callback_data=f"admin_sync_list_{action}_{page+1}")])
    rows.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_sync_menu")])
    await render_screen(callback.message,f"Кандидаты из последнего отчёта: {len(candidates)}\nПеред изменением будет выполнена новая проверка.",reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("admin_sync_orphans_"))
async def admin_sync_orphans(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    try:
        page=int(callback.data.removeprefix("admin_sync_orphans_"))
        if page<0:
            raise ValueError()
        data=await asyncio.to_thread(service.overview,DB_PATH)
        from orphan_key_removal import candidate_list
        candidates=await asyncio.to_thread(candidate_list,DB_PATH)
        rows=[[types.InlineKeyboardButton(text=f"{r['email'][:45]} · сервер {r['server_id']}",callback_data="admin_sync_orphan_"+r["fingerprint"])] for r in candidates[page*8:page*8+8]]
        if page:
            rows.append([types.InlineKeyboardButton(text="← Предыдущие",callback_data=f"admin_sync_orphans_{page-1}")])
        if len(candidates)>(page+1)*8:
            rows.append([types.InlineKeyboardButton(text="Следующие →",callback_data=f"admin_sync_orphans_{page+1}")])
        rows.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_sync_menu")])
        text=f"Лишние ключи. Найдено: {len(candidates)}.\nВыберите ключ для подробной проверки. Личные ключи защищены.\nРучное удаление: "+("разрешено" if data["orphan_gate"] else "заблокировано на сервере")
        await render_screen(callback.message,text,reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))
        await callback.answer()
    except Exception:
        await callback.answer("Отчёт недоступен",show_alert=True)


@router.callback_query(F.data.startswith("admin_sync_orphan_"))
async def admin_sync_orphan(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Проверяю ключ")
    import sync_admin as service
    try:
        plan=await asyncio.to_thread(service.orphan_preview,DB_PATH,callback.data.removeprefix("admin_sync_orphan_"))
        await _sync_confirm_screen(callback,plan,escape(service.describe(plan)))
    except Exception:
        await _sync_show(callback,"Ключ защищён или проверка не завершена.")


@router.callback_query(F.data=="admin_sync_batch_recover")
async def admin_sync_batch_recover(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Проверяю отсутствующие ключи")
    import sync_admin as service
    try:
        plan=await asyncio.to_thread(service.batch_preview,DB_PATH)
        if not plan["plans"]:
            await render_screen(callback.message,service.describe(plan),
                                reply_markup=get_back_keyboard("admin_sync_menu"))
            return
        await _sync_confirm_screen(callback,plan,service.describe(plan))
    except Exception:
        await _sync_show(callback,"Массовое восстановление недоступно: панель не проверена.")


async def _sync_confirm_screen(callback,plan,summary):
    if plan["action"]=="orphan":
        from orphan_key_removal import activated
        if not activated():
            await render_screen(callback.message,
                summary+"\n\nРучное удаление не разрешено на сервере. Ключ не удалён.",
                reply_markup=get_back_keyboard("admin_sync_orphans_0"))
            return
    token=_sync_previews.create(str(ADMIN_ID),plan,None,None,None)
    kb=types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Удалить ключ" if plan["action"]=="orphan" else "Подтвердить",callback_data=f"admin_sync_apply_{token}")],
        [types.InlineKeyboardButton(text="⬅️ Отмена",callback_data="admin_sync_menu")]])
    await render_screen(callback.message,summary,reply_markup=kb)


@router.callback_query(F.data.startswith("admin_sync_preview_"))
async def admin_sync_preview(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    await callback.answer("Проверяю ключ")
    import sync_admin as service
    try:
        action,sid=callback.data.removeprefix("admin_sync_preview_").split("_")
        plan=await asyncio.to_thread(service.preview,DB_PATH,action,int(sid))
        await _sync_confirm_screen(callback,plan,service.describe(plan))
    except Exception:
        await _sync_show(callback,"Операция недоступна. Требуется сверка.")


@router.callback_query(F.data=="admin_sync_settings")
async def admin_sync_settings(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    cfg=await asyncio.to_thread(service.current,DB_PATH)
    rows=[]
    for short,key,name in (("s","lifecycle_sync_enabled","Сверка"),("r","lifecycle_repair_enabled","Исправление"),("a","expired_archive_enabled","Очистка")):
        val="false" if cfg[key]=="true" else "true"
        rows.append([types.InlineKeyboardButton(text=f"{name}: {'выключить' if val=='false' else 'включить'}",callback_data=f"admin_sync_set_{short}_{val}")])
    for short,key,name,choices in (("i","sync_interval_minutes","Сверка, мин",(5,15,30)),("j","repair_interval_minutes","Исправление, мин",(30,60,120)),("h","archive_interval_hours","Очистка, ч",(12,24,48)),("d","expired_archive_delay_days","Ожидание, дней",(3,7,14,30))):
        rows.append([types.InlineKeyboardButton(text=f"{name}: {n}",callback_data=f"admin_sync_set_{short}_{n}") for n in choices])
    rows.append([types.InlineKeyboardButton(text="⬅️ Назад",callback_data="admin_sync_menu")])
    await render_screen(callback.message,"Настройки синхронизации\nИзменение требует подтверждения. Дополнительные интервалы доступны в веб-админке.",reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("admin_sync_set_"))
async def admin_sync_set(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    try:
        short,value=callback.data.removeprefix("admin_sync_set_").split("_")
        key={"s":"lifecycle_sync_enabled","r":"lifecycle_repair_enabled","a":"expired_archive_enabled","i":"sync_interval_minutes","j":"repair_interval_minutes","h":"archive_interval_hours","d":"expired_archive_delay_days"}[short]
        before=await asyncio.to_thread(service.current,DB_PATH)
        values=service.validate({**before,key:value})
        await _sync_confirm_screen(callback,{"action":"settings","before":before,"values":values},
            f"Настройка: {key}\n{before[key]} → {value}\nЗапись в панели требует серверного допуска.")
        await callback.answer()
    except Exception:
        await callback.answer("Проверьте интервалы",show_alert=True)


@router.callback_query(F.data.startswith("admin_sync_apply_"))
async def admin_sync_apply(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    import sync_admin as service
    try:
        plan,*_=_sync_previews.take(str(ADMIN_ID),callback.data.removeprefix("admin_sync_apply_"))
    except ValueError:
        await callback.answer("Подтверждение устарело",show_alert=True)
        return
    await callback.answer("Проверяю подтверждение")
    try:
        if plan["action"]=="settings":
            result=await asyncio.to_thread(service.change,DB_PATH,plan["values"],plan["before"])
        else:
            result=await asyncio.to_thread(service.apply,DB_PATH,plan)
        notice={"SETTINGS_SAVED":"Настройки сохранены","EXPIRY_DIFFERS":"Запись в панель выключена","WOULD_ARCHIVE":"Очистка выключена"}.get(result,service.label(result))
    except Exception:
        notice="Операция не подтверждена. Проверьте журнал."
    await _sync_show(callback,notice)


@router.callback_query(F.data=="admin_sync_journal")
async def admin_sync_journal(callback:types.CallbackQuery):
    if not private_admin(callback,ADMIN_ID) or not callback_is_current(callback):
        await callback.answer("Откройте актуальное меню",show_alert=True)
        return
    import sync_admin as service
    data=await asyncio.to_thread(service.overview,DB_PATH)
    lines=["Журнал синхронизации (последние 15)"]
    lines.extend(f"#{r['subscription_id']} · {r['kind']} · {r['state']} · {r['updated_at']}" for r in data["journal"][:15])
    await render_screen(callback.message,"\n".join(lines),reply_markup=get_back_keyboard("admin_sync_menu"))
    await callback.answer()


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


