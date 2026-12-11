"""Read-only, bounded local-to-YooKassa reconciliation. No financial effects."""
import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from payment_origin import native_sql
from payment_admin_check import provider_read,provider_state
from refund_fulfillment import money
from balance_ledger import kopecks, metadata_matches, settled_refund
from refund_evidence import read as refund_evidence
from marketing_analytics import exists

PAGE_SIZE=10


def augment(db,p):
    p=dict(p)
    p.update(local_refund_kopecks=None,settled_kopecks=None,evidence_invalid=False)
    try:
        if p["tariff_id"]==0:
            row=db.execute("""SELECT telegram_id,amount_kopecks,refunded_kopecks
                FROM balance_deposit_orders WHERE payment_id=?""",(p["payment_id"],)).fetchone()
            if (not row or row[0]!=p["telegram_id"] or row[1]!=kopecks(p["amount_rub"],positive=True)
                    or type(row[2]) is not int or not 0<=row[2]<=row[1]):
                raise ValueError("Deposit evidence")
            p["local_refund_kopecks"]=row[2]
            p["settled_kopecks"]=settled_refund(db,p["payment_id"],p["telegram_id"])
            if p["settled_kopecks"]>row[2]:
                raise ValueError("Deposit settlement")
        else:
            p["local_refund_kopecks"]=refund_evidence(db,p["payment_id"],p["amount_rub"])
    except (ValueError,TypeError,sqlite3.Error):
        p["evidence_invalid"]=True
    return p


def batch_snapshot(path,after=0):
    if type(after) is not int or not 0<=after<2**63:
        raise ValueError("Invalid cursor")
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        sql=native_sql(db)
        fields="""SELECT p.id,p.payment_id,p.telegram_id,p.tariff_id,p.amount_rub,p.status,
            j.refund_state,j.payment_state,j.vpn_state,j.tax_state
            FROM payments p LEFT JOIN payment_processing j USING(payment_id) WHERE """
        rows=[augment(db,r) for r in db.execute(fields+sql+" AND p.id>? ORDER BY p.id LIMIT ?",(after,PAGE_SIZE+1))]
        count=db.execute("SELECT COUNT(*) FROM payments p WHERE "+sql,( )).fetchone()[0]
        excluded=db.execute("SELECT COUNT(*) FROM payments p WHERE p.amount_rub>0 AND NOT "+sql).fetchone()[0]
        return rows[:PAGE_SIZE],len(rows)>PAGE_SIZE,count,excluded


def snapshot_one(path,order_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        row=db.execute("""SELECT p.id,p.payment_id,p.telegram_id,p.tariff_id,p.amount_rub,p.status,
            j.refund_state,j.payment_state,j.vpn_state,j.tax_state
            FROM payments p LEFT JOIN payment_processing j USING(payment_id) WHERE p.id=? AND """
            +native_sql(db),(order_id,)).fetchone()
        return augment(db,row) if row else None


def classify(p,data):
    state,refunded=provider_state(p,data)
    if p["tariff_id"]==0 and not metadata_matches(p["telegram_id"],kopecks(p["amount_rub"]),data.get("metadata")):
        raise ValueError("Deposit metadata mismatch")
    result={"provider_status":state,"refund_rub":refunded,"state":"review","reason":""}
    expected={"paid":"succeeded","pending":"pending","canceled":"canceled"}.get(p["status"])
    if p.get("evidence_invalid"):
        result["reason"]="Локальный журнал возврата не подтверждён"
    elif refunded is not None and p.get("local_refund_kopecks") is not None and kopecks(refunded)!=p["local_refund_kopecks"]:
        result["reason"]="Сумма возврата расходится с подтверждённой локальной записью"
    elif state!=expected:
        result["reason"]="Статус платежа расходится"
    elif state!="succeeded":
        if refunded not in (0,None) or data.get("captured_at") or p.get("vpn_state") in ("done","processing","needs_review"):
            result["reason"]="Неожиданные признаки исполнения или возврата"
        else:
            result.update(state="match",reason="Статус подтверждён")
    elif p.get("refund_state") in (None,"none") and refunded==0:
        result.update(state="match",reason="Оплата и отсутствие возврата подтверждены")
    elif p.get("refund_state")=="full_done" and refunded==money(p["amount_rub"]):
        if p["tariff_id"]==0 and p["settled_kopecks"]!=kopecks(refunded):
            result["reason"]="Полный возврат есть, корректировка баланса не подтверждена"
        else:
            result.update(state="match",reason="Полный возврат подтверждён")
    elif p.get("refund_state")=="partial_review":
        if refunded is not None and 0<refunded<money(p["amount_rub"]) and p.get("local_refund_kopecks")==kopecks(refunded):
            result["reason"]="Сумма частичного возврата подтверждена; последствия требуют проверки"
            if p["tariff_id"]==0 and p["settled_kopecks"]==p["local_refund_kopecks"]:
                result["reason"]="Частичный возврат и корректировка баланса подтверждены; налоговый статус отдельно"
        else:
            result["reason"]="Частичный возврат: нет подтверждённой локальной суммы или есть расхождение"
    else:
        result["reason"]="Возврат расходится или не завершён в локальном журнале"
    return result


async def reconcile_batch(path,after=0,*,provider=None,timeout=5):
    rows,more,total,excluded=await asyncio.to_thread(batch_snapshot,path,after)
    result=[]
    # No parallel unbounded requests; stop on first transport failure to avoid
    # accumulating background provider calls after a network timeout.
    halted=False
    for p in rows:
        item={k:p[k] for k in ("id","telegram_id","amount_rub","status","refund_state")}
        item["local_refund_rub"]=p["local_refund_kopecks"]/100 if p["local_refund_kopecks"] is not None else None
        item["settled_rub"]=p["settled_kopecks"]/100 if p["settled_kopecks"] is not None else None
        if halted:
            item.update(state="unavailable",reason="Не проверено: предыдущий запрос недоступен")
        else:
            try:
                data=await asyncio.wait_for((provider or provider_read)(path,p["payment_id"]),timeout)
                try:
                    facts=classify(p,data)
                except (ValueError,TypeError,ArithmeticError,AttributeError):
                    facts=dict(state="review",reason="Не подтверждены реквизиты платежа")
                current=await asyncio.to_thread(snapshot_one,path,p["id"])
                if current!=p:
                    facts=dict(state="changed",reason="Локальная запись изменилась во время проверки")
                item.update(facts)
            except Exception:
                halted=True
                item.update(state="unavailable",reason="Нет ответа провайдера")
        result.append(item)
    return dict(rows=result,after=after,next_after=rows[-1]["id"] if more and rows else None,
                eligible=total,excluded=excluded,matched=sum(r["state"]=="match" for r in result),
                review=sum(r["state"] in ("review","changed") for r in result),
                unavailable=sum(r["state"]=="unavailable" for r in result))
