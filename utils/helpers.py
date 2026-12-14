"""
Вспомогательные функции для бота
"""
from runtime_config import DB_PATH
import hashlib
import sqlite3
import logging
from datetime import datetime

from xui_client import XUIClient
from server_manager import server_manager


def generate_short_email(telegram_id, username=None):
    """Генерирует короткий email для клиента"""
    if username:
        name_part = username[:15]
        name_part = ''.join(c for c in name_part if c.isalnum() or c == '_')
    else:
        name_part = str(telegram_id)

    if not name_part:
        name_part = str(telegram_id)

    hash_input = f"{telegram_id}_{datetime.now().timestamp()}"
    hash_short = hashlib.md5(hash_input.encode()).hexdigest()[:5]

    return f"user_{name_part}_{hash_short}"

def has_used_trial(telegram_id):
    from contextlib import closing
    from vpn_issue_journal import trial_used
    with closing(sqlite3.connect(DB_PATH)) as db:
        return trial_used(db,telegram_id)

def get_active_subscriptions(telegram_id):
    """Возвращает список активных подписок пользователя"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.id, s.tariff_id, s.xui_email, s.end_date, t.name
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.telegram_id = ? AND s.is_active = 1 AND (s.end_date = '' OR datetime(s.end_date) > datetime('now'))
        ORDER BY s.end_date DESC
    ''', (telegram_id,))
    subs = c.fetchall()
    conn.close()
    return subs

def get_user_balance(telegram_id):
    """Получает баланс пользователя"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT balance FROM users WHERE telegram_id = ?', (telegram_id,))
    result = c.fetchone()
    conn.close()
    return result[0] if result else 0

def create_vpn_client(telegram_id, tariff_id, days, traffic_gb, ip_limit, server_id=None):
    """Compatibility entry point for synchronous maintenance scripts."""
    import asyncio
    from services import vpn_service
    return asyncio.run(vpn_service.create_subscription(
        telegram_id=telegram_id, tariff_id=tariff_id, days=days, traffic_gb=traffic_gb,
        ip_limit=ip_limit, server_id=server_id))


def get_server_link(server_id, subid):
    """Получает ссылку для подписки с сервера"""
    sub_url = server_manager.get_server_sub_url(server_id)
    if not sub_url:
        sub_url = server_manager.get_sub_url_for_server(server_id)
        if not sub_url:
            raise ValueError("Subscription URL is not configured for this server")
    return f"{sub_url}{subid}"

def extend_subscription(subscription_id, days_to_add):
    """Compatibility entry point; all renewal checks live in the canonical service."""
    from subscription_renewal import renew_subscription
    try:
        end = renew_subscription(DB_PATH, subscription_id, days_to_add, None, XUIClient)
        return {"success": True, "new_end_date": end}
    except Exception as exc:
        logging.warning("Legacy renewal requires reconciliation: %s", type(exc).__name__)
        return {"success": False, "error": "Требуется сверка продления"}


def get_subscription_details(subscription_id):
    """Получает детали подписки"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT s.id, s.xui_email, s.end_date, t.name, s.xui_client_uid, 
               s.traffic_used_gb, s.tariff_id, s.start_date, s.telegram_id
        FROM subscriptions s
        JOIN tariffs t ON t.id = s.tariff_id
        WHERE s.id = ?
    ''', (subscription_id,))
    sub = c.fetchone()
    conn.close()
    return sub

def get_tariff_by_id(tariff_id, *, public_only=False):
    """Получает информацию о тарифе по ID"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    sql='SELECT id, name, price_rub, duration_days, traffic_gb, ip_limit FROM tariffs WHERE id = ?'
    if public_only:
        sql+=" AND is_active=1 AND lower(trim(name))<>'admin tariff' AND duration_days>0"
    c.execute(sql, (tariff_id,))
    tariff = c.fetchone()
    conn.close()
    return tariff

def get_user_by_telegram_id(telegram_id):
    """Получает информацию о пользователе"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, telegram_id, username, first_name, created_at, is_blocked, balance FROM users WHERE telegram_id = ?', (telegram_id,))
    user = c.fetchone()
    conn.close()
    return user

