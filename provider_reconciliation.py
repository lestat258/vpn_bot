"""Read-only, bounded local-to-YooKassa reconciliation. No financial effects."""
import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from payment_origin import native_sql
from payment_admin_check import provider_read,provider_state
from refund_fulfillment import money

PAGE_SIZE=10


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
        rows=[dict(r) for r in db.execute(fields+sql+" AND p.id>? ORDER BY p.id LIMIT ?",(after,PAGE_SIZE+1))]
        count=db.execute("SELECT COUNT(*) FROM payments p WHERE "+sql,( )).fetchone()[0]
        excluded=db.execute("SELECT COUNT(*) FROM payments p WHERE p.amount_rub>0 AND NOT "+sql).fetchone()[0]
        return rows[:PAGE_SIZE],len(rows)>PAGE_SIZE,count,excluded


def snapshot_one(path,order_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute("""SELECT p.id,p.payment_id,p.telegram_id,p.tariff_id,p.amount_rub,p.status,
            j.refund_state,j.payment_state,j.vpn_state,j.tax_state
            FROM payments p LEFT JOIN payment_processing j USING(payment_id) WHERE p.id=? AND """
            +native_sql(db),(order_id,)).fetchone()
        return dict(row) if row else None


def classify(p,data):
    state,refunded=provider_state(p,data)
    result={"provider_status":state,"refund_rub":refunded,"state":"review","reason":""}
    expected={"paid":"succeeded","pending":"pending","canceled":"canceled"}.get(p["status"])
    if state!=expected:
        result["reason"]="Статус платежа расходится"
    elif state!="succeeded":
        if refunded not in (0,None) or data.get("captured_at") or p.get("vpn_state") in ("done","processing","needs_review"):
            result["reason"]="Неожиданные признаки исполнения или возврата"
        else:
            result.update(state="match",reason="Статус подтверждён")
    elif p.get("refund_state") in (None,"none") and refunded==0:
        result.update(state="match",reason="Оплата и отсутствие возврата подтверждены")
    elif p.get("refund_state")=="full_done" and refunded==money(p["amount_rub"]):
        result.update(state="match",reason="Полный возврат подтверждён")
    elif p.get("refund_state")=="partial_review":
        result["reason"]="Частичный возврат: нужна отдельная сверка суммы и последствий"
    else:
        result["reason"]="Возврат расходится или не завершён в локальном журнале"
    return result


async def reconcile_batch(path,after=0,*,provider=None,timeout=10):
    rows,more,total,excluded=await asyncio.to_thread(batch_snapshot,path,after)
    result=[]
    # No parallel unbounded requests; stop on first transport failure to avoid
    # accumulating background provider calls after a network timeout.
    halted=False
    for p in rows:
        item={k:p[k] for k in ("id","telegram_id","amount_rub","status","refund_state")}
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
