"""Catalog changes shared by the Telegram and web administrators."""
from contextlib import closing
import sqlite3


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
