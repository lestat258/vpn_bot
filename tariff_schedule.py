"""Scheduled price-only changes; immutable existing payment amounts.

Only explicitly selected, active monthly paid tariffs can be scheduled.
A compare-and-set prevents overwriting intervening administrative edits.
No changes are created by installation or read-only requests.
"""
import asyncio
import logging
import sqlite3
import time
from contextlib import closing,contextmanager
from datetime import datetime,timezone
from pathlib import Path
from balance_ledger import kopecks,MAX_KOPECKS
from broadcast_schedule import parse_schedule,schedule_label

LOG=logging.getLogger(__name__)
TABLE="tariff_price_schedule_v23"
PUBLIC_KEY="website_monthly_tariff_id"


class PriceChanged(ValueError):
    pass


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone())


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS tariff_price_schedule_v23(
        id INTEGER PRIMARY KEY,tariff_id INTEGER NOT NULL,old_kopecks INTEGER NOT NULL,
        new_kopecks INTEGER NOT NULL,due_at INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','applied','cancelled','review')),
        reason TEXT,created_at INTEGER NOT NULL,finished_at INTEGER)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_tariff_price_v23
        ON tariff_price_schedule_v23(tariff_id) WHERE state='pending'""")


@contextmanager
def tx(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=15)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def monthly(db,tid=None):
    sql="""SELECT id,name,price_rub FROM tariffs WHERE is_active=1 AND duration_days=30
        AND price_rub>0 AND lower(trim(name))<>'admin tariff'"""
    return db.execute(sql+(" AND id=?" if tid is not None else " ORDER BY id"),
                      (tid,) if tid is not None else ()).fetchall()


def schedule(path,tid,expected,new_price,when,*,now=None):
    now=int(time.time()) if now is None else int(now)
    due=parse_schedule(when,now=now)
    old=kopecks(expected,positive=True,maximum=MAX_KOPECKS)
    new=kopecks(new_price,positive=True,maximum=MAX_KOPECKS)
    if type(tid) is not int or tid<=0 or due is None or old==new:
        raise ValueError("Укажите другой размер цены и будущее время")
    with tx(path) as db:
        schema(db)
        row=monthly(db,tid)
        if len(row)!=1 or kopecks(row[0][2],positive=True)!=old:
            raise ValueError("Цена или тариф изменились. Обновите страницу.")
        if db.execute("SELECT 1 FROM tariff_price_schedule_v23 WHERE tariff_id=? AND state='pending'",(tid,)).fetchone():
            raise ValueError("У тарифа уже есть ожидающее изменение")
        return db.execute("""INSERT INTO tariff_price_schedule_v23(tariff_id,old_kopecks,new_kopecks,due_at,created_at)
            VALUES(?,?,?,?,?)""",(tid,old,new,due,now)).lastrowid


def due_work(path,now):
    # A read-only probe avoids competing for the writer lock on idle ticks.
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        db.execute("BEGIN")
        return exists(db) and bool(db.execute("""SELECT 1 FROM tariff_price_schedule_v23
            WHERE state='pending' AND due_at<=? LIMIT 1""",(now,)).fetchone())


def apply_due(path,*,now=None):
    now=int(time.time()) if now is None else int(now)
    if not due_work(path,now):
        return 0
    # The probe is advisory: another process can cancel or apply the job.
    with tx(path) as db:
        if not exists(db):
            return 0
        count=0
        for jid,tid,old,new in db.execute("""SELECT id,tariff_id,old_kopecks,new_kopecks FROM tariff_price_schedule_v23
            WHERE state='pending' AND due_at<=? ORDER BY due_at,id LIMIT 100""",(now,)).fetchall():
            row=monthly(db,tid)
            try:
                unchanged=len(row)==1 and kopecks(row[0][2],positive=True)==old
            except ValueError:
                unchanged=False
            state,reason="review","tariff_changed"
            if unchanged and db.execute("UPDATE tariffs SET price_rub=? WHERE id=? AND price_rub=?",
                    (new/100,tid,row[0][2])).rowcount==1:
                state,reason="applied",None
                count+=1
            db.execute("UPDATE tariff_price_schedule_v23 SET state=?,reason=?,finished_at=? WHERE id=?",
                       (state,reason,now,jid))
        return count


def cancel(path,jid):
    with tx(path) as db:
        if not exists(db) or db.execute("""UPDATE tariff_price_schedule_v23
            SET state='cancelled',finished_at=? WHERE id=? AND state='pending'""",(int(time.time()),jid)).rowcount!=1:
            raise ValueError("Изменение уже обработано или не найдено")


def check_checkout(db,tid,expected_kopecks,*,now=None):
    """Call before reserving payment; refuse stale prices at the boundary."""
    if not exists(db) or not db.execute("SELECT 1 FROM tariff_price_schedule_v23 WHERE tariff_id=?",(tid,)).fetchone():
        return
    now=int(time.time()) if now is None else int(now)
    if db.execute("""SELECT 1 FROM tariff_price_schedule_v23
        WHERE tariff_id=? AND state='pending' AND due_at<=?""",(tid,now)).fetchone():
        raise PriceChanged("Обновляется цена тарифа. Выберите тариф заново.")
    row=monthly(db,tid)
    if len(row)!=1 or kopecks(row[0][2],positive=True)!=expected_kopecks:
        raise PriceChanged("Цена тарифа изменилась. Выберите тариф заново.")


def select_public(path,tid):
    if type(tid) is not int or tid<=0:
        raise ValueError("Выберите публичный месячный тариф")
    with tx(path) as db:
        if len(monthly(db,tid))!=1:
            raise ValueError("Тариф недоступен")
        db.execute("""INSERT INTO settings(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",(PUBLIC_KEY,str(tid)))


def public_price(path,*,now=None):
    """Strictly read-only, no user, token, server or admin configuration data."""
    now=int(time.time()) if now is None else int(now)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
        db.execute("BEGIN")
        setting=db.execute("SELECT value FROM settings WHERE key=?",(PUBLIC_KEY,)).fetchone()
        if not setting or not str(setting[0]).isascii() or not str(setting[0]).isdigit() or len(str(setting[0]))>10:
            return None
        tid=int(setting[0])
        row=monthly(db,tid)
        if len(row)!=1:
            return None
        price=kopecks(row[0][2],positive=True,maximum=MAX_KOPECKS)
        try:
            check_checkout(db,tid,price,now=now)
        except PriceChanged:
            return None
        return {"currency":"RUB","price_kopecks":price,"duration_days":30,
                "as_of":datetime.fromtimestamp(now,timezone.utc).isoformat()}


def overview(db):
    rows=monthly(db)
    selected=db.execute("SELECT value FROM settings WHERE key=?",(PUBLIC_KEY,)).fetchone()
    jobs=[]
    if exists(db):
        for jid,tid,old,new,due,state,reason in db.execute("""SELECT id,tariff_id,old_kopecks,new_kopecks,due_at,state,reason
            FROM tariff_price_schedule_v23 ORDER BY id DESC LIMIT 50"""):
            jobs.append({"id":jid,"tariff_id":tid,"old":old/100,"new":new/100,
                         "due":schedule_label(due),"state":state,"reason":reason})
    return rows,(selected[0] if selected else ""),jobs


async def worker(path,*,interval=3):
    while True:
        try:
            count=await asyncio.to_thread(apply_due,path)
            if count:
                LOG.info("Applied scheduled price changes: %s",count)
        except Exception as exc:
            LOG.warning("Tariff scheduler unavailable: %s",type(exc).__name__)
        await asyncio.sleep(interval)
