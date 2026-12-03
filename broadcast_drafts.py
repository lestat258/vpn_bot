"""Explicitly saved, bounded administrator broadcast drafts.

One draft per channel and configured admin. No automatic queue insertion.
A revision is consumed in the same transaction as a confirmed queue job.
"""
import json
import secrets
import sqlite3
import time
from contextlib import closing,contextmanager
from admin_broadcast import AUDIENCES,validate_message
from broadcast_media import MAX_PHOTO_BYTES
from broadcast_content import validate_button,configured_admin_id

CHANNELS=("web","telegram")


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_drafts_v23(
        channel TEXT NOT NULL,owner INTEGER NOT NULL,revision TEXT NOT NULL,
        message TEXT NOT NULL,photo BLOB,button_json TEXT,kind TEXT NOT NULL,
        audience_ids TEXT NOT NULL,due_at INTEGER,updated_at INTEGER NOT NULL,
        PRIMARY KEY(channel,owner))""")


@contextmanager
def tx(path):
    with closing(sqlite3.connect(path,timeout=15)) as db:
        db.execute("BEGIN IMMEDIATE")
        with db:
            yield db


def check_owner(db,channel,owner):
    if channel not in CHANNELS or type(owner) is not int:
        raise ValueError("Некорректный владелец черновика")
    value=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    if not value or configured_admin_id(value[0])!=owner:
        raise ValueError("Администратор изменился")


def save(path,channel,owner,message,photo,button,kind,ids,due,*,expected=None):
    if kind not in AUDIENCES or not isinstance(ids,str) or len(ids)>2000:
        raise ValueError("Некорректная аудитория")
    if photo is not None and (not isinstance(photo,bytes) or not 0<len(photo)<=MAX_PHOTO_BYTES):
        raise ValueError("Некорректное изображение")
    validate_message(message,photo=photo is not None)
    if button is not None:
        button=validate_button(*button)
        if not button:
            raise ValueError("Некорректная кнопка")
    if due is not None and (type(due) is not int or due<=int(time.time())):
        raise ValueError("Время отправки истекло")
    revision=secrets.token_hex(24)
    with tx(path) as db:
        check_owner(db,channel,owner)
        ensure_schema(db)
        row=db.execute("SELECT revision FROM broadcast_drafts_v23 WHERE channel=? AND owner=?",(channel,owner)).fetchone()
        if expected is not None and (expected[:2]!=(channel,owner) or not row or row[0]!=expected[2]):
            raise ValueError("Черновик изменён. Откройте его заново.")
        db.execute("""INSERT INTO broadcast_drafts_v23 VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(channel,owner) DO UPDATE SET revision=excluded.revision,message=excluded.message,
            photo=excluded.photo,button_json=excluded.button_json,kind=excluded.kind,
            audience_ids=excluded.audience_ids,due_at=excluded.due_at,updated_at=excluded.updated_at""",
            (channel,owner,revision,message,photo,json.dumps(button,ensure_ascii=False) if button else None,
             kind,ids,due,int(time.time())))
    return channel,owner,revision


def load(path,channel,owner):
    with closing(sqlite3.connect(path,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        check_owner(db,channel,owner)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_drafts_v23'").fetchone():
            return None
        row=db.execute("""SELECT revision,message,photo,button_json,kind,audience_ids,due_at
            FROM broadcast_drafts_v23 WHERE channel=? AND owner=?""",(channel,owner)).fetchone()
        if row is None:
            return None
        revision,message,photo,button,kind,ids,due=row
        expired=due is not None and due<=int(time.time())
        return {"draft_ref":(channel,owner,revision),"message":message,"photo":photo,
                "button":json.loads(button) if button else None,"kind":kind,"ids":ids,
                "due_at":None if expired else due,"expired_schedule":expired}


def consume(db,ref):
    channel,owner,revision=ref
    check_owner(db,channel,owner)
    ensure_schema(db)
    if db.execute("DELETE FROM broadcast_drafts_v23 WHERE channel=? AND owner=? AND revision=?",ref).rowcount!=1:
        raise ValueError("Черновик уже изменён, удалён или отправлен. Создайте новый предпросмотр.")


def discard(path,ref):
    with tx(path) as db:
        consume(db,ref)
