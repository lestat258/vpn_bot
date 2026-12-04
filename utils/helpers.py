"""
Вспомогательные функции для бота
"""
from runtime_config import DB_PATH
import hashlib
import sqlite3
import logging
import json
from datetime import datetime, timedelta
from typing import Optional, Tuple, List, Dict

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

def find_subid_by_email(email):
    """Ищет subId клиента по email на всех активных серверах"""
    logging.info(f"🔍 Ищем subId для email: {email}")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, name, url, api_token FROM servers WHERE is_active = 1')
    servers = c.fetchall()
    conn.close()

    if not servers:
        logging.warning("⚠️ Нет активных серверов в БД")
        return None

    for server_id, server_name, url, api_token in servers:
        try:
            xui = XUIClient(url=url, api_token=api_token)
            inbounds = xui.get_inbounds()
            for inbound in inbounds:
                settings = inbound.get('settings')
                if isinstance(settings, str):
                    settings = json.loads(settings)
                for client in settings.get('clients', []):
                    if client.get('email') == email:
                        subid = client.get('subId')
                        if subid:
                            logging.info(f"✅ Найден subId {subid} на сервере {server_name}")
                            return subid
        except Exception as e:
            logging.error(f"❌ Ошибка на сервере {server_name}: {e}")

    return None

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
    """Продлевает подписку"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT end_date, xui_email FROM subscriptions WHERE id = ?', (subscription_id,))
    sub = c.fetchone()
    
    if not sub:
        conn.close()
        return {'success': False, 'error': 'Подписка не найдена'}
    
    end_date, xui_email = sub
    if not end_date:
        return None
    new_end_date = datetime.fromisoformat(end_date) + timedelta(days=days_to_add)
    
    c.execute('UPDATE subscriptions SET end_date = ? WHERE id = ?', (new_end_date.isoformat(), subscription_id))
    conn.commit()
    conn.close()
    
    # Обновляем в 3X-UI
    from xui_client import XUIClient
    server = server_manager.get_best_server()
    if server:
        xui = XUIClient(url=server['url'], api_token=server['api_token'])
        xui.update_client_expiry(xui_email, int(new_end_date.timestamp() * 1000))
    
    return {
        'success': True,
        'new_end_date': new_end_date
    }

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

def get_tariff_by_id(tariff_id):
    """Получает информацию о тарифе по ID"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, name, price_rub, duration_days, traffic_gb, ip_limit FROM tariffs WHERE id = ?', (tariff_id,))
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

def get_promocode_discount(user_id):
    """Получает скидку по промокоду для пользователя"""
    from database import get_setting
    promocode_data = get_setting(f'promocode_user_{user_id}')
    discount_percent = 0
    discount_amount = 0

    if promocode_data:
        try:
            parts = promocode_data.split('|')
            discount_percent = int(parts[0]) if len(parts) > 0 else 0
            discount_amount = float(parts[1]) if len(parts) > 1 else 0
        except:
            pass

    return discount_percent, discount_amount
