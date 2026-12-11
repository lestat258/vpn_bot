"""Durable broadcast queue. SQLite commits precede every external send.

Only one worker may hold the queue lock. An interrupted 'sending' recipient
is UNKNOWN, never automatically retried; untouched recipients can continue.
Legacy broadcast rows without a queue record are deliberately ignored.
"""
import logging
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager, closing
from admin_broadcast import select_audience, validate_message
from broadcast_content import validate_button
from broadcast_media import MAX_PHOTO_BYTES
from broadcast_schedule import MAX_DELAY
import broadcast_guard as guard
import broadcast_drafts as drafts

MAX_PENDING_JOBS = 20
MAX_LATENESS = 86400
FINAL = ("sent", "failed", "unknown", "skipped")


@contextmanager
def tx(path):
    with closing(sqlite3.connect(path,timeout=15)) as db:
        started = time.monotonic()
        try:
            db.execute("BEGIN IMMEDIATE")
        finally:
            waited = time.monotonic() - started
            if waited >= 0.25:
                logging.getLogger(__name__).warning("Broadcast SQLite write lock wait %.3fs", waited)
        with db:
            yield db


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_delivery_stats(
        broadcast_id INTEGER PRIMARY KEY,total INTEGER NOT NULL,failed INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_queue_v23(
        broadcast_id INTEGER PRIMARY KEY,due_at INTEGER NOT NULL,
        audience_ids TEXT NOT NULL,photo BLOB,button_json TEXT,
        message TEXT NOT NULL,kind TEXT NOT NULL,created_at INTEGER NOT NULL,
        completed_at INTEGER,guard_generation TEXT,job_key TEXT)""")
    columns={r[1] for r in db.execute("PRAGMA table_info(broadcast_queue_v23)")}
    for name in ("guard_generation","job_key"):
        if name not in columns:
            db.execute("ALTER TABLE broadcast_queue_v23 ADD COLUMN "+name+" TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_recipients_v23(
        broadcast_id INTEGER NOT NULL,telegram_id INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','sending','sent','failed','unknown','skipped')),
        reason TEXT,updated_at INTEGER NOT NULL,
        PRIMARY KEY(broadcast_id,telegram_id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_bc23_recipient_state
        ON broadcast_recipients_v23(broadcast_id,state,telegram_id)""")


def enqueue(path,message,kind,ids,targets,photo=None,button=None,due_at=None,*,now=None,draft_ref=None):
    now=int(time.time()) if now is None else int(now)
    due=now if due_at is None else due_at
    if type(due) is not int or not now<=due<=now+MAX_DELAY or (due_at is not None and due<=now):
        raise ValueError("Некорректное время рассылки")
    if photo is not None and (not isinstance(photo,bytes) or not 0<len(photo)<=MAX_PHOTO_BYTES):
        raise ValueError("Некорректное изображение")
    validate_message(message,photo=photo is not None)
    if button is not None:
        button=validate_button(*button)
        if button is None:
            raise ValueError("Некорректная кнопка")
    targets=tuple(targets)
    if not targets or len(set(targets))!=len(targets) or any(type(u) is not int or u<=0 for u in targets):
        raise ValueError("Некорректная аудитория")
    generation=guard.generation(path,create=True)
    if not generation:
        raise ValueError("Журнал доставки недоступен")
    job_key=secrets.token_hex(32)
    with tx(path) as db:
        ensure_schema(db)
        if targets!=select_audience(db,kind,ids):
            raise ValueError("Аудитория изменилась. Повторите предпросмотр.")
        if db.execute("SELECT COUNT(*) FROM broadcast_queue_v23 WHERE completed_at IS NULL").fetchone()[0]>=MAX_PENDING_JOBS:
            raise ValueError("Очередь рассылок заполнена")
        if draft_ref is not None:
            drafts.consume(db,draft_ref)
        history=("[Фото] "+message) if photo is not None else message
        bid=db.execute("INSERT INTO broadcasts(message,filter,status) VALUES(?,?,'pending')",
                       (history,kind)).lastrowid
        db.execute("INSERT INTO broadcast_delivery_stats(broadcast_id,total) VALUES(?,?)",(bid,len(targets)))
        db.execute("""INSERT INTO broadcast_queue_v23
            (broadcast_id,due_at,audience_ids,photo,button_json,message,kind,created_at,guard_generation,job_key)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (bid,due,ids,photo,json.dumps(button,ensure_ascii=False) if button else None,message,kind,now,generation,job_key))
        db.executemany("""INSERT INTO broadcast_recipients_v23
            (broadcast_id,telegram_id,state,updated_at) VALUES(?,?,'pending',?)""",
            ((bid,u,now) for u in targets))
        return bid


def recover_interrupted(path,now):
    """Call only after obtaining the exclusive worker lock."""
    with tx(path) as db:
        ensure_schema(db)
        db.execute("""UPDATE broadcast_recipients_v23 SET state='unknown',reason='interrupted',
            updated_at=? WHERE state='sending'""",(now,))


def next_job(path,now):
    current_generation=guard.generation(path)
    with tx(path) as db:
        ensure_schema(db)
        row=db.execute("""SELECT broadcast_id,due_at,audience_ids,photo,button_json,message,kind,guard_generation,job_key
            FROM broadcast_queue_v23 WHERE completed_at IS NULL AND due_at<=?
            ORDER BY due_at,broadcast_id LIMIT 1""",(now,)).fetchone()
        if row is None:
            return None
        bid,due,ids,photo,button,message,kind,generation,job_key=row
        logging.getLogger(__name__).info("Broadcast %d queue delay %ds", bid, max(0, now-due))
        db.execute("UPDATE broadcasts SET status='sending' WHERE id=?",(bid,))
        update_counts(db,bid)
        if not current_generation or current_generation!=generation or not job_key:
            db.execute("""UPDATE broadcast_recipients_v23 SET state='skipped',reason='restore_guard_mismatch',
                updated_at=? WHERE broadcast_id=? AND state='pending'""",(now,bid))
        elif now-due>MAX_LATENESS:
            db.execute("""UPDATE broadcast_recipients_v23 SET state='skipped',reason='expired_schedule',
                updated_at=? WHERE broadcast_id=? AND state='pending'""",(now,bid))
        else:
            current=set(select_audience(db,kind,ids))
            pending=db.execute("""SELECT telegram_id FROM broadcast_recipients_v23
                WHERE broadcast_id=? AND state='pending'""",(bid,)).fetchall()
            db.executemany("""UPDATE broadcast_recipients_v23 SET state='skipped',
                reason='audience_changed',updated_at=? WHERE broadcast_id=? AND telegram_id=? AND state='pending'""",
                ((now,bid,u) for (u,) in pending if u not in current))
        return bid,message,photo,json.loads(button) if button else None,generation,job_key


def claim_recipient(path,bid,now):
    with tx(path) as db:
        while True:
            row = db.execute("""SELECT r.telegram_id,u.is_blocked FROM broadcast_recipients_v23 r
                LEFT JOIN users u ON u.telegram_id=r.telegram_id
                WHERE r.broadcast_id=? AND r.state='pending' ORDER BY r.telegram_id LIMIT 1""",
                (bid,)).fetchone()
            if row is None:
                return None
            uid, blocked = row
            if blocked == 0:
                db.execute("""UPDATE broadcast_recipients_v23 SET state='sending',updated_at=?
                    WHERE broadcast_id=? AND telegram_id=?""", (now,bid,uid))
                return uid
            db.execute("""UPDATE broadcast_recipients_v23 SET state='skipped',reason='user_unavailable',
                updated_at=? WHERE broadcast_id=? AND telegram_id=?""", (now,bid,uid))
            db.execute("UPDATE broadcast_delivery_stats SET failed=failed+1 WHERE broadcast_id=?", (bid,))


def record(path,bid,uid,state,reason,now):
    if state not in FINAL:
        raise ValueError("Invalid delivery result")
    with tx(path) as db:
        if db.execute("""UPDATE broadcast_recipients_v23 SET state=?,reason=?,updated_at=?
            WHERE broadcast_id=? AND telegram_id=? AND state='sending'""",
            (state,reason,now,bid,uid)).rowcount!=1:
            raise RuntimeError("Recipient result not committed")
        if state == "sent":
            db.execute("UPDATE broadcasts SET total_sent=COALESCE(total_sent,0)+1 WHERE id=?", (bid,))
        else:
            db.execute("UPDATE broadcast_delivery_stats SET failed=failed+1 WHERE broadcast_id=?", (bid,))


def update_counts(db,bid):
    counts=dict(db.execute("""SELECT state,COUNT(*) FROM broadcast_recipients_v23
        WHERE broadcast_id=? GROUP BY state""",(bid,)))
    sent=counts.get("sent",0)
    failed=sum(counts.get(k,0) for k in ("failed","unknown","skipped"))
    db.execute("UPDATE broadcasts SET total_sent=? WHERE id=?",(sent,bid))
    db.execute("UPDATE broadcast_delivery_stats SET failed=? WHERE broadcast_id=?",(failed,bid))
    return counts


def finish(path,bid,now):
    with tx(path) as db:
        counts=update_counts(db,bid)
        if counts.get("pending") or counts.get("sending"):
            raise RuntimeError("Job has unfinished recipients")
        sent=counts.get("sent",0)
        status="sent" if sent and sent==sum(counts.values()) else "partial" if sent else "failed"
        db.execute("UPDATE broadcasts SET status=?,sent_at=CURRENT_TIMESTAMP WHERE id=?",(status,bid))
        # Preserve the original template for an explicitly confirmed new broadcast.
        db.execute("""UPDATE broadcast_queue_v23 SET completed_at=?
            WHERE broadcast_id=? AND completed_at IS NULL""",(now,bid))
        return counts


def cancel(path,bid,now):
    """Cancel only an unclaimed job. A running job cannot be silently stopped."""
    with tx(path) as db:
        ensure_schema(db)
        row=db.execute("""SELECT b.status,q.completed_at FROM broadcasts b
            JOIN broadcast_queue_v23 q ON q.broadcast_id=b.id WHERE b.id=?""",(bid,)).fetchone()
        if row!=("pending",None):
            raise ValueError("Отменить можно только ожидающую рассылку")
        db.execute("""UPDATE broadcast_recipients_v23 SET state='skipped',reason='cancelled',updated_at=?
            WHERE broadcast_id=? AND state='pending'""",(now,bid))
        update_counts(db,bid)
        db.execute("UPDATE broadcasts SET status='cancelled' WHERE id=?",(bid,))
        # Cancel delivery, not the reusable template. The completed marker
        # keeps this job out of next_job; repeat always creates a new job.
        db.execute("""UPDATE broadcast_queue_v23 SET completed_at=?
            WHERE broadcast_id=?""",(now,bid))


def delivery_page(path,bid,page=1,page_size=100,state="all"):
    """Read-only journal with bounded pagination; no credentials or message bytes."""
    if type(bid) is not int or bid<=0 or type(page) is not int or not 1<=page<=100:
        raise ValueError("Некорректный номер страницы")
    with closing(sqlite3.connect(path,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_queue_v23'").fetchone()
        if not exists:
            return None
        row=db.execute("""SELECT b.id,b.status,q.due_at,q.completed_at
            FROM broadcasts b JOIN broadcast_queue_v23 q ON q.broadcast_id=b.id WHERE b.id=?""",(bid,)).fetchone()
        if row is None:
            return None
        counts=dict(db.execute("""SELECT state,COUNT(*) FROM broadcast_recipients_v23
            WHERE broadcast_id=? GROUP BY state""",(bid,)))
        total=sum(counts.values())
        if state not in ("all","pending","sending","sent","failed","unknown","skipped"):
            raise ValueError("Некорректный фильтр доставки")
        cols={r[1] for r in db.execute("PRAGMA table_info(users)")}
        names="u.first_name,u.username" if {"first_name","username"}<=cols else "NULL,NULL"
        join="LEFT JOIN users u ON u.telegram_id=r.telegram_id" if {"first_name","username"}<=cols else ""
        condition="" if state=="all" else " AND r.state=?"
        args=(bid,) if state=="all" else (bid,state)
        rows=db.execute(f"""SELECT r.telegram_id,r.state,r.reason,r.updated_at,{names}
            FROM broadcast_recipients_v23 r {join}
            WHERE r.broadcast_id=?{condition} ORDER BY r.telegram_id LIMIT ? OFFSET ?""",
            (*args,page_size,(page-1)*page_size)).fetchall()
        filtered=total if state=="all" else counts.get(state,0)
        return {"id":row[0],"status":row[1],"due":row[2],"completed":row[3],
                "counts":counts,"total":total,"rows":rows,"page":page,"state":state,
                "pages":max(1,(filtered+page_size-1)//page_size)}


def repeat_content(path,bid):
    """Read an immutable completed template, or recover legacy text only."""
    if type(bid) is not int or bid<=0:
        raise ValueError("Некорректный номер рассылки")
    with closing(sqlite3.connect(path,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        row=db.execute("SELECT message,filter,status FROM broadcasts WHERE id=?",(bid,)).fetchone()
        if not row or row[2] not in ("sent","partial","failed","cancelled"):
            raise ValueError("Повтор доступен для завершённых рассылок")
        text,kind,status=row
        saved=None
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_queue_v23'").fetchone()
        if exists:
            saved=db.execute("""SELECT message,photo,button_json,kind,audience_ids
                FROM broadcast_queue_v23 WHERE broadcast_id=? AND completed_at IS NOT NULL""",(bid,)).fetchone()
            if saved and (saved[0] or saved[1] is not None):
                message,photo,button,kind,ids=saved
                return dict(message=message,photo=photo,button=validate_button(*json.loads(button)) if button else None,
                            kind=kind,ids=ids,legacy=False)
        # Old cancellation explicitly erased media, button and full message
        # from the queue, but kept the history text and audience selector.
        # Recover only surviving fields; never pretend to restore lost media.
        if status=="cancelled" and saved:
            kind,ids=saved[3],saved[4]
        else:
            ids=""
        return dict(message=text.removeprefix("[Фото] "),photo=None,button=None,
                    kind=kind,ids=ids,legacy=True)


def recent_history(path):
    """The same 50 history rows for both admin interfaces."""
    with closing(sqlite3.connect(path,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_delivery_stats'").fetchone()
        stats="s.total,s.failed" if exists else "NULL,NULL"
        join="LEFT JOIN broadcast_delivery_stats s ON s.broadcast_id=b.id" if exists else ""
        queued=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_queue_v23'").fetchone()
        schedule="q.due_at,q.completed_at" if queued else "NULL,NULL"
        if queued:
            join+=" LEFT JOIN broadcast_queue_v23 q ON q.broadcast_id=b.id"
        return db.execute(f"""SELECT b.id,b.message,b.filter,b.status,b.total_sent,b.created_at,{stats},{schedule}
             FROM broadcasts b {join} ORDER BY b.created_at DESC,b.id DESC LIMIT 50""").fetchall()
