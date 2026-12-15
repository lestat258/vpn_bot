"""Tariff device defaults, independent of the existing IP enforcement.

Explicit tariff values are effective for newly issued keys only. Legacy
ordinary tariffs inherit the same default regardless of issuance method;
only Admin Tariff inherits unlimited. Existing keys are always read from the panel.
"""
import sqlite3
from contextlib import closing
from pathlib import Path


def validate(value, default=None):
    if value == "/skip":
        value = default
    if type(value) is int:
        result = value
    elif isinstance(value,str) and value.isascii() and value.isdecimal() and len(value)<=3:
        result = int(value)
    else:
        raise ValueError("Укажите целое число от 0 до 100.")
    if not 0<=result<=100:
        raise ValueError("Укажите целое число от 0 до 100.")
    return result


def exists(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def default_limit(db,*,manual=False):
    if manual:
        return 0
    row=db.execute("SELECT value FROM settings WHERE key='hwid_new_keys'").fetchone() if exists(db,"settings") else None
    return 5 if row and row[0]=="5" else 0


def get(db,tid,*,manual=False):
    if exists(db,"tariff_device_limits"):
        row=db.execute("SELECT device_limit FROM tariff_device_limits WHERE tariff_id=?",(tid,)).fetchone()
        if row:
            return validate(row[0])
    from manual_key_terms import is_admin_tariff
    row=db.execute("SELECT name FROM tariffs WHERE id=?",(tid,)).fetchone()
    if row is None:
        raise ValueError("Тариф не найден.")
    return default_limit(db,manual=is_admin_tariff(row[0]))


def put(db,tid,value):
    value=validate(value)
    db.execute("""CREATE TABLE IF NOT EXISTS tariff_device_limits(
        tariff_id INTEGER PRIMARY KEY REFERENCES tariffs(id) ON DELETE CASCADE,
        device_limit INTEGER NOT NULL CHECK(device_limit BETWEEN 0 AND 100))""")
    db.execute("""INSERT INTO tariff_device_limits(tariff_id,device_limit) VALUES(?,?)
        ON CONFLICT(tariff_id) DO UPDATE SET device_limit=excluded.device_limit""",(tid,value))


def read(path,tid,*,manual=False):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        return get(db,tid,manual=manual)


def catalog_map(path,rows):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        return {r[0]:get(db,r[0],manual=len(r)>7 and r[7]=="manual") for r in rows}


def label(value):
    if type(value) is not int or value<0:
        return "Не удалось получить"
    return "Без ограничений" if value==0 else str(value)


def issued_unlimited(db,sid):
    return exists(db,"issued_device_limits") and bool(db.execute(
        "SELECT 1 FROM issued_device_limits WHERE subscription_id=? AND device_limit=0",(sid,)).fetchone())
