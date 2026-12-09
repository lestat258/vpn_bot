"""Provider/receipt checks and explicitly confirmed local renewal reconciliation."""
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


def _renewal_reconciliation_facts(db,order_id,data):
    """Only a review-held, exact paid renewal with pre-write evidence qualifies."""
    import json
    from admin_key_removal import target,configured_servers
    from auto_renewal import pending
    from refund_access import blocks_renewal
    from expired_key_restore import state
    from subscription_renewal import frozen_limits
    from subscription_expiry_evidence import next_end,matches
    p=db.execute("SELECT * FROM payments WHERE id=?",(order_id,)).fetchone()
    if not p or not eligible_row(db,p["payment_id"]):
        raise ValueError("Order is outside the verified payment scope")
    p=dict(p)
    pid=p["payment_id"]
    j=db.execute("SELECT * FROM payment_processing WHERE payment_id=?",(pid,)).fetchone()
    if (p["status"]!="pending" or not j or
        tuple(j[k] for k in ("payment_state","vpn_state","refund_state","is_legacy"))!=
        ("verified","needs_review","none",0)):
        raise ValueError("Order is not held for VPN reconciliation")
    j=dict(j)
    if provider_state(p,data)!=("succeeded",0):
        raise ValueError("Provider payment or refund not confirmed")
    meta=data["metadata"]
    if meta.get("action")!="renew":
        raise ValueError("Explicit renewal required")
    if "evidence_json" not in {r[1] for r in db.execute("PRAGMA table_info(restricted_paid_renewal_ops)")}:
        raise ValueError("Pre-write evidence is unavailable")
    op=db.execute("SELECT * FROM restricted_paid_renewal_ops WHERE payment_id=?",(pid,)).fetchone()
    if not op or not op["evidence_json"]:
        raise ValueError("Pre-write evidence is unavailable")
    op=dict(op)
    ev=json.loads(op["evidence_json"])
    sid,owner=op["subscription_id"],op["telegram_id"]
    if (ev.get("version")!=1 or owner!=p["telegram_id"] or
        str(meta.get("subscription_id"))!=str(sid) or
        j.get("subscription_id") not in (None,sid) or
        ev["tariff_id"]!=p["tariff_id"] or
        op["state"] not in ("prepared","local_done")):
        raise ValueError("Renewal binding mismatch")
    from promo_reservations import registered,_match
    if registered(db,pid):
        promo=db.execute("SELECT * FROM promo_reservations WHERE payment_id=?",(pid,)).fetchone()
        _match(promo,meta,p["amount_rub"])
        if promo["state"]!="consumed":
            raise ValueError("Discount settlement is not confirmed")
    elif meta.get("promo_reservation_id"):
        raise ValueError("Discount binding is unavailable")
    key,ids=target(db,sid,owner)
    if (key["is_active"]!=1 or key["server_id"]!=ev["server_id"] or
        list(ids)!=ev["inbounds"] or pending(db,sid) or blocks_renewal(db,sid) or
        state(db,sid) in ("archived","archiving","restoring","review") or
        not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone()):
        raise ValueError("Subscription operation is held")
    if db.execute("""SELECT 1 FROM subscriptions WHERE id<>? AND
        (lower(xui_email)=lower(?) OR xui_client_uid=? OR xui_subid=?) LIMIT 1""",
        (sid,key["xui_email"],key["xui_client_uid"],key["xui_subid"])).fetchone():
        raise ValueError("Duplicate local identity")
    if db.execute("""SELECT 1 FROM restricted_paid_renewal_ops r
        LEFT JOIN payment_processing p ON p.payment_id=r.payment_id
        WHERE r.subscription_id=? AND r.payment_id<>? AND
        (r.state<>'local_done' OR COALESCE(p.vpn_state,'')<>'done') LIMIT 1""",(sid,pid)).fetchone():
        raise ValueError("Another renewal is unresolved")
    paid=frozen_limits(db,pid,owner,p["tariff_id"],ev["days"])
    if (paid[2],paid[1])!=(ev["traffic_bytes"],ev["ip_limit"]):
        raise ValueError("Frozen terms changed")
    old_ms,new_ms=op["original_expiry_ms"],op["target_expiry_ms"]
    if type(old_ms) is not int or type(new_ms) is not int or old_ms<=0 or new_ms<=old_ms:
        raise ValueError("Invalid renewal intent")
    end=next_end(ev["original_end"],old_ms,new_ms).isoformat()
    expected=(ev["original_end"],ev["original_tariff"],old_ms) if op["state"]=="prepared" else (end,p["tariff_id"],new_ms)
    if ((key["end_date"],key["tariff_id"])!=expected[:2] or
        not matches(db,sid,key["end_date"],expected[2],allow_legacy=op["state"]=="prepared")):
        raise ValueError("Local expiry changed")
    if op["state"]=="local_done":
        terms=db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms WHERE subscription_id=?",(sid,)).fetchone()
        if not terms or tuple(terms)!=paid[:2]:
            raise ValueError("Local paid terms changed")
    return p,j,op,ev,key,ids,paid,end,configured_servers(db)


def reconcile_paid_renewal(path,order_id,data,*,api_factory=None,expected_preview=None,automatic=False,notify_customer=False):
    """Read panel only; apply a confirmed local completion in one transaction.

    data must be the fresh authenticated provider_read result, not request data.
    Without expected_preview this function returns a credential-free preview,
    unless the internal worker explicitly requests automatic local completion.
    """
    if type(automatic) is not bool or (automatic and expected_preview is not None):
        raise ValueError("Invalid reconciliation mode")
    import hashlib
    import json
    from admin_key_removal import tx
    from admin_key_edit import assert_supported,verified_state
    from subscription_renewal import renewal_lock,renewal_fingerprint,store_paid_limits
    from subscription_expiry_evidence import record
    from dynamic_memberships import _other_panels
    from payment_ledger import PaymentLedger
    from missing_key_restore import invalidate
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    def read():
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
            db.row_factory=sqlite3.Row
            return _renewal_reconciliation_facts(db,order_id,data)
    first=read()
    sid=first[2]["subscription_id"]
    with renewal_lock(path,sid):
        original=read()
        if original!=first:
            raise ValueError("Order changed during verification")
        p,j,op,ev,key,ids,paid,end,servers=original
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            assert_supported(api)
            _other_panels(key,servers,api_factory)
            client,used=verified_state(api,key,ids)
            if ((client["expiryTime"],client["totalGB"],client["limitIp"])!=
                (op["target_expiry_ms"],paid[2],paid[1]) or used<ev["used_bytes"] or
                (paid[2] and used>=paid[2]) or
                renewal_fingerprint(api,key,ids,client)!=ev["fingerprint"]):
                raise ValueError("Full renewal effect not confirmed")
            # Bind confirmation to all stable local evidence. Never expose raw keys/tokens.
            fingerprint=hashlib.sha256(json.dumps(original,sort_keys=True,default=str).encode()).hexdigest()
            receipt={"order_id":order_id,"subscription_id":sid,"target_end":end,
                     "duration_days":ev["days"],"fingerprint":fingerprint}
            if expected_preview is None and not automatic:
                if read()!=original:
                    raise ValueError("Order changed")
                return receipt
            if not automatic and receipt!=expected_preview:
                raise ValueError("Confirmation stale")
            with tx(path) as db:
                if _renewal_reconciliation_facts(db,order_id,data)!=original:
                    raise ValueError("Order changed before completion")
                pid=p["payment_id"]
                if op["state"]=="prepared":
                    if db.execute("""UPDATE subscriptions SET end_date=?,tariff_id=?
                        WHERE id=? AND telegram_id=? AND end_date=? AND is_active=1
                        AND managed_by_vpn4us=1""",(end,p["tariff_id"],sid,key["telegram_id"],key["end_date"])).rowcount!=1:
                        raise ValueError("Subscription changed")
                    record(db,sid,end,op["target_expiry_ms"],"paid_renewal_reconciliation")
                    store_paid_limits(db,sid,paid,ev["days"])
                    invalidate(db,sid)
                    if db.execute("""UPDATE restricted_paid_renewal_ops SET state='local_done',
                        updated_at=CURRENT_TIMESTAMP WHERE payment_id=? AND state='prepared'""",(pid,)).rowcount!=1:
                        raise ValueError("Renewal journal changed")
                if db.execute("""UPDATE payment_processing SET vpn_state='processing'
                    WHERE payment_id=? AND vpn_state='needs_review' AND refund_state='none'""",(pid,)).rowcount!=1:
                    raise ValueError("Payment claim changed")
                PaymentLedger.complete_in_transaction(db,pid,sid,duration_days=ev["days"],action="renew")
                # The async caller owns a single post-commit notification attempt.
                # A crash before/during that attempt leaves pending for the normal
                # admin-notice grace period; no ambiguous send is replayed.
                if not notify_customer:
                    db.execute("""UPDATE purchase_admin_outbox SET customer_card='unconfirmed'
                        WHERE payment_id=? AND customer_card='pending'""",(pid,))
            return receipt
        finally:
            api.session.close()


def _reconciled_card_context(path,pid,receipt):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute("""SELECT p.telegram_id,t.name,t.duration_days,s.sub_url
            FROM payments p JOIN payment_processing j USING(payment_id)
            JOIN purchase_admin_outbox o USING(payment_id)
            JOIN checkout_terms t ON t.payment_id=p.payment_id AND t.telegram_id=p.telegram_id AND t.tariff_id=p.tariff_id
            JOIN subscriptions s ON s.id=j.subscription_id AND s.telegram_id=p.telegram_id
            JOIN users u ON u.telegram_id=p.telegram_id
            WHERE p.payment_id=? AND p.status='paid' AND j.vpn_state='done'
              AND j.refund_state='none' AND o.action='renew' AND o.customer_card='pending'
              AND o.subscription_id=s.id AND o.owner=p.telegram_id
              AND s.id=? AND s.end_date=? AND s.is_active=1
              AND s.managed_by_vpn4us=1 AND u.is_blocked=0
              AND s.tariff_id=p.tariff_id AND t.duration_days=?""",
            (pid,receipt["subscription_id"],receipt["target_end"],receipt["duration_days"])).fetchone()
        if not row or not isinstance(row["sub_url"],str) or not row["sub_url"].strip():
            raise ValueError("Reconciled card context unavailable")
        return dict(row)


async def _notify_reconciled_customer(path,pid,receipt,notifier=None):
    """Reuse the ordinary customer card after the only successful completion."""
    import logging
    from purchase_admin_notifications import customer_result
    from payment_fulfillment import _notify_completed_purchase
    try:
        details=await asyncio.to_thread(_reconciled_card_context,path,pid,receipt)
        sid=receipt["subscription_id"]
        await asyncio.wait_for(_notify_completed_purchase(
            path,pid,details["telegram_id"],sid,None,notifier,
            {"new_end_date":receipt["target_end"]},details["sub_url"],True,
            {"action":"renew","subscription_id":sid},details),30)
    except Exception as exc:
        logging.getLogger(__name__).warning("Reconciled customer card unconfirmed: %s",type(exc).__name__)
        try:
            await asyncio.to_thread(customer_result,path,pid,False)
        except Exception as error:
            logging.getLogger(__name__).warning("Card outcome not recorded: %s",type(error).__name__)


async def reconcile_order(path,order_id,*,expected_preview=None,provider=None,api_factory=None,automatic=False,notifier=None):
    snapshot=await asyncio.to_thread(order_snapshot,path,order_id)
    if not snapshot:
        raise ValueError("Order not found")
    pid=snapshot[0]["payment_id"]
    data=await asyncio.wait_for((provider or provider_read)(path,pid),20)
    committed=automatic or expected_preview is not None
    receipt=await asyncio.to_thread(reconcile_paid_renewal,path,order_id,data,
        api_factory=api_factory,expected_preview=expected_preview,automatic=automatic,
        notify_customer=committed)
    if committed:
        await _notify_reconciled_customer(path,pid,receipt,notifier)
    return receipt


def due_paid_reconciliations(path,limit=1):
    """Reserve bounded read-only verification attempts, never an external write."""
    from admin_key_removal import tx
    if type(limit) is not int or not 1<=limit<=10:
        raise ValueError("Invalid reconciliation batch")
    with tx(path) as db:
        if "evidence_json" not in {r[1] for r in db.execute("PRAGMA table_info(restricted_paid_renewal_ops)")}:
            return []
        db.execute("""CREATE TABLE IF NOT EXISTS paid_reconciliation_checks(
            payment_id TEXT PRIMARY KEY,checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        rows=db.execute("""SELECT p.id,p.payment_id
            FROM restricted_paid_renewal_ops r
            JOIN payments p ON p.payment_id=r.payment_id AND p.telegram_id=r.telegram_id
            JOIN payment_processing j ON j.payment_id=p.payment_id
            LEFT JOIN paid_reconciliation_checks c ON c.payment_id=p.payment_id
            WHERE r.evidence_json IS NOT NULL AND r.state IN ('prepared','local_done')
              AND p.status='pending' AND p.tariff_id>0 AND p.amount_rub>0
              AND j.payment_state='verified' AND j.vpn_state='needs_review'
              AND j.refund_state='none' AND j.is_legacy=0
              AND (c.checked_at IS NULL OR c.checked_at<=datetime('now','-5 minutes'))
            ORDER BY COALESCE(c.checked_at,''),p.id LIMIT ?""",(limit,)).fetchall()
        db.executemany("""INSERT INTO paid_reconciliation_checks(payment_id) VALUES(?)
            ON CONFLICT(payment_id) DO UPDATE SET checked_at=CURRENT_TIMESTAMP""",
            [(r[1],) for r in rows])
        return [r[0] for r in rows]


async def drain_paid_reconciliations(path,*,provider=None,api_factory=None,notifier=None,limit=1):
    """Only close fully proven renewal effects. Never call provisioning or tax."""
    import logging
    log=logging.getLogger(__name__)
    for order_id in await asyncio.to_thread(due_paid_reconciliations,path,limit):
        try:
            await reconcile_order(path,order_id,provider=provider,
                api_factory=api_factory,automatic=True,notifier=notifier)
        except Exception as exc:
            log.warning("Automatic renewal reconciliation held order=%s error=%s",order_id,type(exc).__name__)
        else:
            log.info("Automatic renewal reconciliation completed order=%s",order_id)
