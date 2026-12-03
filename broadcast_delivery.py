"""Shared confirmed delivery worker used by Telegram and web admin."""
import asyncio
import logging
import sqlite3
from contextlib import closing
from runtime_config import DB_PATH
from broadcast_content import deliver_content

LOG=logging.getLogger(__name__)
tasks=set()

def create_broadcast(message,kind,targets):
    with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS broadcast_delivery_stats(
            broadcast_id INTEGER PRIMARY KEY,total INTEGER NOT NULL,failed INTEGER NOT NULL DEFAULT 0)""")
        bid=db.execute("INSERT INTO broadcasts(message,filter,status) VALUES(?,?,'pending')",(message,kind)).lastrowid
        db.execute("INSERT INTO broadcast_delivery_stats(broadcast_id,total) VALUES(?,?)",(bid,len(targets)))
        return bid

def record_delivery(bid,ok):
    with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
        if ok:
            db.execute("UPDATE broadcasts SET total_sent=COALESCE(total_sent,0)+1 WHERE id=?",(bid,))
        else:
            db.execute("UPDATE broadcast_delivery_stats SET failed=failed+1 WHERE broadcast_id=?",(bid,))

async def process_broadcast(broadcast_id,message,targets,photo=None,button=None):
    from aiogram import Bot
    from aiogram.exceptions import TelegramRetryAfter
    from database import get_setting
    from encryption import decrypt
    bot=None
    with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
        claimed=db.execute("UPDATE broadcasts SET status='sending' WHERE id=? AND status='pending'",(broadcast_id,)).rowcount
    if claimed!=1:
        return
    try:
        token=get_setting("bot_token")
        if not token:
            raise ValueError("Missing token")
        try:
            token=decrypt(token)
        except Exception:
            pass
        from bot_icons import attach_icon_skin
        bot=attach_icon_skin(Bot(token=token))
    except Exception as exc:
        LOG.warning("Broadcast %s initialization failed: %s",broadcast_id,type(exc).__name__)
        with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
            db.execute("UPDATE broadcasts SET status='failed' WHERE id=?",(broadcast_id,))
            db.execute("UPDATE broadcast_delivery_stats SET failed=total WHERE broadcast_id=?",(broadcast_id,))
        return
    async def deliver(uid):
        await deliver_content(bot,uid,message,photo,button)

    try:
        for uid in targets:
            with closing(sqlite3.connect(DB_PATH)) as db:
                eligible=db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(uid,)).fetchone()
            ok=False
            if eligible:
                try:
                    try:
                        await deliver(uid)
                    except TelegramRetryAfter as exc:
                        if not 0<=exc.retry_after<=30:
                            raise
                        await asyncio.sleep(exc.retry_after+0.2)
                        await deliver(uid)
                    ok=True
                except Exception as exc:
                    LOG.warning("Broadcast %s delivery not confirmed: %s",broadcast_id,type(exc).__name__)
            record_delivery(broadcast_id,ok)
            await asyncio.sleep(0.1)
        with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
            sent,total,failed=db.execute("""SELECT COALESCE(b.total_sent,0),s.total,s.failed
                FROM broadcasts b JOIN broadcast_delivery_stats s ON s.broadcast_id=b.id WHERE b.id=?""",(broadcast_id,)).fetchone()
            if sent+failed != total:
                raise RuntimeError("Delivery accounting mismatch")
            status="sent" if sent==total else "partial" if sent else "failed"
            db.execute("UPDATE broadcasts SET status=?,sent_at=CURRENT_TIMESTAMP WHERE id=?",(status,broadcast_id))
    finally:
        await bot.session.close()

def task_done(task):
    tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        LOG.error("Broadcast stopped; check persisted progress: %s",type(task.exception()).__name__)

def enqueue_broadcast(message,kind,targets,photo=None,button=None):
    """Call only after an administrator confirms a fresh audience snapshot."""
    if not targets or len(set(targets))!=len(targets):
        raise ValueError("Invalid audience")
    history_message=("[Фото] "+message) if photo is not None else message
    bid=create_broadcast(history_message,kind,targets)
    task=asyncio.create_task(process_broadcast(bid,message,targets,photo,button))
    tasks.add(task)
    task.add_done_callback(task_done)
    return bid
