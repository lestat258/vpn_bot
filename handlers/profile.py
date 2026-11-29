from runtime_config import DB_PATH
from screen_navigation import render_screen, render_command, render_photo_screen
from form_navigation import FORM_SCREEN, is_current_screen, current_deposit_input
import asyncio
import hashlib
from balance_ledger import validate_deposit_amount, deposit_metadata, register_deposit, rubles
from subscription_renewal import expiry_presentation, renewable_subscriptions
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
    get_active_subscriptions,
    get_user_balance,
    find_subid_by_email,
    get_server_link,
    extend_subscription,
    get_subscription_details,
    get_tariff_by_id
)
from server_manager import server_manager
from services.vpn_service import vpn_service
from xui_client import XUIClient

router = Router()

ADMIN_ID = int(get_setting('admin_id') or 812021055)


# ============ ПРОФИЛЬ ============

@router.message(Command("profile"))
@router.message(F.text == "👤 Профиль")
async def profile(message: types.Message, *, callback=None):
    owner = callback.from_user.id if callback is not None else message.from_user.id
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute('SELECT first_name, created_at, referrer_id, balance FROM users WHERE telegram_id = ?', (owner,))
    user = c.fetchone()

    c.execute('SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ? AND is_active = 1 AND datetime(end_date) > datetime("now")', (owner,))
    active_subs_count = c.fetchone()[0]

    c.execute('SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ?', (owner,))
    total_subs_count = c.fetchone()[0]

    c.execute('SELECT COUNT(*) FROM users WHERE referrer_id = ?', (owner,))
    ref_count = c.fetchone()[0]

    conn.close()

    profile_text = (
        f"👤 <b>Ваш профиль</b>\n\n"
        f"📛 Имя: {user[0] if user else 'Не указано'}\n"
        f"📅 Регистрация: {user[1][:10] if user else 'Неизвестно'}\n"
        f"👥 Приглашено друзей: {ref_count}\n"
        f"💰 Баланс: {user[3] if user else 0:.2f} ₽\n"
        f"🔑 Активных ключей: {active_subs_count}\n"
        f"📋 Всего ключей: {total_subs_count}\n"
    )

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

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.id, t.name, s.end_date, s.auto_renew, t.price_rub
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.telegram_id = ? AND s.is_active = 1 AND datetime(s.end_date) > datetime('now')
        ORDER BY s.end_date ASC
    ''', (telegram_id,))
    subscriptions = c.fetchall()
    conn.close()

    text = f"""💰 <b>Баланс и авто-продление</b>

💳 <b>Ваш баланс:</b> <code>{balance:.2f} ₽</code>

<b>📖 Что такое баланс?</b>
Баланс — это ваш внутренний счёт в боте.

<b>🔄 Как работает авто-продление?</b>
• Включите авто-продление для нужных подписок
• За 3 дня до окончания мы напомним вам
• В день окончания спишем деньги с баланса

<b>📋 Ваши подписки:</b>
"""

    if not subscriptions:
        text += "\n❌ У вас нет активных подписок"
    else:
        for sub in subscriptions:
            sub_id, tariff_name, end_date, auto_renew, price = sub
            days_left = (datetime.fromisoformat(end_date) - datetime.now()).days
            status = "✅" if auto_renew else "❌"
            text += f"\n📦 {tariff_name} (до {end_date[:10]}, {days_left} дн.) — {status} авто-продление"

    text += "\n\nВыберите действие:"

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="💰 Пополнить баланс", callback_data="deposit")],
        [types.InlineKeyboardButton(text="🔄 Автопродление", callback_data="autorenew_menu")],
        [types.InlineKeyboardButton(text="ℹ️ Как это работает", callback_data="balance_help")],
        [types.InlineKeyboardButton(text="🔙 Назад в профиль", callback_data="back_to_profile")]
    ])

    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "balance_help")
async def balance_help(callback: types.CallbackQuery):
    text = """ℹ️ <b>Как работает баланс и авто-продление</b>

💰 <b>Баланс</b>
• Это ваш внутренний счёт в боте
• Можно пополнить через раздел "Пополнить баланс"

🔄 <b>Авто-продление</b>
• Включите авто-продление для любой подписки
• За 3 дня до окончания придёт напоминание
• В день окончания деньги автоматически спишутся

💡 <b>Зачем это нужно?</b>
• Не нужно каждый раз вручную продлевать
• Не потеряете доступ к VPN

⚠️ <b>Важно!</b>
• Убедитесь, что на балансе достаточно средств
• Вы всегда можете отключить авто-продление"""

    kb = get_back_keyboard("balance_auto_renew")
    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

# ============ КЛЮЧИ ============

@router.callback_query(F.data == "my_keys")
async def show_my_keys(callback: types.CallbackQuery):

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT COUNT(*) FROM subscriptions WHERE telegram_id = ? AND is_active = 1', (callback.from_user.id,))
    count = c.fetchone()[0]
    conn.close()

    if count == 0:
        kb = get_back_keyboard("back_to_tariffs")
        await render_screen(callback.message, 
            "🔑 <b>У вас нет доступных ключей</b>\n\n"
            "Вы можете приобрести ключ в разделе «📋 Купить ключ».",
            reply_markup=kb,
            parse_mode="HTML"
        )
    else:
        await render_screen(callback.message, 
            "🔑 <b>Ваши ключи</b>\n\nВыберите подписку чтобы увидеть ключ и инструкцию:",
            reply_markup=get_keys_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
    await callback.answer()

@router.callback_query(F.data.startswith("key_"))
async def show_key_detail(callback: types.CallbackQuery):
    sub_id = int(callback.data.split("_")[1])
    await callback.answer()
    await render_key_detail(callback, sub_id)


async def render_key_detail(callback: types.CallbackQuery, sub_id: int):
    sub = get_subscription_details(sub_id)

    if not sub or sub[8] != callback.from_user.id:
        await render_screen(callback.message, "❌ Подписка не найдена", parse_mode="HTML")
        return

    sub_id, email, end_date, tariff_name, xui_client_uid, traffic_used, tariff_id, start_date, user_id = sub
    current, expiry_label, remaining = expiry_presentation(end_date)
    tariff = get_tariff_by_id(tariff_id)
    traffic_limit = tariff[4] if tariff else 0
    ip_limit = tariff[5] if tariff else 3
    traffic_used_gb = traffic_used or 0
    traffic_limit_str = f"{traffic_limit:.0f} ГБ" if traffic_limit > 0 else "∞"

    # Never query the shared panel or invent a link from an unrelated server.
    link = await vpn_service.get_subscription_link(sub_id)
    has_link = isinstance(link, str) and link.startswith("https://")
    if not has_link:
        link = "Ссылка недоступна — обратитесь в поддержку"

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT auto_renew,is_active FROM subscriptions WHERE id = ? AND telegram_id=?', (sub_id,callback.from_user.id))
    auto_renew_row = c.fetchone()
    conn.close()
    auto_renew_enabled = auto_renew_row[0] == 1 if auto_renew_row else False
    auto_renew_text = "✅" if auto_renew_enabled else "❌"
    user_balance = get_user_balance(callback.from_user.id)

    available = bool(auto_renew_row and auto_renew_row[1] == 1)
    current = current and available
    buttons = [
        [types.InlineKeyboardButton(text="🔄 Продлить", callback_data=f"renew_from_key_{sub_id}")],
        [types.InlineKeyboardButton(text=f"🔄 Авто-продление {auto_renew_text}", callback_data=f"toggle_auto_renew_{sub_id}")],
    ] if available else []
    if current:
        buttons.append([types.InlineKeyboardButton(text="🛟 Запросить отключение", callback_data=f"delete_key_{sub_id}")])
    buttons.extend([
        [types.InlineKeyboardButton(text="🔙 Назад к ключам", callback_data="my_keys")],
        [types.InlineKeyboardButton(text="🏠 На главную", callback_data="back_to_main")]
    ])
    kb = types.InlineKeyboardMarkup(inline_keyboard=buttons)
    status_label = ("Истекает" if current else "Истёк" if available else "Окончание")
    remaining_label = ("Осталось: " + remaining if current else
                       "Срок действия истёк" if available else "Доступ отключён")

    text = (
        f"🔑 <b>Ключ: {escape(tariff_name)}</b>\n\n"
        f"📅 Создан: {datetime.fromisoformat(start_date).strftime('%d.%m.%Y') if start_date else 'Неизвестно'}\n"
        f"📅 {status_label}: {expiry_label}\n"
        f"⏳ {remaining_label}\n\n"
        f"📊 <b>Трафик:</b>\n"
        f"   • Использовано: {traffic_used_gb:.2f} ГБ\n"
        f"   • Лимит: {traffic_limit_str}\n"
        f"📱 Лимит IP: {ip_limit}\n\n"
        f"💳 <b>Баланс:</b> {user_balance:.2f} ₽\n"
        f"🔄 <b>Авто-продление:</b> {auto_renew_text}\n\n"
        f"🔗 <b>Ссылка:</b>\n"
        f"<code>{escape(link)}</code>"
    )

    message = callback.message
    if has_link:
        photo = types.BufferedInputFile(_subscription_qr(link), filename="subscription.png")
        if len(text.encode("utf-16-le")) // 2 <= 1024:
            media = types.InputMediaPhoto(media=photo, caption=text, parse_mode="HTML")
            await render_photo_screen(message,media,reply_markup=kb)
            return
        await message.answer_photo(photo)

    await render_screen(message,text,reply_markup=kb,parse_mode="HTML")

# ============ ПРОДЛЕНИЕ КЛЮЧА ============

@router.callback_query(F.data.startswith("renew_from_key_"))
async def renew_from_key(callback: types.CallbackQuery):
    try:
        sub_id = int(callback.data.removeprefix("renew_from_key_"))
        if sub_id <= 0:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный ключ", show_alert=True)
        return
    rows = renewable_subscriptions(DB_PATH, callback.from_user.id, sub_id)
    if not rows:
        await callback.answer("⛔ Продление недоступно. Обратитесь в поддержку.", show_alert=True)
        return
    _, end_date, name = rows[0]
    current, date_label, _ = expiry_presentation(end_date)
    status = "до" if current else "истёк"
    await render_screen(callback.message, 
        f"📋 <b>Выберите тариф для продления</b>\n\n"
        f"🔑 Ключ №{sub_id}: {escape(name)} ({status} {date_label})\n\n"
        "Действующий ключ продлевается от даты окончания, просроченный — "
        "от текущего времени с округлением в пользу пользователя.",
        reply_markup=get_tariffs_keyboard(subscription_id=sub_id),
        parse_mode="HTML"
    )
    await callback.answer()

# ============ УДАЛЕНИЕ КЛЮЧА ============

@router.callback_query(F.data.startswith("delete_key_"))
async def user_delete_key(callback: types.CallbackQuery):
    # Deliberate safety guard: a shared 3x-ui panel must not be modified
    # until precise per-client ownership and inbound scoping are implemented.
    await render_screen(callback.message, 
        "⚠️ Удаление ключа пока недоступно. Ваш доступ сохранится. "
        "Для отключения обратитесь в службу поддержки.",
        reply_markup=get_back_keyboard("my_keys"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("confirm_delete_key_"))
async def user_confirm_delete_key(callback: types.CallbackQuery):
    # Historic confirmation buttons must also be safe after this release.
    await callback.answer(
        "Удаление временно отключено для защиты действующих подключений.",
        show_alert=True,
    )


# ============ ПОПОЛНЕНИЕ БАЛАНСА ============

def deposit_menu_content(owner, notice=""):
    balance = get_user_balance(owner)
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="100 ₽", callback_data="deposit_100")],
        [types.InlineKeyboardButton(text="200 ₽", callback_data="deposit_200")],
        [types.InlineKeyboardButton(text="500 ₽", callback_data="deposit_500")],
        [types.InlineKeyboardButton(text="1000 ₽", callback_data="deposit_1000")],
        [types.InlineKeyboardButton(text="✏️ Своя сумма", callback_data="deposit_custom")],
        [types.InlineKeyboardButton(text="🔙 Назад", callback_data="balance_auto_renew")]
    ])
    text = (f"💰 <b>Пополнение баланса</b>\n\n"
            f"Текущий баланс: <b>{balance:.2f} ₽</b>\n\n"
            "Выберите сумму для пополнения или введите свою:")
    return (f"{notice}\n\n{text}" if notice else text), kb


@router.callback_query(F.data == "deposit")
async def deposit_menu(callback: types.CallbackQuery):
    text, kb = deposit_menu_content(callback.from_user.id)
    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


DEPOSIT_PROMPT = (
    "✏️ <b>Введите сумму пополнения</b>\n\n"
    "Минимальная сумма: <b>10 ₽</b>\n"
    "Максимальная сумма: <b>100000 ₽</b>\n\n"
    "Введите число (например: 150, 250.50):\n"
    "Или отправьте /cancel для отмены"
)


@router.callback_query(F.data == "deposit_custom")
async def deposit_custom(callback: types.CallbackQuery, state: FSMContext):
    if await state.get_state() is not None:
        await callback.answer("Сначала завершите текущий ввод.", show_alert=True)
        return
    if not is_current_screen(callback.message, getattr(callback.message, "message_id", None)):
        await callback.answer("Откройте актуальное меню пополнения.", show_alert=True)
        return
    result = await render_screen(callback.message, DEPOSIT_PROMPT,
        reply_markup=get_back_keyboard("cancel_custom_deposit"), parse_mode="HTML")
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
    from yookassa import Payment
    username=(await bot.get_me()).username
    if not username:
        raise RuntimeError("Bot username unavailable")
    value=rubles(amount)
    # Deterministic for repeated delivery of the same Telegram event.
    key=hashlib.sha256(f"vpn4us-deposit:{owner}:{request_key}".encode()).hexdigest()
    payment=await asyncio.to_thread(Payment.create,{
        "amount":{"value":f"{value:.2f}","currency":"RUB"},
        "confirmation":{"type":"redirect","return_url":f"https://t.me/{username}"},
        "capture":True,"description":f"Пополнение баланса на {value:.2f} ₽",
        "metadata":deposit_metadata(owner,amount)
    },key)
    url=payment.confirmation.confirmation_url
    if not isinstance(url,str) or not url.startswith("https://"):
        raise RuntimeError("Invalid confirmation URL")
    await asyncio.to_thread(register_deposit,DB_PATH,payment.id,owner,amount)
    return types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text=f"💳 Оплатить {value:.2f} ₽",url=url)],
        [types.InlineKeyboardButton(text="🔙 Назад",callback_data="deposit")]
    ])


@router.message(CustomDeposit.amount)
async def deposit_custom_amount(message: types.Message, state: FSMContext):
    if not await current_deposit_input(message, state):
        await state.clear()
        # Do not edit an unrelated active screen or create a payment.
        await message.answer("Ввод суммы завершён. Откройте пополнение заново.")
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
        result = await render_command(message,
            "❌ Введите сумму от 10 до 100000 ₽, не более двух знаков после запятой.\n\n" + DEPOSIT_PROMPT,
            reply_markup=get_back_keyboard("cancel_custom_deposit"), parse_mode="HTML")
        # A deleted screen may have been replaced while reporting the error.
        screen_id = getattr(result, "message_id", None)
        if screen_id is not None:
            await state.update_data({FORM_SCREEN: screen_id})
        return

    # Stop accepting amounts before the provider request; a failed render
    # must never cause a second automatic payment creation.
    await state.clear()
    try:
        kb = await create_deposit_payment(message.bot, message.from_user.id, amount,
                                           f"message:{message.chat.id}:{message.message_id}")
    except Exception:
        logging.error("Deposit creation failed")
        await render_command(message, "Не удалось подготовить платёж. Обратитесь в поддержку.",
                             reply_markup=get_back_keyboard("deposit"))
        return
    await render_command(message, f"💳 Пополнение баланса: {rubles(amount):.2f} ₽\nНажмите кнопку для оплаты.",
                         reply_markup=kb)


@router.callback_query(F.data.startswith("deposit_"))
async def deposit_process(callback: types.CallbackQuery):
    if callback.data=="deposit_custom":
        return
    try:
        amount=validate_deposit_amount(callback.data.removeprefix("deposit_"))
        kb=await create_deposit_payment(callback.bot,callback.from_user.id,amount,f"callback:{callback.id}")
        await render_screen(callback.message, f"💳 Пополнение баланса: {rubles(amount):.2f} ₽\nНажмите кнопку для оплаты.",reply_markup=kb)
    except Exception:
        logging.error("Deposit creation failed")
        await render_screen(callback.message, "Не удалось подготовить платёж. Обратитесь в поддержку.")
    await callback.answer()


# ============ АВТО-ПРОДЛЕНИЕ ============

def autorenew_content(owner):
    from contextlib import closing
    with closing(sqlite3.connect(DB_PATH)) as db:
        rows=db.execute("""SELECT s.id,t.name,s.end_date,s.auto_renew,t.price_rub
            FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id
            JOIN servers v ON v.id=s.server_id JOIN users u ON u.telegram_id=s.telegram_id
            WHERE s.telegram_id=? AND s.is_active=1 AND s.managed_by_vpn4us=1
            AND v.is_active=1 AND u.is_blocked=0 AND t.is_active=1 AND t.price_rub>0
            ORDER BY s.id""",(owner,)).fetchall()
    lines=["🔄 <b>Автопродление</b>","","Выберите подписку, чтобы включить или отключить автопродление."]
    buttons=[]
    for sid,name,end,optin,price in rows:
        _,date,_=expiry_presentation(end)
        lines.append(f"\n№{sid} {escape(name)} · до {date} · {price:.2f} ₽")
        buttons.append([types.InlineKeyboardButton(
            text=f"{'✅' if optin else '❌'} №{sid} {name}",
            callback_data=f"autorenew_set:{sid}:{0 if optin else 1}")])
    if not rows:
        lines.append("\nНет подписок с доступным автопродлением.")
    buttons.append([types.InlineKeyboardButton(text="🔙 Назад",callback_data="balance_auto_renew")])
    return "\n".join(lines),types.InlineKeyboardMarkup(inline_keyboard=buttons)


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
    await callback.answer(f"Авто-продление: {status_text}", show_alert=True)

    await render_key_detail(callback, sub_id)

# ============ ПРОМОКОДЫ И ДОСТИЖЕНИЯ ============

def promo_menu_content(owner):
    """Build the same parent menu for callbacks and text cancellation."""
    from trigger_manager import trigger_manager
    from datetime import datetime

    trigger_manager.cleanup_expired_promocodes(owner)

    active = trigger_manager.get_user_promocodes(owner)
    status = trigger_manager.get_user_trigger_status(owner)

    text = "🎫 <b>Промокоды и достижения</b>\n\n"
    from promo_reservations import open_reservation, manual_discount_status, archive_info
    pending = open_reservation(DB_PATH,owner)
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
            text += f"Срок действия: {escape(deadline[:10])}\n"
        text += "\n"
    if active:
        text += "🟢 <b>Ваши награды:</b>\n\n"
        for promo in active:
            days_left = (datetime.fromisoformat(promo['expires_at']) - datetime.now()).days
            if promo['discount_percent'] > 0:
                discount_text = f"{promo['discount_percent']}%"
            else:
                discount_text = f"{promo['discount_amount']}₽"
            text += f"📌 <b>{promo['code']}</b> — {discount_text} (ещё {days_left} дн.)\n"
        text += "\n💡 Нажмите «Мои промокоды» для управления\n\n"
    else:
        text += "📭 <b>У вас нет активных наград</b>\n\n"

    if status:
        text += "🏆 <b>Прогресс достижений:</b>\n\n"
        names = {
            'referrals': '👥 Рефералы',
            'purchases': '🛒 Покупки',
            'subscription_days': '📅 Дни подписки',
            'first_payment': '💳 Первая оплата'
        }
        for trigger_type, data in status.items():
            name = names.get(trigger_type, trigger_type)
            current = data['current']
            target = data['target']
            progress = min(int((current / target) * 100), 100)
            filled = progress // 10
            empty = 10 - filled
            bar = "█" * filled + "░" * empty
            status_icon = "✅" if data['is_completed'] else "⏳"
            text += f"{name} {status_icon}  {current}/{target}  <code>{bar}</code>  {progress}%\n"
        text += "\n"

    text += "ℹ️ <b>Как это работает?</b>\n"
    text += "• Выполняйте действия → получайте промокоды\n"
    text += "• Промокоды появляются в «Мои промокоды»\n"
    text += "• Срок действия промокода — 3 месяца\n"
    text += "• Каждый промокод можно использовать 1 раз\n\n"
    text += "💡 Приглашайте друзей и получайте бонусы!"

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🎫 Мои промокоды", callback_data="my_promocodes")],
        [types.InlineKeyboardButton(text="📁 Отложенный счёт со скидкой" if archived and archived["archived"] else "🧾 Ожидающий счёт со скидкой", callback_data="promo_pending")],
        [types.InlineKeyboardButton(text="🏆 Все достижения", callback_data="my_achievements")],
        [types.InlineKeyboardButton(text="🏷️ Ввести промокод", callback_data="profile_promocode")],
        [types.InlineKeyboardButton(text="📖 Как это работает", callback_data="achievements_help")],
        [types.InlineKeyboardButton(text="🔙 Назад в профиль", callback_data="back_to_profile")]
    ])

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
        text += "Выполняйте достижения и получайте скидки!"
        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="🔙 Назад", callback_data="promo_achievements")]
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
            text += f"📌 {promo['code']} ({discount_text}) — {promo['used_at'][:10]}\n"
        text += "\n"

    buttons.append([types.InlineKeyboardButton(text="🔙 Назад", callback_data="promo_achievements")])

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

    text = f"🎫 <b>Промокод</b>\n\n"
    text += f"📌 <b>{promo['code']}</b>\n"
    text += f"💰 Скидка: {discount_text}\n"
    text += f"⏳ Действует: {days_left} дн.\n\n"
    text += "При покупке сравнивается первая действующая награда и ручной промокод. Применяется большая скидка.\n"
    text += "⚠️ Промокоды не суммируются!"

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="К тарифам", callback_data="back_to_tariffs")],
        [types.InlineKeyboardButton(text="🔙 Назад", callback_data="my_promocodes")]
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


@router.callback_query(F.data == "my_achievements")
async def show_achievements(callback: types.CallbackQuery):
    """Все достижения (уровень 2)"""
    from trigger_manager import trigger_manager
    from datetime import datetime

    status = trigger_manager.get_user_trigger_status(callback.from_user.id)

    names = {
        'referrals': '👥 Рефералы',
        'purchases': '🛒 Покупки',
        'subscription_days': '📅 Дни подписки',
        'first_payment': '💳 Первая оплата'
    }
    descriptions = {
        'referrals': 'Приглашайте друзей по ссылке',
        'purchases': 'Оплачивайте подписки в боте',
        'subscription_days': 'Время с активной подпиской',
        'first_payment': 'Совершите первую покупку'
    }

    text = "🏆 <b>Достижения и бонусы</b>\n\n"
    text += f"🔄 Обновлено: {datetime.now().strftime('%H:%M:%S')}\n\n"

    if not status:
        text += "📋 <b>Доступные достижения:</b>\n\n"
        for key in ['referrals', 'purchases', 'subscription_days', 'first_payment']:
            text += f"{names[key]}\n"
            text += f"   {descriptions[key]}\n"
            text += f"   🎁 Награда: Промокод на скидку\n\n"
        text += "💡 Начните действовать, чтобы открыть достижения!"
        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="🔙 Назад", callback_data="promo_achievements")]
        ])
        await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
        await callback.answer()
        return

    text += "📊 <b>Ваш прогресс:</b>\n\n"

    for trigger_type, data in status.items():
        name = names.get(trigger_type, trigger_type)
        desc = descriptions.get(trigger_type, '')

        current = data['current']
        target = data['target']
        progress = min(int((current / target) * 100), 100)
        filled = progress // 10
        empty = 10 - filled
        bar = "█" * filled + "░" * empty
        status_icon = "✅" if data['is_completed'] else "⏳"

        text += f"<b>{name}</b> {status_icon}\n"
        text += f"   {desc}\n"
        text += f"   {current}/{target}  <code>{bar}</code>  {progress}%\n"

        if data.get('promocodes'):
            text += "   🎁 <b>Награды:</b>\n"
            for promo in data['promocodes']:
                if promo['discount_percent'] > 0:
                    text += f"      • {promo['code']} — {promo['discount_percent']}%\n"
                else:
                    text += f"      • {promo['code']} — {promo['discount_amount']}₽\n"
        else:
            if data['is_completed']:
                text += "   ✅ Все награды получены!\n"
        text += "\n"

    text += "ℹ️ <b>Как это работает?</b>\n"
    text += "1️⃣ Выполняйте действия из списка\n"
    text += "2️⃣ При достижении цели вы получаете промокод\n"
    text += "3️⃣ Промокод появляется в «🎫 Мои промокоды»\n"
    text += "4️⃣ Используйте промокод в любое время (срок 3 месяца)\n\n"
    text += "💡 Приглашайте друзей и получайте бонусы!"

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🔄 Обновить", callback_data="my_achievements")],
        [types.InlineKeyboardButton(text="🔙 Назад", callback_data="promo_achievements")]
    ])

    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "achievements_help")
async def achievements_help(callback: types.CallbackQuery):
    """Помощь по достижениям (уровень 2)"""
    text = """📖 <b>Система достижений и бонусов</b>

🎯 <b>Что это?</b>
Вы выполняете действия → получаете промокоды на скидки!

📋 <b>Доступные достижения:</b>

👥 <b>Рефералы</b>
Приглашайте друзей: 1, 3, 5, 10 → промокод

🛒 <b>Покупки</b>
Оплачивайте подписки: 1, 3, 5 → промокод

📅 <b>Дни подписки</b>
Будьте с нами: 7, 30, 90, 365 → промокод

💳 <b>Первая оплата</b>
Первая покупка → промокод

⚡ <b>Как это работает?</b>
1️⃣ Выполняйте действие
2️⃣ При достижении цели → промокод
3️⃣ Промокод в «🎫 Мои промокоды»
4️⃣ Используйте когда хотите

📌 <b>Важно!</b>
• Срок действия: 3 месяца
• Каждый промокод = 1 раз
• Вы сами решаете когда применить

💡 Чем больше активность → тем больше скидок!"""

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🔙 Назад", callback_data="promo_achievements")]
    ])

    await render_screen(callback.message, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


PROMO_PROMPT = (
    "🏷️ <b>Ввести промокод</b>\n\n"
    "Введите промокод, чтобы получить скидку на подписку.\n"
    "Промокоды действуют ограниченное время.\n\n"
    "✏️ Отправьте код промокода в этом чате.\n"
    "Или отправьте /cancel для отмены."
)


@router.callback_query(F.data == "profile_promocode")
async def profile_promocode(callback: types.CallbackQuery, state: FSMContext):
    if await state.get_state() is not None:
        await callback.answer("Сначала завершите текущий ввод.", show_alert=True)
        return
    if not is_current_screen(callback.message, getattr(callback.message, "message_id", None)):
        await callback.answer("Откройте актуальное меню промокодов.", show_alert=True)
        return
    result = await render_screen(callback.message, PROMO_PROMPT,
        reply_markup=get_back_keyboard("promo_achievements"), parse_mode="HTML")
    mid = getattr(result, "message_id", None)
    if not is_current_screen(callback.message, mid):
        await callback.answer("Не удалось открыть форму. Попробуйте ещё раз.", show_alert=True)
        return
    await state.set_data({FORM_SCREEN: mid})
    await state.set_state(EnterPromocode.waiting)
    await callback.answer()
