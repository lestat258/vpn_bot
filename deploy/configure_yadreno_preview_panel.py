"""Connect the dormant migration preview to its existing panel."""

import getpass
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from encryption import EncryptionManager
from runtime_config import DATA_DIR, DB_PATH
from subscription_renewal import client_state


def read_base():
    with open("/dev/tty", encoding="utf-8") as tty:
        print("HTTPS-адрес админки 3x-ui: ", end="", flush=True)
        base = tty.readline().strip().rstrip("/")
    parsed = urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError("Нужен HTTPS-адрес панели.")
    return base


class Panel:
    def __init__(self, client, base):
        self.client = client
        self.base = base

    def _request(self, method, path):
        response = self.client.request(method, self.base + path)
        response.raise_for_status()
        return response.json()


def describe_source_sales():
    source = Path("/root/YadrenoVPN/database/vpn_bot.db")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        print("Тарифы YadrenoVPN (цена в копейках):")
        for tid, name, price, days, kind, active in db.execute("""
            SELECT id, name, price_minor, duration_days, system_type, is_active
            FROM tariffs ORDER BY id
        """):
            print(f"#{tid} | {name!r} | {price} | {days} дн. | {kind or '—'} | активен={active}")
        for (group,) in db.execute("SELECT inbound_group_id FROM servers WHERE is_active=1"):
            print(f"Группа inbound YadrenoVPN: {group}")


def check_subscriptions(db, panel, server_id):
    rows = db.execute("""
        SELECT id, xui_email, xui_client_uid, xui_subid, end_date
        FROM subscriptions WHERE server_id=? AND is_active=1 ORDER BY id
    """, (server_id,)).fetchall()
    if not rows:
        raise ValueError("В копии нет активных подписок на этой панели.")
    renewable = []
    for sid, email, uid, subid, end in rows:
        state, inbounds, _ = client_state(panel, email, uid, subid)
        expected = tuple(row[0] for row in db.execute("""
            SELECT inbound_id FROM subscription_inbound_memberships
            WHERE server_id=? AND subscription_id=? ORDER BY inbound_id
        """, (server_id, sid)))
        expiry_ms = int(datetime.fromisoformat(end).replace(
            tzinfo=timezone.utc).timestamp() * 1000) if end else 0
        if (not state["enable"] or inbounds != expected
                or (abs(state["expiryTime"] - expiry_ms) > 1 if end else state["expiryTime"] != 0)):
            raise ValueError(f"Состояние подписки #{sid} изменилось после репетиции.")
        if end:
            renewable.append((sid,))
    return len(rows), renewable


def main():
    logging.disable(logging.CRITICAL)
    if (DATA_DIR / "services.enabled").exists():
        raise SystemExit("VPN4US уже активирован. Подготовка остановлена.")

    base = read_base()
    token = getpass.getpass("API-токен 3x-ui: ").strip()
    if not token:
        raise SystemExit("API-токен пуст.")

    with closing(sqlite3.connect(DB_PATH)) as db, \
         httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=6,
                      follow_redirects=False, trust_env=False) as client:
        servers = db.execute("SELECT id, sub_url FROM servers").fetchall()
        if len(servers) != 1 or not (servers[0][1] or "").startswith("https://"):
            raise ValueError("Ожидается одна перенесённая панель с адресом подписок.")
        server_id = servers[0][0]
        total, renewable = check_subscriptions(db, Panel(client, base), server_id)
        encrypted = EncryptionManager(DB_PATH).encrypt(token)
        with db:
            db.execute("UPDATE servers SET url=?, api_token=?, is_active=1 WHERE id=?",
                       (base, encrypted, server_id))
            db.executemany("UPDATE subscriptions SET managed_by_vpn4us=1 WHERE id=?", renewable)

        print(f"Панель подключена к базе VPN4US; проверено ключей: {total}.")
        print(f"Ключей с допуском к ручному продлению: {len(renewable)}.")
        print("Запуск Telegram-бота и webhook не запрошен.")
        describe_source_sales()


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"Панель вернула HTTP {exc.response.status_code}.") from None
    except (httpx.RequestError, KeyError, TypeError) as exc:
        raise SystemExit(f"Подключение остановлено: {type(exc).__name__}.") from None
    except ValueError:
        # Do not echo URL parser errors or response data.
        raise SystemExit("Панель или данные подписок требуют сверки.") from None
