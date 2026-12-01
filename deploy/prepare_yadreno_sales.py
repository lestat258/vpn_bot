"""Prepare sales and credentials in VPN4US without starting services."""

import getpass
import logging
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import httpx

from encryption import EncryptionManager
from inbound_policy import InboundPolicyError, save_policy, select_inbounds
from payment_mode import require_key
from runtime_config import DATA_DIR, DB_PATH


class PrepareError(ValueError):
    pass


def source_config():
    source = Path("/root/YadrenoVPN/database/vpn_bot.db")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        sales = db.execute("""
            SELECT name, price_minor, duration_days FROM tariffs
            WHERE is_active=1 AND price_minor>0 AND duration_days>0
        """).fetchall()
        groups = db.execute("SELECT inbound_group_id FROM servers WHERE is_active=1").fetchall()
        confirmed = db.execute("""
            SELECT DISTINCT p.id, o.provider_payment_id
            FROM payments p JOIN payment_provider_orders o ON o.order_id=p.order_id
            WHERE p.id IN (96,118,173,185) AND o.provider_id='yookassa_qr'
        """).fetchall()
        trials = db.execute("SELECT count(*) FROM trial_offers WHERE is_enabled=1").fetchone()[0]
    if len(sales) != 1 or len(groups) != 1 or [n for n, _ in sorted(confirmed)] != [96,118,173,185]:
        raise PrepareError("Конфигурация YadrenoVPN изменилась. Проверь исходные данные.")
    return sales[0], groups[0][0], confirmed, trials


def read_credentials():
    with open("/dev/tty", encoding="utf-8") as tty:
        print("@username рабочего бота YadrenoVPN: ", end="", flush=True)
        username = tty.readline().strip().removeprefix("@")
        print("Рабочий Shop ID ЮKassa: ", end="", flush=True)
        shop = tty.readline().strip()
        print("Telegram ID администратора [812021055]: ", end="", flush=True)
        admin = tty.readline().strip() or "812021055"
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) or username.casefold() == "lestat258_bot":
        raise PrepareError("Нужен @username рабочего бота YadrenoVPN.")
    if not re.fullmatch(r"[0-9]+", shop):
        raise PrepareError("Shop ID должен быть числом.")
    if not re.fullmatch(r"[1-9][0-9]{0,17}", admin):
        raise PrepareError("Telegram ID администратора должен быть положительным числом.")
    token = getpass.getpass("Токен рабочего бота YadrenoVPN: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise PrepareError("Некорректный формат Telegram-токена.")
    secret = getpass.getpass("Рабочий ключ ЮKassa: ").strip()
    require_key(secret)
    return username, shop, admin, token, secret


def checked_payload(client, url, **kwargs):
    response = client.get(url, **kwargs)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise PrepareError("Внешний сервис вернул неожиданный ответ.")
    return payload


def confirm_remote(client, username, shop, token, secret, confirmed):
    telegram = f"https://api.telegram.org/bot{token}"
    me = checked_payload(client, telegram + "/getMe")
    if not me.get("ok") or me.get("result", {}).get("username", "").casefold() != username.casefold():
        raise PrepareError("Telegram-токен относится к другому боту.")
    webhook = checked_payload(client, telegram + "/getWebhookInfo")
    if not webhook.get("ok"):
        raise PrepareError("Не удалось проверить подключение рабочего бота.")
    for order, raw_id in confirmed:
        payment_id = str(uuid.UUID(raw_id))
        payment = checked_payload(client, "https://api.yookassa.ru/v3/payments/" + payment_id,
                                  auth=(shop, secret))
        if (payment.get("id") != payment_id or payment.get("status") != "canceled"
                or payment.get("test") is not False):
            raise PrepareError(f"Заказ #{order} требует повторной сверки.")
    return bool(webhook.get("result", {}).get("url"))


def main():
    logging.disable(logging.CRITICAL)
    if (DATA_DIR / "services.enabled").exists():
        raise PrepareError("VPN4US уже активирован.")
    sale, group, confirmed, trials = source_config()
    name, price, days = sale
    with closing(sqlite3.connect(DB_PATH)) as db, \
         httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
        rows = db.execute("SELECT id,url,api_token FROM servers WHERE is_active=1").fetchall()
        tariff = db.execute("""
            SELECT id FROM tariffs WHERE name=? AND price_rub=? AND duration_days=?
        """, (name, price / 100, days)).fetchall()
        if len(rows) != 1 or len(tariff) != 1:
            raise PrepareError("Ожидается одна проверенная панель и один подходящий тариф.")
        server_id, base, encrypted_panel_token = rows[0]
        cipher = EncryptionManager(DB_PATH)
        panel = checked_payload(client, base.rstrip("/") + "/panel/api/inbounds/list",
                                headers={"Authorization": "Bearer " + cipher.decrypt(encrypted_panel_token)})
        if panel.get("success") is not True or not isinstance(panel.get("obj"), list):
            raise PrepareError("Не удалось получить список inbound.")
        policy = {"mode": "group", "group_number": group, "minimum_count": 1}
        selected = select_inbounds(policy, panel["obj"])
        if any(row.get("protocol") != "vless" for row in panel["obj"] if row["id"] in selected):
            raise PrepareError("В группу входят inbound другого протокола.")

        username, shop, admin, token, secret = read_credentials()
        webhook_present = confirm_remote(client, username, shop, token, secret, confirmed)
        secure_settings = (("bot_token", cipher.encrypt(token)),
                           ("admin_id", admin),
                           ("yookassa_shop_id", shop),
                           ("yookassa_secret_key", cipher.encrypt(secret)))
        save_policy(DB_PATH, server_id, policy)
        with db:
            db.execute("UPDATE tariffs SET is_active=CASE WHEN id=? THEN 1 ELSE 0 END",
                       (tariff[0][0],))
            db.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", secure_settings)
        print(f"Тариф готов: {name} · {price / 100:.2f} ₽ · {days} дн.")
        print(f"Группа {group}; доступных inbound VLESS: {len(selected)}.")
        print(f"Рабочий бот и магазин подтверждены. Telegram webhook: {'есть' if webhook_present else 'нет'}.")
        print(f"Активных пробных предложений в YadrenoVPN: {trials}. Бесплатная выдача в VPN4US пока выключена.")
        print("Службы VPN4US не запускались.")


if __name__ == "__main__":
    try:
        main()
    except (PrepareError, InboundPolicyError) as exc:
        raise SystemExit(str(exc)) from None
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"Проверка остановлена. Внешний сервис вернул HTTP {exc.response.status_code}.") from None
    except (httpx.RequestError, ValueError, TypeError, KeyError) as exc:
        raise SystemExit(f"Проверка остановлена: {type(exc).__name__}.") from None
