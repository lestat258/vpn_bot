"""Rehearse a YadrenoVPN import and optionally save a private test copy."""

import argparse
import getpass
import json
import os
import sqlite3
import tempfile
import uuid
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


class ImportBlocked(ValueError):
    pass


def open_readonly(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def index_clients(panel):
    by_email = defaultdict(list)
    for inbound in panel.execute("SELECT id, settings FROM inbounds WHERE protocol='vless'"):
        for client in json.loads(inbound["settings"]).get("clients") or []:
            if client.get("email"):
                by_email[client["email"]].append((inbound["id"], client))
    return by_email


def index_traffic_expiry(panel):
    columns = {row[1] for row in panel.execute("PRAGMA table_info(client_traffics)")}
    expiry_by_email = defaultdict(list)
    if {"email", "expiry_time"} <= columns:
        for email, expiry in panel.execute("SELECT email, expiry_time FROM client_traffics"):
            expiry_by_email[email].append(expiry)
    return expiry_by_email


def describe_expiry(value):
    if type(value) is int:
        return str(value)
    return "нет значения" if value is None else f"тип {type(value).__name__}"


def import_keys(source, db, clients, traffic_expiry, people, tariffs, server_id, now):
    counts = Counter()
    for key in source.execute("SELECT * FROM vpn_keys"):
        matches = clients.get(key["panel_email"], [])
        if not matches:
            expired = source.execute("SELECT julianday(?) <= julianday(?)",
                                     (key["expires_at"], now.isoformat())).fetchone()[0]
            if expired != 1:
                raise ImportBlocked(f"Ключ #{key['id']}: клиент не найден, срок требует сверки.")
            counts["expired_missing"] += 1
            continue
        if not key["sub_id"] or any(c.get("subId") != key["sub_id"] for _, c in matches):
            raise ImportBlocked(f"Ключ #{key['id']}: расхождение SubID.")
        try:
            uuids = {str(uuid.UUID(str(c.get("id")))) for _, c in matches}
        except ValueError:
            raise ImportBlocked(f"Ключ #{key['id']}: некорректный UUID.") from None
        expiries = {c.get("expiryTime") for _, c in matches}
        enabled = {c.get("enable") for _, c in matches}
        if len(uuids) != 1 or len(expiries) != 1 or len(enabled) != 1:
            raise ImportBlocked(f"Ключ #{key['id']}: расхождение между inbound.")
        expiry = expiries.pop()
        is_enabled = enabled.pop() is True
        source_end = source.execute("SELECT datetime(?)", (key["expires_at"],)).fetchone()[0]
        raw_source_end = key["expires_at"]
        traffic_values = traffic_expiry.get(key["panel_email"], [])
        unlimited = (type(expiry) is int and expiry == 0
                     and bool(traffic_values)
                     and all(type(value) is int and value == 0 for value in traffic_values)
                     and source_end is None
                     and (raw_source_end is None or isinstance(raw_source_end, str)
                          and not raw_source_end.strip().lstrip("+-").isdigit()))
        if not unlimited and (type(expiry) is not int or expiry <= 0):
            traffic = ", ".join(sorted({describe_expiry(value) for value in traffic_values}))
            print(f"Ключ #{key['id']} требует сверки срока | 3x-ui expiryTime: "
                  f"{describe_expiry(expiry)} | client_traffics: {traffic or 'нет записи'} | "
                  f"срок в YadrenoVPN: {source_end or 'не определён'} | "
                  f"в панели: {'включён' if is_enabled else 'выключен'}")
            counts["expiry_review"] += 1
            continue
        end = None if unlimited else datetime.fromtimestamp(expiry / 1000, timezone.utc)
        current = end is None or end > now
        active = is_enabled and current
        if not active and current:
            counts["disabled_unexpired"] += 1
        if len({inbound_id for inbound_id, _ in matches}) != len(matches):
            raise ImportBlocked(f"Ключ #{key['id']}: повтор в одном inbound.")
        sub_id = db.execute("""
            INSERT INTO subscriptions
              (telegram_id, tariff_id, xui_client_uid, xui_email, start_date, end_date,
               is_active, auto_renew, server_id, managed_by_vpn4us, xui_subid)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?)
        """, (people[key["user_id"]], tariffs[key["tariff_id"]], uuids.pop(),
              key["panel_email"], key["created_at"],
              end.replace(tzinfo=None).isoformat() if end is not None else "",
              active, server_id, key["sub_id"])).lastrowid
        db.executemany("""
            INSERT INTO subscription_inbound_memberships (subscription_id, server_id, inbound_id)
            VALUES (?, ?, ?)
        """, ((sub_id, server_id, inbound_id) for inbound_id, _ in matches))
        counts["linked"] += 1
        counts["unlimited"] += unlimited
        counts["active"] += active
    return counts


def rehearse(source, db, clients, traffic_expiry):
    for table in ("users", "subscriptions", "payments", "servers"):
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ImportBlocked(f"В базе назначения уже заполнена таблица {table}.")
    if source.execute("SELECT count(*) FROM servers").fetchone()[0] != 1:
        raise ImportBlocked("Репетиция рассчитана на одну панель 3x-ui.")
    if source.execute("SELECT 1 FROM users WHERE coalesce(personal_balance,0) <> 0").fetchone():
        raise ImportBlocked("Появились ненулевые балансы. Требуется сверка.")
    server_name = source.execute("SELECT name FROM servers").fetchone()[0]
    server_id = db.execute("""
        INSERT INTO servers (name, url, api_token, is_active)
        VALUES (?, '', '', 0)
    """, (server_name,)).lastrowid
    people = {}
    for user in source.execute("SELECT * FROM users"):
        if user["merged_into_user_id"] or not user["telegram_id"]:
            continue
        db.execute("""
            INSERT INTO users
              (telegram_id, username, first_name, referrer_id, is_blocked, created_at)
            VALUES (?, ?, ?, 0, ?, ?)
        """, (user["telegram_id"], user["username"], user["first_name"],
              bool(user["is_banned"]), user["created_at"]))
        people[user["id"]] = user["telegram_id"]

    tariffs = {}
    for tariff in source.execute("SELECT * FROM tariffs"):
        price = tariff["price_minor"]
        if type(price) is not int or price < 0:
            raise ImportBlocked("Некорректная цена тарифа.")
        tariffs[tariff["id"]] = db.execute("""
            INSERT INTO tariffs (name, price_rub, duration_days, traffic_gb, ip_limit, is_active)
            VALUES (?, ?, ?, ?, ?, 0)
        """, (tariff["name"], price / 100, tariff["duration_days"],
              tariff["traffic_limit_gb"], tariff["max_ips"])).lastrowid

    trial_tariff = db.execute("SELECT value FROM settings WHERE key='trial_tariff_id'").fetchone()
    if not trial_tariff:
        raise ImportBlocked("В базе VPN4US не настроен пробный тариф.")
    for (owner,) in source.execute("""
        SELECT id FROM users WHERE used_trial=1 UNION SELECT user_id FROM trial_activations
    """):
        db.execute("""
            INSERT OR IGNORE INTO trial_claims (telegram_id, tariff_id, state)
            VALUES (?, ?, 'historical')
        """, (people[owner], int(trial_tariff[0])))

    keys = import_keys(source, db, clients, traffic_expiry, people, tariffs, server_id,
                       datetime.now(timezone.utc))
    paid = canceled = held = 0
    for payment in source.execute("SELECT * FROM payments"):
        state = payment["status"]
        if state == "pending" or (state == "paid" and payment["fulfillment_status"] != "completed"):
            held += 1
            continue
        if state not in ("paid", "canceled"):
            raise ImportBlocked(f"Платёж #{payment['id']}: неизвестный статус.")
        charge_currency = payment["base_currency"]
        if charge_currency != "RUB":
            raise ImportBlocked(f"Платёж #{payment['id']}: базовая валюта требует сверки.")
        amount = payment["payable_amount_minor"]
        if type(amount) is not int or amount < 0 or not payment["order_id"]:
            raise ImportBlocked(f"Платёж #{payment['id']}: неясная сумма или номер заказа.")
        tariff = payment["tariff_id"]
        db.execute("""
            INSERT INTO payments
              (payment_id, telegram_id, tariff_id, amount_rub, status, created_at, origin)
            VALUES (?, ?, ?, ?, ?, ?, 'historical')
        """, ("yadreno:" + payment["order_id"], people[payment["user_id"]],
              tariffs[tariff] if tariff is not None else 0, amount / 100, state,
              payment["created_at"]))
        paid += state == "paid"
        canceled += state == "canceled"

    if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute(
        "PRAGMA integrity_check"
    ).fetchone()[0] != "ok":
        raise ImportBlocked("Проверка целостности базы не пройдена.")
    print("Пробный импорт в памяти, целостность OK")
    print(f"Пользователи: {len(people)}; тарифы: {len(tariffs)}; "
          f"ограничения пробного доступа: {db.execute('SELECT count(*) FROM trial_claims').fetchone()[0]}")
    print(f"Ключи с привязкой к 3x-ui: {keys['linked']}; действуют: {keys['active']}; "
          f"без срока: {keys['unlimited']}; "
          f"выключены до истечения срока: {keys['disabled_unexpired']}; "
          f"истекли и отсутствуют в панели: {keys['expired_missing']}; "
          f"требуют сверки срока: {keys['expiry_review']}")
    print(f"История платежей: исполнено {paid}, отменено {canceled}; отложено: {held}")
    return keys["expiry_review"]


def restore_existing_links(db, example):
    from subscription_links import build_subscription_link

    example = example.strip()
    try:
        parts = urlsplit(example)
    except ValueError:
        raise ImportBlocked("Формат исходной ссылки не поддерживается.") from None
    sample_sub_id = parts.path.rsplit("/", 1)[-1]
    rows = db.execute("SELECT id, xui_subid FROM subscriptions").fetchall()
    if sum(sub_id == sample_sub_id for _, sub_id in rows) != 1 or parts.query or parts.fragment:
        raise ImportBlocked("Нужна исходная HTTPS-ссылка одного из перенесённых ключей.")
    base = example.rsplit("/", 1)[0] + "/"
    try:
        if build_subscription_link(base, sample_sub_id) != example:
            raise ValueError
        links = [(build_subscription_link(base, sub_id), sid) for sid, sub_id in rows]
    except ValueError:
        raise ImportBlocked("Формат исходной ссылки не поддерживается.") from None
    db.executemany("UPDATE subscriptions SET sub_url=? WHERE id=?", links)
    db.execute("UPDATE servers SET sub_url=?", (base,))
    return len(links)


def save_private_copy(draft, destination):
    fd, name = tempfile.mkstemp(prefix=".vpn4us-draft-", dir=destination.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        with closing(sqlite3.connect(temporary)) as final:
            draft.backup(final)
            if final.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ImportBlocked("Проверка сохранённой копии не пройдена.")
        try:
            os.link(temporary, destination)
        except FileExistsError:
            raise ImportBlocked("Файл пробной копии уже существует.") from None
    finally:
        temporary.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default="/root/YadrenoVPN/database/vpn_bot.db")
    parser.add_argument("--panel", default="/etc/x-ui/x-ui.db")
    parser.add_argument("--target", default="/var/lib/vpn4us/data/data.db")
    parser.add_argument("--output", type=Path, help="Write a separate SQLite test copy")
    args = parser.parse_args()
    with closing(open_readonly(args.source)) as source, closing(open_readonly(args.panel)) as panel, \
         closing(open_readonly(args.target)) as target, closing(sqlite3.connect(":memory:")) as draft:
        source.execute("BEGIN")
        target.backup(draft)
        draft.execute("PRAGMA foreign_keys=ON")
        draft.execute("BEGIN")
        try:
            panel.execute("BEGIN")
            held_expiry = rehearse(source, draft, index_clients(panel), index_traffic_expiry(panel))
            if args.output:
                if held_expiry:
                    raise ImportBlocked("Есть ключи с непроверенным сроком.")
                if args.output.exists():
                    raise ImportBlocked("Файл пробной копии уже существует.")
                example = getpass.getpass("Вставь исходную HTTPS-ссылку подписки из YadrenoVPN: ")
                linked = restore_existing_links(draft, example)
                draft.commit()
                save_private_copy(draft, args.output)
                print(f"Сохранено ссылок: {linked}")
                print(f"Тестовая копия: {args.output}")
        except ImportBlocked as exc:
            parser.exit(1, f"Пробный импорт остановлен. {exc}\n")
        except (KeyError, sqlite3.IntegrityError):
            parser.exit(1, "Пробный импорт остановлен. Неполная или конфликтующая связь в базе.\n")
        finally:
            draft.rollback()


if __name__ == "__main__":
    main()
