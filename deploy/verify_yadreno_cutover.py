"""Compare a fresh YadrenoVPN import with the prepared VPN4US database."""

import argparse
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import httpx

from deploy.rehearse_yadreno_import import (
    ImportBlocked, index_clients, index_traffic_expiry, open_readonly, rehearse,
)
from encryption import EncryptionManager
from payment_mode import require_key
from runtime_config import DB_PATH

SOURCE = "/root/YadrenoVPN/database/vpn_bot.db"
PANEL = "/etc/x-ui/x-ui.db"
CANCELED = {96, 118, 173, 185}
LOCAL_PENDING = {110, 111, 122, 144, 172}
TRIAL_PENDING = {103, 108}


def same_rows(expected, actual, label, query):
    expected_rows = [tuple(row) for row in expected.execute(query)]
    actual_rows = [tuple(row) for row in actual.execute(query)]
    if expected_rows != actual_rows:
        raise ImportBlocked(
            f"{label}: из свежей базы {len(expected_rows)}, подготовлено {len(actual_rows)}. "
            "Данные изменились после пробного импорта."
        )


def compare(source, panel, baseline, target):
    with closing(sqlite3.connect(":memory:")) as fresh:
        baseline.backup(fresh)
        fresh.execute("PRAGMA foreign_keys=ON")
        if rehearse(source, fresh, index_clients(panel), index_traffic_expiry(panel)):
            raise ImportBlocked("Есть подписки с непроверенным сроком.")
        same_rows(fresh, target, "Пользователи",
                  "SELECT telegram_id,username,first_name,referrer_id,balance,is_blocked,created_at FROM users ORDER BY telegram_id")
        same_rows(fresh, target, "Подписки", """
            SELECT id,telegram_id,tariff_id,xui_client_uid,xui_email,start_date,end_date,
                   xui_subid,server_id,is_active FROM subscriptions ORDER BY id
        """)
        same_rows(fresh, target, "Inbound",
                  "SELECT subscription_id,server_id,inbound_id FROM subscription_inbound_memberships ORDER BY 1,2,3")
        same_rows(fresh, target, "Пробные активации",
                  "SELECT telegram_id,tariff_id,state FROM trial_claims ORDER BY telegram_id")
        same_rows(fresh, target, "История платежей", """
            SELECT payment_id,telegram_id,tariff_id,amount_rub,status,created_at,origin FROM payments
            WHERE payment_id NOT LIKE 'yadreno-verified-canceled:%' ORDER BY payment_id
        """)
        same_rows(fresh, target, "Тарифы",
                  "SELECT id,name,price_rub,duration_days,traffic_gb,ip_limit FROM tariffs ORDER BY id")
        return dict(fresh.execute("SELECT name, id FROM tariffs GROUP BY name HAVING count(*)=1"))


def confirmed_rows(source, shop, secret, tariff_ids):
    pending = {row[0] for row in source.execute("SELECT id FROM payments WHERE status='pending'")}
    trials = {row[0] for row in source.execute("""
        SELECT id FROM payments WHERE status='paid' AND fulfillment_status<>'completed'
          AND purpose='trial'
    """)}
    unpaid = {row[0] for row in source.execute("""
        SELECT id FROM payments WHERE status='paid' AND coalesce(fulfillment_status,'')<>'completed'
    """)}
    if pending != CANCELED | LOCAL_PENDING or trials != TRIAL_PENDING or unpaid != trials:
        raise ImportBlocked("Список незавершённых заказов изменился. Нужна свежая сверка.")
    rows = source.execute("""
        SELECT p.id,p.order_id,u.telegram_id,t.name,p.payable_amount_minor,p.base_currency,
               p.created_at,o.provider_payment_id
        FROM payments p JOIN users u ON u.id=p.user_id JOIN tariffs t ON t.id=p.tariff_id
        JOIN payment_provider_orders o ON o.order_id=p.order_id
        WHERE p.status='pending' AND o.provider_id='yookassa_qr'
          AND trim(coalesce(o.provider_payment_id,''))<>''
    """).fetchall()
    if len(rows) != len(CANCELED) or {row[0] for row in rows} != CANCELED:
        raise ImportBlocked("Появились другие ожидающие платежи ЮKassa.")
    output = []
    with httpx.Client(auth=(shop, secret), timeout=6,
                      trust_env=False, follow_redirects=False) as client:
        for number, order, owner, tariff, amount, currency, created, provider_id in rows:
            payment_id = str(uuid.UUID(provider_id))
            response = client.get("https://api.yookassa.ru/v3/payments/" + payment_id)
            response.raise_for_status()
            payment = response.json()
            if (payment.get("id") != payment_id or payment.get("status") != "canceled"
                    or payment.get("test") is not False or currency != "RUB"
                    or type(amount) is not int or amount < 0 or not order):
                raise ImportBlocked(f"Заказ #{number}: нужна повторная сверка.")
            output.append(("yadreno-verified-canceled:" + order, owner, tariff_ids[tariff], amount / 100, created))
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, help="Database saved before loading the admin preview")
    parser.add_argument("--record-canceled", action="store_true")
    args = parser.parse_args()
    target_connection = sqlite3.connect(DB_PATH) if args.record_canceled else open_readonly(DB_PATH)
    with closing(open_readonly(SOURCE)) as source, closing(open_readonly(PANEL)) as panel, \
         closing(open_readonly(args.baseline)) as baseline, closing(target_connection) as target:
        source.execute("BEGIN")
        panel.execute("BEGIN")
        settings = dict(target.execute("SELECT key,value FROM settings"))
        secret = EncryptionManager(DB_PATH).decrypt(settings["yookassa_secret_key"])
        require_key(secret)
        tariffs = compare(source, panel, baseline, target)
        records = confirmed_rows(source, settings["yookassa_shop_id"], secret, tariffs)
        if args.record_canceled:
            with target:
                target.executemany("""
                    INSERT INTO payments (payment_id,telegram_id,tariff_id,amount_rub,status,created_at,origin)
                    VALUES (?,?,?,?,'canceled',?,'historical')
                    ON CONFLICT(payment_id) DO NOTHING
                """, records)
        print(f"Свежая база совпадает с подготовленной. Отмены подтверждены: {len(records)}.")
        print("Отложено только 5 заявок без ID провайдера и 2 пробных заказа.")
        if args.record_canceled:
            print("Отмены сохранены в истории VPN4US.")


if __name__ == "__main__":
    try:
        main()
    except ImportBlocked as exc:
        raise SystemExit(str(exc)) from None
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"ЮKassa вернула HTTP {exc.response.status_code}.") from None
    except (sqlite3.Error, httpx.RequestError, KeyError, ValueError, TypeError) as exc:
        raise SystemExit(f"Сверка остановлена: {type(exc).__name__}.") from None
