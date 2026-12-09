from runtime_config import DB_PATH
from date_display import display_date
from admin_form_navigation import begin as form_begin, finish as form_finish
from admin_form_navigation import callback_is_current, private_admin, SKIP_TOKEN, FORM_SCREEN
from screen_navigation import render_screen
from html import escape
import logging
import sqlite3
import asyncio
from datetime import datetime
from aiogram import types, F
from aiogram.fsm.context import FSMContext
from database import get_setting, set_setting
from keyboards import get_back_keyboard
from states import EditText
from .admin_registry import ADMIN_ID, router, extend_temp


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
        f"<b>Редактирование текста</b>\nШаг 1 из 1\n\nПоле: {escape(ADMIN_TEXT_FIELDS[field])}\nНовый текст: —\n\nТекущий текст:\n{escape(preview)}\n\nОтправьте новый текст полностью. Поддерживается HTML.\nПропустить — сохранить текущий текст.",
        fields={"field":field})


@router.callback_query(F.data.startswith("admin_text_skip_"))
async def edit_text_skip(callback: types.CallbackQuery,state: FSMContext):
    fields=await state.get_data()
    if (await state.get_state()!=EditText.waiting.state
            or not private_admin(callback,ADMIN_ID) or not callback_is_current(callback)
            or fields.get(FORM_SCREEN)!=getattr(callback.message,"message_id",None)
            or callback.data!=fields.get(SKIP_TOKEN)):
        await callback.answer("Кнопка устарела.",show_alert=True)
        return
    await form_finish(callback.message,state,"Текущий текст сохранён без изменений.",callback=callback)
    await callback.answer()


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
