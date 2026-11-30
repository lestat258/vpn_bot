"""Explicit read-only provider/receipt check, no payment or income mutations."""
import asyncio
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from payment_admin_view import status_display
from refund_fulfillment import eligible_row, money, with_authenticated_client, receipt_cancellation, refund_confirmed


def order_snapshot(path, order_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        p=db.execute("SELECT payment_id FROM payments WHERE id=?", (order_id,)).fetchone()
        if not p:
            return None
        p=eligible_row(db,p["payment_id"])
        if not p:
            return None
        j=db.execute("SELECT * FROM payment_processing WHERE payment_id=?",(p["payment_id"],)).fetchone()
        receipts=db.execute("SELECT receipt_uuid,amount,user_id FROM tax_receipts WHERE payment_id=?",(p["payment_id"],)).fetchall()
        return dict(p), dict(j) if j else {}, [dict(r) for r in receipts]


async def provider_read(path, payment_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",payment_id):
        raise ValueError("Invalid payment id")
    from payment_provider import get_yookassa_client
    from payment_mode import require_provider_mode
    provider=await asyncio.to_thread(get_yookassa_client,path)
    payment=await asyncio.to_thread(provider.find_one,payment_id)
    require_provider_mode(getattr(payment,"test",None))
    amount=getattr(payment,"amount",None)
    refunded=getattr(payment,"refunded_amount",None)
    return {
        "id":getattr(payment,"id",None),
        "status":getattr(payment,"status",None),
        "paid":getattr(payment,"paid",None),
        "amount":{"currency":getattr(amount,"currency",None),"value":getattr(amount,"value",None)},
        "metadata":getattr(payment,"metadata",None),
        "test":getattr(payment,"test",None),
        "captured_at":getattr(payment,"captured_at",None),
        "refunded_amount":({"currency":getattr(refunded,"currency",None),
                            "value":getattr(refunded,"value",None)} if refunded is not None else None),
    }


async def fiscal_read(path, uid, amount):
    async def action(client,inn):
        data=await asyncio.wait_for(client.receipt().json(uid),timeout=20)
        cancellation=receipt_cancellation(data,uid,amount,inn)
        if cancellation is None:
            return "active"
        return "refund" if refund_confirmed(cancellation) else "other_canceled"
    return await with_authenticated_client(path,uid,action)


def provider_state(p,data):
    if not isinstance(data,dict) or data.get("id")!=p["payment_id"]:
        raise ValueError("Identity")
    amount=data.get("amount") or {}
    meta=data.get("metadata") or {}
    if (amount.get("currency")!="RUB" or money(amount.get("value"))!=money(p["amount_rub"])
            or str(meta.get("telegram_id"))!=str(p["telegram_id"])
            or str(meta.get("tariff_id"))!=str(p["tariff_id"])):
        raise ValueError("Mismatch")
    state=data.get("status")
    if state not in ("pending","waiting_for_capture","succeeded","canceled"):
        raise ValueError("State")
    if data.get("paid") is not (state in ("waiting_for_capture","succeeded")):
        raise ValueError("Paid mismatch")
    refunded=data.get("refunded_amount")
    if refunded is None:
        if state=="succeeded":
            raise ValueError("Refund amount missing")
        return state,None
    if refunded.get("currency")!="RUB":
        raise ValueError("Currency")
    value=money(refunded.get("value"))
    if value>money(p["amount_rub"]):
        raise ValueError("Refund amount")
    return state,value


async def check_order(path,order_id,*,provider=None,fiscal=None):
    lines=[]
    def add(label,value):
        lines.append({"label":label,"value":value})
    result={"order_id":order_id,"lines":lines,"ok":False,
            "summary":"Требуется внимание: не все данные подтверждены."}
    snapshot=await asyncio.to_thread(order_snapshot,path,order_id)
    if not snapshot:
        add("Сверка","Заказ вне нового платёжного контура или не найден.")
        return result
    p,j,receipts=snapshot
    add("Локальный статус",status_display("payment",p["status"])["label"])
    add("Локальный возврат",status_display("refund",j.get("refund_state"))["label"])
    add("Локальный чек",status_display("tax",j.get("tax_state"))["label"])
    provider_ok=False
    fiscal_ok=False
    try:
        data=await asyncio.wait_for((provider or provider_read)(path,p["payment_id"]),20)
        state,refunded=provider_state(p,data)
        add("ЮKassa",{"succeeded":"Оплачен","pending":"Ожидает","canceled":"Отменён","waiting_for_capture":"Ожидает подтверждения"}[state])
        add("Возвращено в ЮKassa",f"{refunded:.2f} ₽" if refunded is not None else "Не указано")
        expected={"paid":"succeeded","pending":"pending","canceled":"canceled"}.get(p["status"])
        payment_ok=expected==state
        if not payment_ok:
            add("Оплата","Расхождение с локальным статусом")
        local_refund=j.get("refund_state")
        refund_ok=False
        if refunded is not None:
            if local_refund in (None,"none"):
                refund_ok=refunded==0
            elif local_refund in ("full_done","full_queued","full_processing","full_review"):
                refund_ok=refunded==money(p["amount_rub"])
            elif local_refund=="partial_review":
                refund_ok=0<refunded<money(p["amount_rub"])
            if not refund_ok:
                add("Возврат","Расхождение с локальным состоянием возврата")
        if payment_ok and state == "pending" and refunded in (None, 0) and not j and not receipts:
            add("ФНС", "Счёт ещё не оплачен. Локального чека пока нет.")
            result["ok"] = True
            result["summary"] = "Счёт ожидает оплаты. Статусы в боте и ЮKassa совпадают."
            return result
        if (
            payment_ok
            and state == "canceled"
            and refunded in (None, 0)
            and data.get("captured_at") is None
            and j.get("payment_state") == "canceled"
            and j.get("vpn_state") == "not_started"
            and j.get("tax_state") == "skipped"
            and local_refund == "none"
            and j.get("subscription_id") is None
            and not j.get("receipt_uuid")
            and not j.get("receipt_url")
            and not receipts
        ):
            add("ФНС", "Формирование чека пропущено. Локальных чеков нет.")
            result["ok"] = True
            result["summary"] = "Отмена подтверждена. Статусы в боте и ЮKassa совпадают."
            return result
        provider_ok=(payment_ok and refund_ok and state=="succeeded"
                     and j.get("payment_state")=="verified"
                     and local_refund in ("none","full_done"))
    except Exception:
        add("ЮKassa","Не удалось подтвердить данные")
    uid=j.get("receipt_uuid")
    if not uid:
        if j.get("tax_state") == "skipped" and not receipts and not j.get("receipt_url"):
            add("ФНС","Формирование чека пропущено по политике операции. Локальных чеков нет.")
            if provider_ok and j.get("vpn_state") == "done":
                result["ok"] = True
                result["summary"] = ("Оплата и возврат подтверждены; налоговая операция пропущена."
                                     if local_refund == "full_done" else
                                     "Оплата подтверждена; налоговая операция пропущена.")
        else:
            add("ФНС","Нет идентификатора чека. Отсутствие чека в ФНС не подтверждено.")
        return result
    try:
        if (len(receipts)!=1 or receipts[0]["receipt_uuid"]!=uid
                or money(receipts[0]["amount"])!=money(p["amount_rub"])
                or receipts[0]["user_id"]!=p["telegram_id"]):
            raise ValueError("Local receipt mismatch")
        state=await asyncio.wait_for((fiscal or fiscal_read)(path,uid,money(p["amount_rub"])),100)
        label={"active":"Действующий","refund":"Аннулирован: возврат средств","other_canceled":"Аннулирован: другая или неизвестная причина"}[state]
        add("ФНС",label)
        fiscal_ok=((state=="active" and j.get("tax_state")=="done" and j.get("refund_state")=="none")
                   or (state=="refund" and j.get("tax_state")=="canceled" and j.get("refund_state")=="full_done"))
        if not fiscal_ok:
            add("Чек","Расхождение с локальным статусом")
    except Exception:
        add("ФНС","Не удалось подтвердить состояние чека")
    if provider_ok and fiscal_ok and j.get("vpn_state")=="done":
        # The VPN state is local; no live VPN check is claimed.
        result["ok"]=True
        result["summary"]="Расхождений по оплате, возврату и чеку не обнаружено."
    return result
