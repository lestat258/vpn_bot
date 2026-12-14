"""Durable notices for actual, trusted upstream HWID denials.

No public ingestion endpoint. The future local subscription gateway invokes
record_rejection with the assigned server and *upstream* response, never
request-supplied headers. No raw SubID, HWID, IP, URLs or response bodies are
stored or logged. Unknown response formats fail closed.
"""
import asyncio
import base64
import hashlib
import logging
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import unquote

LOG=logging.getLogger(__name__)
PREFIX="⚠️ Достигнут лимит устройств"
COOLDOWN=6*3600
MAX_AGE=15*60


def rejected(status,headers,body=b""):
    """Match reviewed 3x-ui v3.12.0 rejection wire formats.

    LimitReached alone is also set for successful fifth registration.
    In dummy-config mode 3x-ui suppresses MaxDevicesReached; only accept the
    exact raw dummy node (plain or base64). JSON/Clash require a separate
    verified classifier; no guesses from status 200 or announcement alone.
    """
    if not isinstance(headers,dict):
        return False
    h={str(k).lower():v for k,v in headers.items()}
    if h.get("x-hwid-active")!="true":
        return False
    if status==404:
        return (h.get("x-hwid-max-devices-reached")=="true"
                and h.get("x-hwid-blocked")!="true"
                and h.get("x-hwid-not-supported")!="true")
    if status!=200 or not isinstance(body,bytes) or len(body)>4096:
        return False
    announce=h.get("announce")
    if announce!="base64:"+base64.b64encode(b"Device limit reached").decode():
        return False
    if h.get("x-hwid-blocked")=="true" or h.get("x-hwid-not-supported")=="true":
        return False
    candidates=[body.strip()]
    try:
        candidates.append(base64.b64decode(body.strip(),validate=True))
    except (ValueError,TypeError):
        pass
    for raw in candidates:
        try:
            value=unquote(raw.decode("ascii").strip(),errors="strict")
        except (UnicodeError,ValueError):
            continue
        if value=="socks://192.0.2.1:1#Device limit reached":
            return True
    return False


@contextmanager
def tx(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=10)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def enabled(db):
    row=db.execute("SELECT value FROM settings WHERE key='hwid_notices_enabled'").fetchone()
    return bool(row and row[0]=="1")


def table(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_limit_outbox'").fetchone())


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS device_limit_outbox(
        id INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
        owner INTEGER NOT NULL, server_id INTEGER NOT NULL,
        identity_digest TEXT NOT NULL, created INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('queued','attempting','sent','unconfirmed','skipped')),
        updated INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_device_notice_recent ON device_limit_outbox(subscription_id,created)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_device_notice_state ON device_limit_outbox(state,created)")


def digest(subid):
    return hashlib.sha256(subid.encode("utf-8")).hexdigest()


def eligible(db,server_id,subid,now):
    if (type(server_id) is not int or server_id<=0 or not isinstance(subid,str)
            or not subid or len(subid)>250 or subid.strip()!=subid):
        return None
    # A duplicate identity anywhere is ambiguous, including inactive records.
    rows=db.execute("""SELECT s.id,s.telegram_id,s.end_date
        FROM subscriptions s JOIN users u ON u.telegram_id=s.telegram_id
        JOIN servers v ON v.id=s.server_id
        WHERE s.server_id=? AND s.xui_subid=? AND s.is_active=1
          AND s.managed_by_vpn4us=1 AND COALESCE(u.is_blocked,0)=0
          AND v.is_active=1""",(server_id,subid)).fetchall()
    if len(rows)!=1 or db.execute("SELECT COUNT(*) FROM subscriptions WHERE xui_subid=?",(subid,)).fetchone()[0]!=1:
        return None
    sid,owner,end=rows[0]
    from admin_key_removal import blocked
    from expired_key_restore import blocks_membership_sync
    from subscription_expiry_evidence import reference
    if blocked(db,sid) or blocks_membership_sync(db,sid):
        return None
    try:
        expiry=reference(db,sid,end)
    except (ValueError,TypeError,OverflowError):
        return None
    if expiry is None or (expiry and expiry<=now*1000):
        return None
    return sid,owner


def record_rejection(path,server_id,subid,status,headers,body=b"",*,clock=time.time):
    """Invoke only for a trusted panel response, not an external event payload."""
    if not rejected(status,headers,body):
        return False
    now=int(clock())
    with tx(path) as db:
        if not enabled(db):
            return False
        key=eligible(db,server_id,subid,now)
        if key is None:
            return False
        sid,owner=key
        schema(db)
        if db.execute("SELECT 1 FROM device_limit_outbox WHERE subscription_id=? AND created>? LIMIT 1",
                      (sid,now-COOLDOWN)).fetchone():
            return False
        db.execute("""INSERT INTO device_limit_outbox(subscription_id,owner,server_id,
            identity_digest,created,state,updated) VALUES(?,?,?,?,?,'queued',?)""",
            (sid,owner,server_id,digest(subid),now,now))
        # Bound history; never delete active claims or current cooldown markers.
        db.execute("DELETE FROM device_limit_outbox WHERE state IN ('sent','unconfirmed','skipped') AND created<?",
                   (now-30*86400,))
        return True


def work(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        return enabled(db) and table(db) and bool(db.execute(
            "SELECT 1 FROM device_limit_outbox WHERE state='queued' LIMIT 1").fetchone())


def claim(path,*,clock=time.time):
    if not work(path):
        return None
    now=int(clock())
    with tx(path) as db:
        if not enabled(db) or not table(db):
            return None
        row=db.execute("""SELECT id,subscription_id,owner,server_id,identity_digest,created
            FROM device_limit_outbox WHERE state='queued' ORDER BY created,id LIMIT 1""").fetchone()
        if not row:
            return None
        event,sid,owner,server,stamp,created=row
        current=db.execute("SELECT xui_subid FROM subscriptions WHERE id=? AND telegram_id=? AND server_id=?",
                           (sid,owner,server)).fetchone()
        valid=(0<=now-created<=MAX_AGE and current and isinstance(current[0],str)
               and digest(current[0])==stamp and eligible(db,server,current[0],now)==(sid,owner))
        state="attempting" if valid else "skipped"
        db.execute("UPDATE device_limit_outbox SET state=?,updated=? WHERE id=? AND state='queued'",
                   (state,now,event))
        return event,sid,owner if valid else None


def finish(path,event,state,*,clock=time.time):
    if state not in ("sent","unconfirmed"):
        raise ValueError("Invalid notice result")
    with tx(path) as db:
        db.execute("UPDATE device_limit_outbox SET state=?,updated=? WHERE id=? AND state='attempting'",
                   (state,int(clock()),event))


def message():
    return (PREFIX+"\n\nНовое устройство не получило конфигурацию: все места заняты. "
            "Откройте список устройств и при необходимости освободите место. "
            "Ранее зарегистрированные устройства не удаляются автоматически.")


async def drain(path,bot,*,limit=10):
    from aiogram.types import InlineKeyboardMarkup,InlineKeyboardButton
    for _ in range(limit):
        item=await asyncio.to_thread(claim,path)
        if item is None:
            return
        event,sid,owner=item
        if owner is None:
            continue
        markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📱 Мои устройства",callback_data=f"hwid_notice_{sid}")]])
        try:
            await asyncio.wait_for(bot.send_message(owner,message(),reply_markup=markup),30)
        except Exception as exc:
            LOG.warning("Device notice delivery unconfirmed: %s",type(exc).__name__)
            state="unconfirmed"
        else:
            state="sent"
        await asyncio.to_thread(finish,path,event,state)


async def worker(path,bot,*,interval=15):
    while True:
        try:
            await drain(path,bot)
        except Exception as exc:
            LOG.warning("Device notice worker unavailable: %s",type(exc).__name__)
        await asyncio.sleep(interval)
