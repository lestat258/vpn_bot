"""Catalog changes shared by the Telegram and web administrators."""
from contextlib import closing
import sqlite3
from pathlib import Path
from contextlib import contextmanager

from balance_ledger import kopecks, MAX_KOPECKS
from manual_key_terms import is_admin_tariff, validate_terms

TARIFF_COLUMNS = "id,name,price_rub,duration_days,traffic_gb,ip_limit,is_active"


class CatalogConflict(ValueError):
    """The form was opened before another catalog change."""


@contextmanager
def catalog_transaction(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw", uri=True, timeout=15)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        yield db


def tariff_values(name, price, days, traffic, ip):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Укажите название тарифа.")
    name = name.strip()
    if is_admin_tariff(name):
        raise ValueError("Admin Tariff предназначен только для ручной выдачи.")
    try:
        price = kopecks(price, maximum=MAX_KOPECKS) / 100
    except ValueError:
        raise ValueError("Укажите цену от 0 до 100 000 ₽ с точностью до копейки.") from None
    try:
        days, traffic, ip = validate_terms(days, traffic, ip)
        if days < 1:
            raise ValueError("Days must be positive")
    except ValueError:
        raise ValueError("Проверьте срок действия, трафик и лимит IP тарифа.") from None
    return name, price, days, traffic, ip


def create_tariff(path, name, price, days, traffic, ip):
    values = tariff_values(name, price, days, traffic, ip)
    with catalog_transaction(path) as db:
        return db.execute("""INSERT INTO tariffs(name,price_rub,duration_days,traffic_gb,ip_limit,is_active)
            VALUES(?,?,?,?,?,1)""", values).lastrowid


def update_tariff(path, tariff_id, name, price, days, traffic, ip, *, expected, is_active=None):
    if type(tariff_id) is not int or tariff_id <= 0 or not isinstance(expected, (list, tuple)) or len(expected) != 7:
        raise CatalogConflict("Откройте тариф заново.")
    if type(expected[0]) is not int or expected[0] != tariff_id:
        raise CatalogConflict("Откройте тариф заново.")
    if is_active is not None and type(is_active) is not bool:
        raise ValueError("Некорректный статус тарифа.")
    values = tariff_values(name, price, days, traffic, ip)
    with catalog_transaction(path) as db:
        row = db.execute("SELECT " + TARIFF_COLUMNS + " FROM tariffs WHERE id=?", (tariff_id,)).fetchone()
        if row is None or tuple(expected) != tuple(row):
            raise CatalogConflict("Тариф изменён или удалён в другом сеансе. Откройте его заново.")
        if is_admin_tariff(row[1]):
            raise ValueError("Admin Tariff предназначен только для ручной выдачи.")
        active = row[6] if is_active is None else int(is_active)
        db.execute("""UPDATE tariffs SET name=?,price_rub=?,duration_days=?,traffic_gb=?,ip_limit=?,is_active=?
            WHERE id=?""", (*values,active,tariff_id))
        return (*values,active)



def archive_tariff(path, tariff_id):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        row = db.execute("""UPDATE tariffs SET is_active=0 WHERE id=?
            AND lower(trim(name))!='admin tariff'""", (tariff_id,))
        if not row.rowcount:
            raise ValueError("Тариф отсутствует или предназначен для ручной выдачи.")


def remove_server(path, server_id):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        journals = ("subscriptions", "vpn4us_issue_journal", "vpn4us_sync_journal",
                    "orphan_key_removals", "admin_key_removals", "admin_key_edits",
                    "expired_key_archives", "auto_renewal_operations", "referral_redemptions",
                    "lifecycle_sync_edits")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in journals:
            if table in tables and db.execute(f"SELECT 1 FROM {table} WHERE server_id=? LIMIT 1",
                                              (server_id,)).fetchone():
                raise ValueError("С сервером связаны ключи или операции. Удаление недоступно.")
        try:
            removed = db.execute("DELETE FROM servers WHERE id=?", (server_id,))
        except sqlite3.IntegrityError as exc:
            raise ValueError("Сервер используется другими записями. Удаление недоступно.") from exc
        if not removed.rowcount:
            raise ValueError("Сервер уже удалён.")
