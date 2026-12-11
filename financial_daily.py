"""Bounded daily local-to-provider reconciliation. Never execute financial effects.

Daily scope is frozen as local order IDs; each order is read before and after the
provider GET. Unavailable or changed evidence is not a match. Two observations
of the same discrepancy, at least five minutes apart, are needed for an alert.
Only new confirmed issues notify; history retains 30 calendar days.
"""
import asyncio
import fcntl
import hashlib
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime,timezone,timedelta
from pathlib import Path

from payment_origin import native_sql
from payment_provider import _settings,get_yookassa_client
from payment_mode import mode
from provider_reconciliation import augment,classify
from payment_admin_check import provider_read
from fiscal_audit import classify as fiscal_classify
from tax_fulfillment import transaction

LOG=logging.getLogger(__name__)
MSK=timezone(timedelta(hours=3))
MAX_ORDERS=2000
BATCH=5
CONFIRM_DELAY=300
MAX_ATTEMPTS=3
INTERVAL=60
TERMINAL=("match","review","mismatch","unavailable","changed")
# These reasons follow successful identity/amount/owner validation in classify.
# Other review outcomes, including partial refunds, are not asserted as mismatches.
DISCREPANCIES={
    "Статус платежа расходится":"payment_status",
    "Сумма возврата расходится с подтверждённой локальной записью":"refund_amount",
    "Неожиданные признаки исполнения или возврата":"unexpected_effect",
    "Полный возврат есть, корректировка баланса не подтверждена":"deposit_refund",
}
REASONS={
    "payment_status":"Статус оплаты расходится",
    "refund_amount":"Сумма возврата расходится",
    "unexpected_effect":"Неожиданные признаки исполнения",
    "deposit_refund":"Не подтверждена корректировка баланса",
    "local_receipt":"Расхождение локальных реквизитов чека",
}


def day_at(now):
    return datetime.fromtimestamp(now,MSK).date().isoformat()


def ro(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)
    db.row_factory=sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def scope(path):
    """No network. A TEST DB never uses live-mode credentials for this worker."""
    directory=Path(path).resolve().parent
    expected={Path("/var/lib/vpn4us/data"):"live",Path("/var/lib/vpn4us-test/data"):"test"}.get(directory)
    if expected is None or expected!=mode():
        return None
    before=_settings(path)
    client=get_yookassa_client(path,optional=True)
    after=_settings(path)
    if client is None or before!=after:
        return None
    # Bind evidence to current stored configuration, not raw credentials in history.
    return hashlib.sha256(json.dumps([mode(),before],sort_keys=True).encode()).hexdigest()


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS financial_daily_runs(
        id INTEGER PRIMARY KEY,day TEXT NOT NULL,scope TEXT NOT NULL,started INTEGER NOT NULL,
        completed INTEGER,status TEXT NOT NULL,total INTEGER NOT NULL,excluded INTEGER NOT NULL,
        UNIQUE(day,scope))""")
    db.execute("""CREATE TABLE IF NOT EXISTS financial_daily_rows(
        run_id INTEGER NOT NULL,order_id INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,next_at INTEGER NOT NULL DEFAULT 0,
        checked INTEGER,reason TEXT,fiscal TEXT,fingerprint TEXT,
        PRIMARY KEY(run_id,order_id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS financial_daily_pending ON financial_daily_rows(run_id,state,next_at,order_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS financial_daily_issues(
        scope TEXT NOT NULL,order_id INTEGER NOT NULL,reason TEXT NOT NULL,
        active INTEGER NOT NULL,first_seen INTEGER NOT NULL,last_seen INTEGER NOT NULL,
        PRIMARY KEY(scope,order_id,reason))""")


def start(path,identity,now):
    day=day_at(now)
    with transaction(path) as db:
        schema(db)
        db.execute("""UPDATE financial_daily_runs SET status='interrupted',completed=?
            WHERE status='running' AND (day<>? OR scope<>?)""",(now,day,identity))
        existing=db.execute("SELECT id,status FROM financial_daily_runs WHERE day=? AND scope=?",(day,identity)).fetchone()
        if existing:
            return existing["id"] if existing["status"]=="running" else None
        sql=native_sql(db)
        total=db.execute("SELECT COUNT(*) FROM payments p WHERE "+sql).fetchone()[0]
        excluded=db.execute("SELECT COUNT(*) FROM payments p WHERE p.amount_rub>0 AND NOT "+sql).fetchone()[0]
        ids=db.execute("SELECT p.id FROM payments p WHERE "+sql+" ORDER BY p.id DESC LIMIT ?",(MAX_ORDERS,)).fetchall()
        run=db.execute("INSERT INTO financial_daily_runs(day,scope,started,status,total,excluded) VALUES(?,?,?,'running',?,?)",
                       (day,identity,now,total,excluded)).lastrowid
        db.executemany("INSERT INTO financial_daily_rows(run_id,order_id) VALUES(?,?)",((run,r[0]) for r in ids))
        cutoff=day_at(now-30*86400)
        db.execute("DELETE FROM financial_daily_rows WHERE run_id IN (SELECT id FROM financial_daily_runs WHERE day<?)",(cutoff,))
        db.execute("DELETE FROM financial_daily_runs WHERE day<?",(cutoff,))
        db.execute("DELETE FROM financial_daily_issues WHERE active=0 AND last_seen<?",(now-30*86400,))
        return run


def snapshot_in(db,order_id):
    from business_control import has
    row=db.execute("""SELECT p.id,p.payment_id,p.telegram_id,p.tariff_id,p.amount_rub,p.status,
        j.refund_state,j.payment_state,j.vpn_state,j.tax_state,j.receipt_uuid
        FROM payments p LEFT JOIN payment_processing j USING(payment_id)
        WHERE p.id=? AND """+native_sql(db),(order_id,)).fetchone()
    if not row:
        return None
    p=augment(db,row)
    fiscal="not_applicable"
    receipts=[]
    if p["status"]=="paid":
        if has(db,"tax_receipts","payment_id","receipt_uuid","user_id","amount"):
            receipts=[tuple(r) for r in db.execute("SELECT receipt_uuid,user_id,amount FROM tax_receipts WHERE payment_id=? ORDER BY receipt_uuid LIMIT 2",(p["payment_id"],))]
            fiscal=fiscal_classify(p,receipts)
        else:
            fiscal="unconfirmed"
    return dict(payment=p,fiscal=fiscal,receipts=receipts)



def snapshot(path,order_id):
    with closing(ro(path)) as db:
        db.execute("BEGIN")
        return snapshot_in(db,order_id)


def fingerprint(facts):
    return hashlib.sha256(json.dumps(facts,sort_keys=True,default=str).encode()).hexdigest()


def pending(path,run,now):
    with closing(ro(path)) as db:
        return [dict(r) for r in db.execute("""SELECT * FROM financial_daily_rows
            WHERE run_id=? AND state IN ('pending','candidate') AND next_at<=?
            ORDER BY CASE state WHEN 'candidate' THEN 0 ELSE 1 END,order_id DESC LIMIT ?""",(run,now,BATCH))]


def save(path,run,row,now,state,reason,fiscal,mark=None):
    """Commit only if the expected row version is still current."""
    attempts=row["attempts"]+1
    next_at=now+CONFIRM_DELAY if state in ("candidate","pending") else 0
    with transaction(path) as db:
        result=db.execute("""UPDATE financial_daily_rows SET state=?,attempts=?,next_at=?,checked=?,reason=?,fiscal=?,fingerprint=?
            WHERE run_id=? AND order_id=? AND state=? AND attempts=?
            AND EXISTS(SELECT 1 FROM financial_daily_runs WHERE id=? AND status='running')""",
            (state,attempts,next_at,now,reason,fiscal,mark,run,row["order_id"],row["state"],row["attempts"],run))
        return result.rowcount==1


def outcome(facts,data):
    p=facts["payment"]
    fiscal=facts["fiscal"]
    try:
        result=classify(p,data)
    except (ValueError,TypeError,ArithmeticError,AttributeError):
        return "review","Не подтверждены реквизиты платежа",None
    code=DISCREPANCIES.get(result["reason"])
    # Do not claim a discrepancy on unconfirmed identity or a missing fiscal table.
    if not code and fiscal=="review" and p["tax_state"] in ("done","canceled","skipped"):
        code="local_receipt"
    if code:
        return "candidate",code,code
    if result["state"]!="match" or fiscal in ("review","unconfirmed"):
        return "review",result["reason"] if result["state"]!="match" else "Локальный чек требует проверки",None
    return "match",result["reason"],None


async def check(path,run,row,identity,*,now,provider=provider_read,scope_reader=scope):
    order=row["order_id"]
    before=await asyncio.to_thread(snapshot,path,order)
    if before is None:
        await asyncio.to_thread(save,path,run,row,now,"changed","Заказ вне текущей области проверки",None)
        return True
    mark=fingerprint(before)
    fiscal=before["fiscal"]
    try:
        # scope checked immediately before/after external read, not only once a day.
        if await asyncio.to_thread(scope_reader,path)!=identity:
            return False
        data=await asyncio.wait_for(provider(path,before["payment"]["payment_id"]),20)
        if await asyncio.to_thread(scope_reader,path)!=identity:
            return False
    except Exception:
        # Stop the current batch after a transport failure. A previous candidate
        # is not confirmation; a new observation is required after retry.
        state="unavailable" if row["attempts"]+1>=MAX_ATTEMPTS else "pending"
        await asyncio.to_thread(save,path,run,row,now,state,"Нет подтверждённого ответа ЮKassa",fiscal)
        return False
    after=await asyncio.to_thread(snapshot,path,order)
    if before!=after:
        state="changed" if row["attempts"]+1>=MAX_ATTEMPTS else "pending"
        await asyncio.to_thread(save,path,run,row,now,state,"Локальная запись изменилась во время проверки",None)
        return True
    state,reason,code=outcome(before,data)
    if code:
        evidence=mark+":"+fingerprint({"status":data.get("status"),"refund":data.get("refunded_amount"),
                                        "captured":bool(data.get("captured_at"))})
        if row["state"]=="candidate" and row["reason"]==code and row["fingerprint"]==evidence and now-row["checked"]>=CONFIRM_DELAY:
            state="mismatch"
        elif row["attempts"]+1>=MAX_ATTEMPTS:
            state="review"
            reason="Расхождение не подтверждено повторно: "+REASONS[code]
        mark=evidence
    await asyncio.to_thread(save,path,run,row,now,state,reason,fiscal,mark)
    return True


def finish(path,run,identity,now,scope_reader=scope):
    """Finalize history and notification outbox in one transaction."""
    from system_monitor import init_tables
    with transaction(path) as db:
        if scope_reader(path)!=identity:
            return False
        r=db.execute("SELECT * FROM financial_daily_runs WHERE id=? AND scope=? AND status='running'",(run,identity)).fetchone()
        if not r:
            return False
        if r["day"]!=day_at(now):
            db.execute("UPDATE financial_daily_runs SET status='interrupted',completed=? WHERE id=?",(now,run))
            return False
        if db.execute("SELECT 1 FROM financial_daily_rows WHERE run_id=? AND state IN ('pending','candidate') LIMIT 1",(run,)).fetchone():
            return False
        counts=dict(db.execute("SELECT state,COUNT(*) FROM financial_daily_rows WHERE run_id=? GROUP BY state",(run,)))
        covered=sum(counts.values())
        status="partial" if covered!=r["total"] or counts.get("unavailable") or counts.get("changed") else "complete"
        new=0
        for row in db.execute("SELECT order_id,state,reason,fingerprint FROM financial_daily_rows WHERE run_id=?",(run,)).fetchall():
            order,state,reason,mark=row
            if state in ("match","mismatch"):
                current=snapshot_in(db,order)
                if current is None or not mark or fingerprint(current)!=mark.split(":",1)[0]:
                    db.execute("UPDATE financial_daily_rows SET state='changed',reason=? WHERE run_id=? AND order_id=?",
                               ("Локальная запись изменилась после проверки",run,order))
                    status="partial"
                    continue
            if state=="match":
                db.execute("UPDATE financial_daily_issues SET active=0,last_seen=? WHERE scope=? AND order_id=? AND active=1",(now,identity,order))
            elif state=="mismatch" and reason in REASONS:
                old=db.execute("SELECT active FROM financial_daily_issues WHERE scope=? AND order_id=? AND reason=?",(identity,order,reason)).fetchone()
                new+=old is None or not old[0]
                db.execute("""INSERT INTO financial_daily_issues VALUES(?,?,?,1,?,?)
                    ON CONFLICT(scope,order_id,reason) DO UPDATE SET active=1,last_seen=excluded.last_seen,
                    first_seen=CASE WHEN financial_daily_issues.active=0 THEN excluded.first_seen ELSE financial_daily_issues.first_seen END""",
                    (identity,order,reason,now,now))
        if new:
            init_tables(db)
            db.execute("""INSERT INTO system_monitor_events(key,label,kind,value,occurred_at)
                VALUES('financial:daily','Ежедневная сверка','opened',?,?)""",
                (f"Новых подтверждённых расхождений: {new}. Подробности — Сверка с ЮKassa.",now))
        db.execute("UPDATE financial_daily_runs SET status=?,completed=? WHERE id=?",(status,now,run))
        return True


async def tick(path,*,now=None,provider=provider_read,scope_reader=scope):
    clock=(lambda:int(time.time())) if now is None else (lambda:now)
    identity=await asyncio.to_thread(scope_reader,path)
    if not identity:
        return
    run=await asyncio.to_thread(start,path,identity,clock())
    if run is None:
        return
    for row in await asyncio.to_thread(pending,path,run,clock()):
        if not await check(path,run,row,identity,now=clock(),provider=provider,scope_reader=scope_reader):
            break
    if await asyncio.to_thread(scope_reader,path)==identity:
        await asyncio.to_thread(finish,path,run,identity,clock(),scope_reader)


async def worker(path):
    # Single local process per deployment; release the OS lock on cancellation.
    lockpath=Path(path).resolve().parent/"financial-daily.lock"
    with lockpath.open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.warning("Financial daily worker already active")
            return
        while True:
            try:
                await tick(path)
            except Exception as exc:
                LOG.warning("Financial daily audit unavailable: %s",type(exc).__name__)
            await asyncio.sleep(INTERVAL)


def report(path,*,now=None,scope_reader=scope):
    now=int(time.time()) if now is None else now
    try:
        identity=scope_reader(path)
    except Exception:
        identity=None
    result=dict(configured=bool(identity),day=day_at(now),runs=[],latest=None,counts={},fiscal={},rows=[],omitted=0)
    if not identity:
        return result
    with closing(ro(path)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='financial_daily_runs'").fetchone():
            return result
        runs=[dict(r) for r in db.execute("""SELECT id,day,started,completed,status,total,excluded
            FROM financial_daily_runs WHERE scope=? ORDER BY id DESC LIMIT 30""",(identity,))]
        for r in runs:
            r["counts"]=dict(db.execute("SELECT state,COUNT(*) FROM financial_daily_rows WHERE run_id=? GROUP BY state",(r["id"],)))
        result["runs"]=runs
        if not runs:
            return result
        latest=runs[0]
        result["latest"]=latest
        result["counts"]=latest["counts"]
        result["omitted"]=max(0,latest["total"]-sum(latest["counts"].values()))
        result["fiscal"]=dict(db.execute("SELECT fiscal,COUNT(*) FROM financial_daily_rows WHERE run_id=? AND fiscal IS NOT NULL GROUP BY fiscal",(latest["id"],)))
        result["rows"]=[dict(r) for r in db.execute("""SELECT order_id,state,reason,fiscal,checked
            FROM financial_daily_rows WHERE run_id=? AND state IN ('mismatch','review','candidate','unavailable','changed')
            ORDER BY CASE state WHEN 'mismatch' THEN 0 WHEN 'candidate' THEN 1 ELSE 2 END,order_id DESC LIMIT 100""",(latest["id"],))]
        for r in result["rows"]:
            r["reason"]=REASONS.get(r["reason"],r["reason"])
            r["checked_label"]=datetime.fromtimestamp(r["checked"],MSK).strftime("%d.%m.%Y %H:%M МСК") if r["checked"] else "—"
        for r in runs:
            r["day_label"]=datetime.fromisoformat(r["day"]).strftime("%d.%m.%Y")
            r["completed_label"]=datetime.fromtimestamp(r["completed"],MSK).strftime("%d.%m.%Y %H:%M МСК") if r["completed"] else "—"
    return result
