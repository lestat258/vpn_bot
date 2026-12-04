"""Single durable broadcast worker, owned by the polling bot process."""
import asyncio
import fcntl
import logging
import sqlite3
import time
from pathlib import Path
from contextlib import closing
from runtime_config import DB_PATH
from broadcast_content import deliver_content
import broadcast_queue as queue
import broadcast_guard as guard

LOG=logging.getLogger(__name__)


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

def enqueue_broadcast(message,kind,targets,photo=None,button=None,*,ids="",due_at=None,draft_ref=None):
    return queue.enqueue(DB_PATH,message,kind,ids,targets,photo,button,due_at,draft_ref=draft_ref)


async def db_call(fn,*args):
    # A cancelled coroutine must not release the worker lock while a SQLite
    # mutation is still running in a background thread.
    task=asyncio.create_task(asyncio.to_thread(fn,*args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception as exc:
            LOG.warning("Broadcast DB operation interrupted: %s",type(exc).__name__)
        raise


async def deliver_job(bot,job,path):
    from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest, TelegramForbiddenError
    bid,message,photo,button,generation,job_key=job
    while True:
        uid=await db_call(queue.claim_recipient,path,bid,int(time.time()))
        if uid is None:
            break
        try:
            permitted=await db_call(guard.claim,path,generation,job_key,uid)
        except Exception as exc:
            LOG.warning("Broadcast attempt journal unavailable: %s",type(exc).__name__)
            permitted=False
        if not permitted:
            await db_call(queue.record,path,bid,uid,"unknown","attempt_guard",int(time.time()))
            continue
        state,reason="unknown","unconfirmed"
        try:
            try:
                await asyncio.wait_for(deliver_content(bot,uid,message,photo,button),timeout=30)
            except TelegramRetryAfter as exc:
                if not 0<=exc.retry_after<=30:
                    raise
                await asyncio.sleep(exc.retry_after+0.2)
                await asyncio.wait_for(deliver_content(bot,uid,message,photo,button),timeout=30)
            state,reason="sent",None
        except (TelegramBadRequest,TelegramForbiddenError,TelegramRetryAfter):
            state,reason="failed","telegram_rejected"
        except asyncio.CancelledError:
            # Leave sending in the journal. Recovery marks it unknown.
            raise
        except Exception as exc:
            LOG.warning("Broadcast %s delivery unconfirmed: %s",bid,type(exc).__name__)
        await db_call(queue.record,path,bid,uid,state,reason,int(time.time()))
        await asyncio.sleep(0.1)
    counts=await db_call(queue.finish,path,bid,int(time.time()))
    # Completion notice is separate from recipient results; never retry an
    # ambiguous Telegram send or roll back the completed broadcast.
    try:
        from broadcast_content import configured_admin_id
        from database import get_setting
        admin=configured_admin_id(await asyncio.to_thread(get_setting,"admin_id"))
        sent=counts.get("sent",0)
        total=sum(counts.values())
        message=(f"Рассылка №{bid} завершена\n\n"
                 f"Получателей: {total}\nДоставлено: {sent}\n"
                 f"Отклонено Telegram: {counts.get('failed',0)}\n"
                 f"Не подтверждено: {counts.get('unknown',0)}\n"
                 f"Пропущено: {counts.get('skipped',0)}")
        await asyncio.wait_for(bot.send_message(admin,message),timeout=30)
    except Exception as exc:
        LOG.warning("Broadcast completion notice unavailable: %s",type(exc).__name__)


async def broadcast_worker(bot,path=DB_PATH):
    lock_path=Path(path).with_name(".broadcast-v23.lock")
    with lock_path.open("a") as lock:
        while True:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(5)
        while True:
            try:
                await db_call(queue.recover_interrupted,path,int(time.time()))
                while True:
                    job=await db_call(queue.next_job,path,int(time.time()))
                    if job is None:
                        await asyncio.sleep(5)
                    else:
                        started = time.monotonic()
                        try:
                            await deliver_job(bot,job,path)
                        finally:
                            LOG.info("Broadcast %d delivery cycle %.3fs", job[0], time.monotonic()-started)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("Broadcast worker paused: %s",type(exc).__name__)
                await asyncio.sleep(10)
