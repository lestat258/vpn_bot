from bot_text_defaults import DEFAULT_TEXTS
from customer_texts import render as customer_text
from runtime_config import DB_PATH
from screen_navigation import render_screen, render_command, render_home
from form_navigation import FORM_SCREEN, PROMO_STATE, current_form_input
from contextlib import closing
from subscription_renewal import expiry_presentation
from html import escape
from services.vpn_service import vpn_service
"""
Пользовательские хендлеры бота
"""
import logging
import sqlite3
from datetime import datetime, timedelta
from aiogram import Router, types, F, Bot
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext

from database import get_setting, set_setting
from keyboards import (
    get_main_keyboard,
    get_device_keyboard,
    get_tariffs_keyboard,
    get_admin_keyboard,
    get_back_keyboard,
    get_profile_keyboard
)
from states import (
    AddTariff,
    AddServer,
    EditText,
    SendMessageToUser,
    EnterPromocode,
    EditTariff,
    AdminDeposit,
    AdminWithdraw
)

router = Router()

ADMIN_ID = int(get_setting('admin_id') or 0)

# Временное хранилище для продления
renew_temp = {}
extend_temp = {}

# ============ СТАРТ ============

@router.message(CommandStart())
async def cmd_start(message: types.Message):
    from customer_texts import render as customer_text
    user = message.from_user

    ref_id = None
    if message.text and "ref_" in message.text:
        try:
            ref_id = int(message.text.split("ref_")[1])
        except:
            pass

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    # Проверяем, существует ли пользователь
    c.execute('SELECT telegram_id FROM users WHERE telegram_id = ?', (user.id,))
    existing = c.fetchone()

    is_new = not existing
    try:
        if is_new:
            c.execute(
                "INSERT INTO users (telegram_id, username, first_name) VALUES (?, ?, ?)",
                (user.id, user.username, user.first_name)
            )
        else:
            c.execute(
                "UPDATE users SET username = ?, first_name = ? WHERE telegram_id = ?",
                (user.username, user.first_name, user.id)
            )
        conn.commit()
    finally:
        conn.close()

    # Do not call referral_manager on a second SQLite connection while the
    # registration transaction is still uncommitted.
    if is_new and ref_id and ref_id != user.id:
        from referral import referral_manager
        try:
            referral_added = referral_manager.add_referral(user.id, ref_id)
        except Exception as exc:
            logging.exception("Failed to register referral for %s: %s", user.id, exc)
            referral_added = False

        if referral_added:
            try:
                await message.bot.send_message(
                    chat_id=ref_id,
                    text=customer_text(DB_PATH,"text_referral_new"),
                    parse_mode="HTML"
                )
            except Exception as exc:
                logging.info("Referral notification was not delivered: %s", exc)

    # A marketing start payload is separate from referral registration.
    parts=(message.text or "").split()
    if len(parts)==2 and parts[1].startswith("m_") and getattr(getattr(message,"chat",None),"type",None)=="private":
        from handlers.payments import show_campaign_offer
        await show_campaign_offer(message,parts[1])
        return

    from bot_emoji_style import normalize_template
    welcome_text = normalize_template(get_setting('text_welcome') or DEFAULT_TEXTS['text_welcome'])

    # The welcome itself carries the permanent keyboard. Do not send a
    # second service message or a redundant inline main-menu button.
    await render_home(message,welcome_text, welcome_banner=True,
                      keyboard=get_main_keyboard(message.from_user.id),
                      parse_mode="HTML", disable_web_page_preview=True)

@router.callback_query(F.data == "start_menu")
async def start_menu(callback: types.CallbackQuery):
    await render_screen(callback.message, 
        "Главное меню:",
        reply_markup=get_main_keyboard(callback.from_user.id),
        parse_mode="HTML",
        disable_web_page_preview=True
    )
    await callback.answer()

# ============ ОСНОВНЫЕ КНОПКИ ============

@router.callback_query(F.data == "paid_key_guide")
async def paid_key_guide(callback: types.CallbackQuery):
    await callback.answer()
    from bot_emoji_style import normalize_template
    text = normalize_template(get_setting('text_install_vpn') or DEFAULT_TEXTS['text_install_vpn'])
    await render_screen(callback.message,text,reply_markup=get_device_keyboard(),parse_mode="HTML",disable_web_page_preview=True)


@router.message(Command("install"))
@router.message(F.text == "Установить VPN")
@router.message(F.text == "📥 Установить VPN")
async def install_vpn(message: types.Message):
    from bot_emoji_style import normalize_template
    text = normalize_template(get_setting('text_install_vpn') or DEFAULT_TEXTS['text_install_vpn'])
    await render_command(message,text, keyboard=get_main_keyboard(message.from_user.id), reply_markup=get_device_keyboard(), parse_mode="HTML", disable_web_page_preview=True)

@router.message(Command("buy"))
@router.message(F.text == "Купить ключ")
@router.message(F.text == "💳 Купить ключ")
@router.message(F.text == "📋 Купить ключ")
async def buy_key(message: types.Message):
    """Кнопка 'Купить ключ' — показывает тарифы"""
    await render_command(message,customer_text(DB_PATH,"text_choose_tariff"), keyboard=get_main_keyboard(message.from_user.id), reply_markup=get_tariffs_keyboard(telegram_id=message.from_user.id), parse_mode="HTML")

@router.message(Command("help"))
@router.message(Command("faq"))
@router.message(F.text == "Вопросы")
@router.message(F.text == "❓ Вопросы")
async def faq(message: types.Message):
    from bot_emoji_style import normalize_template
    faq_text = normalize_template(get_setting('text_faq') or DEFAULT_TEXTS['text_faq'])

    kb = get_back_keyboard("back_to_main")
    await render_command(message,faq_text, keyboard=get_main_keyboard(message.from_user.id), reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)

@router.message(Command("referral"))
@router.message(F.text == "Пригласить друга")
@router.message(F.text == "🎁 Пригласить друга")
async def invite_friend(message: types.Message):
    from referral_screen import screen
    username=(await message.bot.get_me()).username
    text,kb=screen(DB_PATH,message.from_user.id,username,"main")
    await render_command(message,text,keyboard=get_main_keyboard(message.from_user.id),
                         reply_markup=kb,parse_mode="HTML",disable_web_page_preview=True)


@router.callback_query(F.data.in_({"referral_main","referral_levels","referral_history","referral_spend","referral_primary"}))
async def referral_section(callback: types.CallbackQuery):
    from referral_screen import screen
    username=(await callback.bot.get_me()).username
    text,kb=screen(DB_PATH,callback.from_user.id,username,callback.data.removeprefix("referral_"))
    await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML",disable_web_page_preview=True)
    await callback.answer()


@router.callback_query(F.data.startswith("referral_primary_set:"))
async def referral_primary_set(callback: types.CallbackQuery):
    import time
    import asyncio
    from referral_redemption import select_primary
    from referral_screen import screen
    try:
        sid=int(callback.data.split(":",1)[1])
        await asyncio.to_thread(select_primary,DB_PATH,callback.from_user.id,sid,time.time_ns()//1000000)
    except (sqlite3.Error,ValueError,TypeError):
        await callback.answer("Ключ недоступен или требуется сверка. Обновите выбор.",show_alert=True)
        page="primary"
    else:
        await callback.answer("Основной ключ сохранён")
        page="spend"
    username=(await callback.bot.get_me()).username
    text,kb=screen(DB_PATH,callback.from_user.id,username,page)
    await render_screen(callback.message,text,reply_markup=kb,parse_mode="HTML",disable_web_page_preview=True)


@router.message(Command("admin"))
@router.message(F.text == "Админ-панель")
@router.message(F.text == "⚙️ Админ-панель")
@router.message(F.text == "🔧 Админ-панель")
async def admin_panel_button(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        from screen_navigation import technical_notice
        await technical_notice(message,"⛔ Доступ запрещён",disable_web_page_preview=True)
        return
    await render_command(message,
        "⚙️ <b>Админ-панель</b>\n\nВыберите раздел для управления:",
        keyboard=get_main_keyboard(message.from_user.id),
        reply_markup=get_admin_keyboard(),
        parse_mode="HTML"
    )

@router.message(F.text == "/menu")
async def refresh_menu(message: types.Message):
    await render_home(message,"Главное меню VPN4US",
                      keyboard=get_main_keyboard(message.from_user.id))

# ============ ОБРАБОТКА УСТРОЙСТВ ============

@router.callback_query(lambda c: c.data.startswith("device_") and not c.data.startswith("select_device_"))
async def device_instruction(callback: types.CallbackQuery):
    logging.info(f"=== DEVICE INSTRUCTION: {callback.data} ===")

    device = callback.data.removeprefix("device_")
    await render_install_choices(callback, device)


@router.callback_query(F.data.startswith("install_select_"))
async def install_select_back(callback: types.CallbackQuery):
    await render_install_choices(callback, callback.data.removeprefix("install_select_"), force_select=True)


async def render_install_choices(callback, device, *, force_select=False):
    from customer_texts import render as customer_text
    device_names = {
        'android': 'Android',
        'ios': 'iOS',
        'windows': 'Windows',
        'macos': 'macOS'
    }
    if device not in device_names:
        await callback.answer("Неизвестное устройство", show_alert=True)
        return
    device_name = device_names[device]

    # Получаем все активные подписки пользователя
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.id, s.xui_email, s.end_date, t.name, s.xui_client_uid
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.telegram_id = ? AND s.is_active = 1 AND (s.end_date = '' OR datetime(s.end_date) > datetime('now'))
        ORDER BY s.end_date DESC
    ''', (callback.from_user.id,))
    subs = c.fetchall()
    conn.close()

    if not subs:
        await render_screen(callback.message, 
            customer_text(DB_PATH,"text_install_no_key"),
            reply_markup=get_tariffs_keyboard(telegram_id=callback.from_user.id),
            parse_mode="HTML"
        )
        await callback.answer()
        return

    # Если подписка одна - сразу показываем инструкцию
    if len(subs) == 1 and not force_select:
        sub_id, email, end_date, tariff_name, xui_client_uid = subs[0]
        await show_instruction_for_key(callback, device, device_name, sub_id, email, tariff_name, xui_client_uid)
        return

    # Если несколько подписок - показываем выбор
    buttons = []
    for sub in subs:
        sub_id, email, end_date, tariff_name, xui_client_uid = sub
        from subscription_renewal import key_button_label
        buttons.append([types.InlineKeyboardButton(
            text=key_button_label(email,end_date),
            callback_data=f"select_device_{device}_{sub_id}"
        )])

    buttons.append([types.InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_devices")])

    kb = types.InlineKeyboardMarkup(inline_keyboard=buttons)

    await render_screen(callback.message, 
        customer_text(DB_PATH,"text_install_choose_key",device=device_name),
        reply_markup=kb,
        parse_mode="HTML"
    )
    await callback.answer()

def owned_install_key(owner, sub_id):
    from contextlib import closing
    with closing(sqlite3.connect(DB_PATH)) as db:
        return db.execute("""
            SELECT s.xui_email,s.end_date,t.name,s.xui_client_uid
            FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id
            WHERE s.id=? AND s.telegram_id=? AND s.is_active=1
              AND (s.end_date='' OR datetime(s.end_date)>datetime('now'))
        """,(sub_id,owner)).fetchone()


@router.callback_query(F.data.startswith("install_key_"))
async def install_key_platforms(callback: types.CallbackQuery):
    try:
        raw=callback.data.removeprefix("install_key_")
        if not raw.isascii() or not raw.isdigit() or not 1<=len(raw)<=19 or not 0<int(raw)<2**63:
            raise ValueError
        sid=int(raw)
    except ValueError:
        await callback.answer("Некорректный выбор",show_alert=True)
        return
    sub=owned_install_key(callback.from_user.id,sid)
    if not sub:
        await render_screen(callback.message,"Действующий ключ не найден. Проверьте раздел «Мои ключи».",
                            reply_markup=get_back_keyboard("my_keys"),parse_mode="HTML")
        await callback.answer()
        return
    buttons=[[types.InlineKeyboardButton(text=label,callback_data=f"install_platform_{device}_{sid}")]
             for device,label in (("android","🤖 Android"),("ios","🍎 iOS"),("windows","💻 Windows"),("macos","🍎 macOS"))]
    buttons.append([types.InlineKeyboardButton(text="⬅️ К карточке ключа",callback_data=f"key_{sid}")])
    from subscription_renewal import display_key_name
    _, expiry, _ = expiry_presentation(sub[1])
    await render_screen(callback.message,f"📥 <b>Установка ключа</b>\n\nКлюч: {escape(display_key_name(sub[0]))}\nСрок: {expiry}\nВыберите платформу:",
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("install_platform_"))
async def install_key_platform_selected(callback: types.CallbackQuery):
    names={"android":"Android","ios":"iOS","windows":"Windows","macos":"macOS"}
    try:
        device,raw=callback.data.removeprefix("install_platform_").split("_")
        if device not in names or not raw.isascii() or not raw.isdigit() or not 1<=len(raw)<=19 or not 0<int(raw)<2**63:
            raise ValueError
        sid=int(raw)
    except ValueError:
        await callback.answer("Некорректный выбор",show_alert=True)
        return
    sub=owned_install_key(callback.from_user.id,sid)
    if not sub:
        await render_screen(callback.message,"Действующий ключ не найден. Проверьте раздел «Мои ключи».",
                            reply_markup=get_back_keyboard("my_keys"),parse_mode="HTML")
        await callback.answer()
        return
    email,_,tariff,uid=sub
    await show_instruction_for_key(callback,device,names[device],sid,email,tariff,uid,back_to=f"install_key_{sid}")


@router.callback_query(F.data.startswith("select_device_"))
async def device_key_selected(callback: types.CallbackQuery):
    """Обработчик выбора ключа для устройства"""
    logging.info(f"=== DEVICE KEY SELECTED: {callback.data} ===")

    try:
        _, _, device, raw_id = callback.data.split("_")
        sub_id = int(raw_id)
        if device not in ("android", "ios", "windows", "macos") or sub_id <= 0:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный выбор", show_alert=True)
        return

    device_names = {
        'android': 'Android',
        'ios': 'iOS',
        'windows': 'Windows',
        'macos': 'macOS'
    }
    device_name = device_names.get(device, device)

    # Получаем данные подписки
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.xui_email, s.end_date, t.name, s.xui_client_uid
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.id = ? AND s.telegram_id = ?
          AND s.is_active = 1 AND (s.end_date = '' OR datetime(s.end_date) > datetime('now'))
    ''', (sub_id, callback.from_user.id))
    sub = c.fetchone()
    conn.close()

    if not sub:
        await render_screen(callback.message, "❌ Подписка не найдена", 
                            reply_markup=get_back_keyboard(f"install_select_{device}"), parse_mode="HTML")
        await callback.answer()
        return

    email, end_date, tariff_name, xui_client_uid = sub

    await show_instruction_for_key(callback, device, device_name, sub_id, email, tariff_name, xui_client_uid,
                                   back_to=f"install_select_{device}")

async def show_instruction_for_key(callback, device, device_name, sub_id, email, tariff_name, xui_client_uid,
                                   *, back_to="back_to_devices"):
    """Показывает инструкцию для выбранного ключа с возвратом в исходный экран."""
    from customer_texts import render as customer_text
    from bot_emoji_style import normalize_template

    instructions = {
        'android': get_setting('text_android_instruction') or DEFAULT_TEXTS['text_android_instruction'],
        'ios': get_setting('text_ios_instruction') or DEFAULT_TEXTS['text_ios_instruction'],
        'windows': get_setting('text_windows_instruction') or DEFAULT_TEXTS['text_windows_instruction'],
        'macos': get_setting('text_macos_instruction') or DEFAULT_TEXTS['text_macos_instruction']
    }

    # The source of truth is the subscription's stored URL, not a random
    # "best" server. Never invent or reconstruct links on a shared panel.
    link = await vpn_service.get_subscription_link(sub_id)
    if not isinstance(link, str) or not link.startswith("https://"):
        await render_screen(callback.message, 
            customer_text(DB_PATH,"text_install_missing_link"),
            reply_markup=get_back_keyboard(back_to),parse_mode="HTML",
        )
        await callback.answer()
        return

    text = normalize_template(instructions.get(device, instructions['android']))
    # Older configured instructions may still reference the removed deep link.
    text = text.replace("Нажмите «Добавить в 1 клик» ниже",
                        "Скопируйте ссылку ниже и добавьте подписку в Incy")
    text = f"📦 <b>Тариф: {escape(tariff_name)}</b>\n\n" + text

    if device in ('windows', 'macos'):
        text += f"\n\n🔗 <b>Ваша ссылка:</b>\n<code>{escape(link)}</code>"
        download = "https://github.com/INCY-DEV/incy-platforms" if device == "windows" else "https://apps.apple.com/us/app/incy/id6756943388"
        kb = types.InlineKeyboardMarkup(inline_keyboard=[
            [types.InlineKeyboardButton(text="📥 Скачать Incy", url=download)],
            [types.InlineKeyboardButton(text="⬅️ Назад", callback_data=back_to)]
        ])
    else:
        if device == 'ios':
            app_store_link = "https://apps.apple.com/ru/app/incy-connect/id6821720827"
            button_text = "📥 Incy Connect (App Store РФ, аналог)"
        else:
            app_store_link = "https://play.google.com/store/apps/details?id=llc.itdev.incy&pcampaignid=web_share"
            button_text = "📥 Скачать Incy (Google Play)"

        text += f"\n\n🔗 <b>Ваша ссылка для подключения:</b>\n<code>{escape(link)}</code>"
        text += "\n\n👆 Коснитесь ссылки, чтобы скопировать её в буфер обмена"

        from connect_import import launch_url
        buttons=[]
        if get_setting("connect_import_enabled") == "true":
            url=launch_url(link,device)
            if url:
                text += "\n\n⚡ Нажмите «Установка в 1 клик» и выберите установленный VPN-клиент."
                buttons.append([types.InlineKeyboardButton(text="⚡ Установка в 1 клик",url=url)])
        buttons.append([types.InlineKeyboardButton(text=button_text, url=app_store_link)])
        if device == "ios":
            buttons.append([types.InlineKeyboardButton(text="📥 Оригинальный Incy (App Store)", url="https://apps.apple.com/us/app/incy/id6756943388")])
        buttons.append([types.InlineKeyboardButton(text="⬅️ Назад", callback_data=back_to)])
        kb = types.InlineKeyboardMarkup(inline_keyboard=buttons)

    await render_screen(callback.message, 
        text,
        reply_markup=kb,
        parse_mode="HTML",
        disable_web_page_preview=True
    )
    await callback.answer()

@router.callback_query(F.data == "back_to_devices")
async def back_to_devices(callback: types.CallbackQuery):
    """Возврат к выбору устройства"""
    from bot_emoji_style import normalize_template
    await render_screen(callback.message, 
        normalize_template(get_setting("text_install_vpn") or DEFAULT_TEXTS["text_install_vpn"]),
        reply_markup=get_device_keyboard(),
        parse_mode="HTML"
    )
    await callback.answer()

@router.callback_query(F.data == "back_to_keys_from_install")
async def back_to_keys_from_install(callback: types.CallbackQuery):
    """У старой кнопки нет данных об устройстве; возвращаем в установку."""
    await back_to_devices(callback)

@router.callback_query(F.data == "back_to_main")
async def back_to_main(callback: types.CallbackQuery):
    """Возврат в главное меню"""
    await render_screen(callback.message, 
        "Главное меню:",
        reply_markup=get_main_keyboard(callback.from_user.id),
        parse_mode="HTML"
    )
    await callback.answer()

# ============ ОБРАБОТКА ПРОМОКОДОВ (ИСПРАВЛЕНА) ============

async def promo_input_error(message, state, error):
    from handlers.profile import PROMO_PROMPT
    from form_navigation import cancel_form_keyboard
    result = await render_command(message, error + "\n\n" + PROMO_PROMPT,
        reply_markup=cancel_form_keyboard("promo_achievements"), parse_mode="HTML")
    mid = getattr(result, "message_id", None)
    if mid is not None:
        await state.update_data({FORM_SCREEN: mid})


@router.message(EnterPromocode.waiting)
async def process_promocode_input(message: types.Message, state: FSMContext):
    if not await current_form_input(message, state, PROMO_STATE):
        await state.clear()
        from screen_navigation import technical_notice
        await technical_notice(message,"Ввод завершён. Откройте промокоды заново.")
        return
    code = (message.text or "").strip().upper()
    if code.startswith("/") or code in ("ОТМЕНА", "CANCEL"):
        from handlers.profile import promo_menu_content
        await state.clear()
        text, kb = promo_menu_content(message.from_user.id)
        await render_command(message, "Ввод промокода отменён.\n\n" + text,
                             reply_markup=kb, parse_mode="HTML", clean_cancel=True)
        return

    # Activation claims the code quota, payment consumes the discount.
    owner = message.from_user.id
    error = None
    discount_text = None
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        from promo_reservations import has_open, expire_manual_grant, save_manual_grant, _unexpired
        from promo_first_purchase import policy_for, first_purchase_reason
        expire_manual_grant(conn,owner)
        c = conn.cursor()
        if has_open(conn,owner):
            error = "❌ Сначала завершите ожидающий счёт со скидкой."
        elif c.execute("SELECT 1 FROM settings WHERE key=? AND value<>''", (f"promocode_user_{owner}",)).fetchone():
            error = "❌ У вас уже есть активированный ручной промокод."
        c.execute("""
            SELECT id, discount_percent, discount_amount, valid_until, max_uses, used_count
            FROM promocodes WHERE code = ? AND is_active = 1 AND trigger_type = 'manual'
        """, (code,))
        promo = c.fetchone()
        if error is not None:
            pass
        elif not promo:
            error = "❌ Промокод не найден или неактивен"
        else:
            pid, percent, amount, valid_until, max_uses, used_count = promo
            if valid_until and not _unexpired(valid_until):
                error = "❌ Срок действия промокода истёк"
            elif policy_for(conn,pid) is not None and (reason:=first_purchase_reason(conn,owner)):
                error = ("Этот промокод действует только на первую покупку."
                         if reason=="paid" else
                         "Для применения промокода завершите или отмените предыдущий заказ. Если его состояние неизвестно, обратитесь в поддержку.")
            elif used_count >= max_uses:
                error = "❌ Промокод уже использован максимальное количество раз"
            elif c.execute("SELECT id FROM promocode_uses WHERE promocode_id=? AND user_id=?", (pid, owner)).fetchone():
                error = "❌ Вы уже использовали этот промокод"
            elif percent > 0:
                value, discount_text = f"{percent}|0", f"{percent}%"
            elif amount > 0:
                value, discount_text = f"0|{amount}", f"{amount} ₽"
            else:
                error = "❌ Промокод не содержит скидку"
            if error is None:
                c.execute("INSERT INTO promocode_uses (promocode_id,user_id) VALUES (?,?)", (pid, owner))
                c.execute("UPDATE promocodes SET used_count=used_count+1 WHERE id=?", (pid,))
                c.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)",
                          (f"promocode_user_{owner}", value))
                save_manual_grant(conn,owner,pid,value,valid_until)
    if error is not None:
        await promo_input_error(message, state, error)
        return
    await state.clear()
    await render_command(message,
        f"✅ <b>Промокод активирован!</b>\n\n🏷️ Скидка: <b>{discount_text}</b>",
        reply_markup=get_back_keyboard("promo_achievements"), parse_mode="HTML")
