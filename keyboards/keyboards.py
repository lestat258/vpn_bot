"""
Все клавиатуры для бота
"""
from runtime_config import DB_PATH
from date_display import display_date
from subscription_renewal import expiry_presentation
import sqlite3
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
from datetime import datetime


def get_main_keyboard(telegram_id=None):
    """Главная клавиатура"""
    buttons = [
        [KeyboardButton(text="👤 Профиль"), KeyboardButton(text="💳 Купить ключ")],
        [KeyboardButton(text="🎁 Пригласить друга"), KeyboardButton(text="❓ Вопросы")],
        [KeyboardButton(text="📥 Установить VPN")],
    ]
    if telegram_id:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        try:
            c.execute('SELECT is_admin FROM users WHERE telegram_id = ?', (telegram_id,))
            row = c.fetchone()
            is_admin = row[0] == 1 if row else False
        except sqlite3.OperationalError:
            from database import get_setting
            admin_id = int(get_setting('admin_id') or 0)
            is_admin = (telegram_id == admin_id)
        conn.close()
        
        if is_admin:
            buttons.append([KeyboardButton(text="⚙️ Админ-панель")])
    
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True, is_persistent=True, one_time_keyboard=False)

def get_device_keyboard():
    """Клавиатура выбора устройства"""
    buttons = [
        [InlineKeyboardButton(text="🤖 Android", callback_data="device_android")],
        [InlineKeyboardButton(text="🍎 iOS", callback_data="device_ios")],
        [InlineKeyboardButton(text="💻 Windows", callback_data="device_windows")],
        [InlineKeyboardButton(text="🍎 macOS", callback_data="device_macos")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_main")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_tariffs_keyboard(subscription_id=None):
    """Клавиатура выбора тарифа"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    query = "SELECT id, name, price_rub, duration_days FROM tariffs WHERE is_active = 1 AND lower(trim(name)) <> 'admin tariff'"
    if subscription_id is not None:
        query += ' AND price_rub>0 AND duration_days>0'
    if subscription_id is None and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        trial=c.execute("SELECT value FROM settings WHERE key='trial_tariff_id'").fetchone()
        if trial:
            query += " AND (price_rub>0 OR (id=CAST((SELECT value FROM settings WHERE key='trial_tariff_id') AS INTEGER) AND price_rub=0 AND duration_days=3 AND traffic_gb=20 AND ip_limit=10))"
    c.execute(query + ' ORDER BY price_rub')
    tariffs = c.fetchall()
    conn.close()

    buttons = []
    for t in tariffs:
        buttons.append([InlineKeyboardButton(
            text=(f"🎁 {t[1]} — бесплатно / {t[3]} дн." if t[2]==0 else f"📦 {t[1]} — {t[2]:.0f} ₽ / {t[3]} дн."),
            callback_data=(f"tariff_{t[0]}" if subscription_id is None
                           else f"extend_tariff_{t[0]}_{subscription_id}")
        )])
    buttons.append([InlineKeyboardButton(text="⬅️ Назад",
        callback_data=("back_to_main" if subscription_id is None else f"key_{subscription_id}"))])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_admin_keyboard():
    """Админ-клавиатура"""
    buttons = [
        [InlineKeyboardButton(text="⚙️ Настройки бота", callback_data="admin_settings_menu")],
        [InlineKeyboardButton(text="👥 Пользователи", callback_data="admin_users")],
        [InlineKeyboardButton(text="🔁 Синхронизация", callback_data="admin_sync_menu")],
        [InlineKeyboardButton(text="🔄 Проверить обновления", callback_data="admin_check_updates")],
        [InlineKeyboardButton(text="🗄️ Бэкап", callback_data="admin_backup_menu")],
        [InlineKeyboardButton(text="📢 Рассылка промокодов", callback_data="admin_broadcast_promo")],
        [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back_to_main")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_keys_keyboard(telegram_id):
    """Клавиатура списка ключей"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''SELECT s.id, s.xui_email, s.end_date, t.name
                 FROM subscriptions s
                 JOIN tariffs t ON t.id = s.tariff_id
                 WHERE s.telegram_id = ? AND s.is_active = 1
                 ORDER BY s.end_date DESC''', (telegram_id,))
    subs = c.fetchall()
    conn.close()

    buttons = []
    for sub in subs:
        sub_id, email, end_date, tariff_name = sub
        current, date_label, _ = expiry_presentation(end_date)
        status = "✅" if current else "❌"
        term = f"{'до' if current else 'истёк'} {date_label}" if end_date else date_label
        buttons.append([InlineKeyboardButton(
            text=f"{status} {tariff_name} ({term})",
            callback_data=f"key_{sub_id}"
        )])
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_profile")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_user_list_keyboard(listing=None):
    from admin_user_list import load_users

    if listing is None:
        listing = load_users(DB_PATH, page_size=12)
    status, page, pages = listing["selected"], listing["page"], listing["pages"]
    labels = (("all", "Все"), ("active", "С подпиской"), ("inactive", "Без активной"),
              ("expired", "Истекли"), ("blocked", "Заблокированы"))
    filters = [InlineKeyboardButton(
        text=("✓ " if slug == status else "") + label,
        callback_data=f"admin_users:{slug}:1",
    ) for slug, label in labels]
    buttons = [filters[:2], filters[2:]]
    for _, telegram_id, _, first_name, *_ in listing["users"]:
        display_name = (first_name or str(telegram_id))[:44]
        buttons.append([InlineKeyboardButton(
            text=f"👤 {display_name} ({telegram_id})",
            callback_data=f"user_{telegram_id}:{status}:{page}",
        )])
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"admin_users:{status}:{page-1}"))
    if page < pages:
        nav.append(InlineKeyboardButton(text="Далее ➡️", callback_data=f"admin_users:{status}:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="⬅️ В админ-меню", callback_data="admin_back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_user_action_keyboard(telegram_id, *, return_to="admin_users"):
    """Клавиатура карточки пользователя"""
    buttons = [
        [InlineKeyboardButton(text="🔑 Ключи", callback_data=f"user_list_keys_{telegram_id}")],
        [InlineKeyboardButton(text="💬 Написать", callback_data=f"user_send_message_{telegram_id}")],
        [InlineKeyboardButton(text="💰 Баланс", callback_data=f"user_balance_{telegram_id}")],
        [InlineKeyboardButton(text="🚫 Заблокировать", callback_data=f"user_block_{telegram_id}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=return_to)]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_confirmation_keyboard(callback_data_yes, callback_data_no):
    """Клавиатура подтверждения"""
    buttons = [
        [InlineKeyboardButton(text="✅ Да", callback_data=callback_data_yes)],
        [InlineKeyboardButton(text="❌ Нет", callback_data=callback_data_no)]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_back_keyboard(callback_data):
    """Клавиатура с кнопкой назад"""
    buttons = [[InlineKeyboardButton(text="⬅️ Назад", callback_data=callback_data)]]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_profile_keyboard(has_promocodes=True):
    """Клавиатура профиля"""
    kb_buttons = [
        [InlineKeyboardButton(text="🔑 Мои ключи", callback_data="my_keys")],
        [InlineKeyboardButton(text="💰 Баланс и автопродление", callback_data="balance_auto_renew")],
        [InlineKeyboardButton(text="🎫 Промокоды", callback_data="promo_achievements")],
    ]
    kb_buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_main")])
    return InlineKeyboardMarkup(inline_keyboard=kb_buttons)

def get_user_keys_admin_keyboard(user_id):
    """Клавиатура списка ключей для админа"""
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

    buttons = []
    for s in subs:
        sub_id, tariff_name, end_date, is_active = s
        status = "✅" if is_active else "❌"
        date_str = display_date(end_date, "∞")
        buttons.append([InlineKeyboardButton(
            text=f"{status} {tariff_name} (до {date_str})",
            callback_data=f"admin_key_detail_{sub_id}"
        )])
    buttons.append([InlineKeyboardButton(text="➕ Добавить ключ", callback_data=f"user_add_key_{user_id}")])
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"user_back_to_{user_id}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_key_detail_keyboard(sub_id, user_id):
    """Клавиатура деталей ключа"""
    buttons = [
        [InlineKeyboardButton(text="🔄 Продлить", callback_data=f"admin_extend_key_{sub_id}")],
        [InlineKeyboardButton(text="🗑️ Удалить ключ", callback_data=f"admin_delete_key_confirm_{sub_id}|{user_id}")],
        [InlineKeyboardButton(text="⬅️ Назад к ключам", callback_data=f"user_list_keys_{user_id}")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_auto_renew_keyboard(subscription_id, is_enabled):
    """Клавиатура для управления автопродлением"""
    status_text = "✅ Включено" if is_enabled else "❌ Выключено"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"🔄 Автопродление: {status_text}",
            callback_data=f"toggle_auto_renew_{subscription_id}"
        )]
    ])
