"""Durable, source-bound bonus-day campaign checkouts.

Every invoice is an ordinary native payment with frozen checkout_terms and a
separate reservation. The promo_reservation_id marker deliberately causes older
versions to refuse an unknown campaign order rather than issue it incorrectly.
No automatic retries after ambiguous provider creation; recovery is read-only.
"""
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime,timedelta,timezone
from pathlib import Path
from balance_ledger import kopecks,rubles
from marketing_campaigns import exists,tx,effective_state,catalog_snapshot,revision
from marketing_schema import CLAIMS,CLAIM_INDEXES,upgrade,percent,list_price,validate_offer,allows_renewals


class CampaignBusy(RuntimeError):
    pass


class CampaignConflict(ValueError):
    pass


TABLE="marketing_claims"


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS marketing_visits (
        campaign_id INTEGER NOT NULL REFERENCES marketing_campaigns(id),
        source_code TEXT NOT NULL REFERENCES marketing_sources(code),
        telegram_id INTEGER NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(source_code,telegram_id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_marketing_visits_campaign
        ON marketing_visits(campaign_id,telegram_id)""")
    db.execute(CLAIMS)
    for sql in CLAIM_INDEXES:
        db.execute(sql)


def open_for(db,owner):
    return exists(db,TABLE) and bool(db.execute("""SELECT 1 FROM marketing_claims
        WHERE telegram_id=? AND state IN ('reserved','attached') LIMIT 1""",(owner,)).fetchone())


def registered(db,payment_id):
    return exists(db,TABLE) and bool(db.execute("SELECT 1 FROM marketing_claims WHERE payment_id=?",(payment_id,)).fetchone())


def has_unbound_db(db):
    return exists(db,TABLE) and bool(db.execute("SELECT 1 FROM marketing_claims WHERE state='reserved' LIMIT 1").fetchone())


def _owner(owner):
    if type(owner) is not int or not 0<owner<2**63:
        raise CampaignConflict("Некорректный пользователь")
    return owner


def _source(db,code):
    if not isinstance(code,str) or not re.fullmatch(r"m_[a-f0-9]{24}",code) or not exists(db):
        return None
    return db.execute("""SELECT c.*,s.code AS source_code,s.label AS source_label
        FROM marketing_campaigns c JOIN marketing_sources s ON s.campaign_id=c.id
        WHERE s.code=?""",(code,)).fetchone()


def _previous(db,owner):
    return db.execute("""SELECT id,payment_id,tariff_id,amount_rub,status,telegram_id FROM payments
        WHERE telegram_id=? AND tariff_id>0 AND amount_rub>0 AND status='pending'
        ORDER BY id""",(owner,)).fetchall()


def _ordinary_unpaid(db,p):
    # Only independently bound ordinary invoices can coexist with a new-key
    # campaign. Ambiguous creation, verified fulfillment and promo holds stay blocked.
    from payment_origin import historical
    from promo_reservations import registered as promo_registered
    pid=p["payment_id"]
    if historical(db,pid) or promo_registered(db,pid) or registered(db,pid):
        return False
    if not exists(db,"ordinary_checkout_attempts_v23") or not exists(db,"checkout_terms"):
        return False
    if exists(db,"payment_processing") and db.execute(
            "SELECT 1 FROM payment_processing WHERE payment_id=?",(pid,)).fetchone():
        return False
    return bool(db.execute("""SELECT 1 FROM ordinary_checkout_attempts_v23 a JOIN checkout_terms t
        USING(checkout_id) WHERE a.payment_id=? AND t.payment_id=a.payment_id
        AND a.state='attached' AND a.telegram_id=? AND t.telegram_id=a.telegram_id
        AND a.tariff_id=? AND t.tariff_id=a.tariff_id""",
        (pid,p["telegram_id"],p["tariff_id"])).fetchone())


def _eligibility(db,row,owner,previous):
    if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone():
        return "Акция недоступна для этой учётной записи."
    if open_for(db,owner):
        return "У вас уже есть незавершённый акционный счёт."
    if exists(db,TABLE):
        if db.execute("""SELECT 1 FROM marketing_claims WHERE campaign_id=? AND telegram_id=?
            AND state<>'released' LIMIT 1""",(row["id"],owner)).fetchone():
            return "Вы уже участвовали в этой акции."
        if row["max_uses"] is not None and db.execute("""SELECT COUNT(*) FROM marketing_claims
            WHERE campaign_id=? AND state<>'released'""",(row["id"],)).fetchone()[0]>=row["max_uses"]:
            return "Лимит участников исчерпан."
    from promo_reservations import has_open
    from promo_first_purchase import first_purchase_reason,exists as has_table
    if has_open(db,owner):
        return "Сначала проверьте предыдущий счёт с промокодом."
    if previous and (row["audience"]=="new" or not all(_ordinary_unpaid(db,p) for p in previous)):
        return "Сначала проверьте предыдущий счёт."
    if has_table(db,"ordinary_checkout_attempts_v23") and db.execute("""SELECT 1 FROM ordinary_checkout_attempts_v23
        WHERE telegram_id=? AND state='started' LIMIT 1""",(owner,)).fetchone():
        return "Предыдущий счёт требует сверки."
    reason=first_purchase_reason(db,owner)
    if row["audience"]=="new" and reason is not None:
        return "Акция только для пользователей без платных покупок."
    if row["audience"]=="existing" and reason!="paid":
        return "Акция только для ранее оплачивавших пользователей."
    return None


def _quote(db,row,owner,now=None):
    if row is None:
        return {"available":False,"reason":"Акция не найдена или завершена.","open":open_for(db,owner)}
    if effective_state(row,now)!="active":
        return {"available":False,"reason":"Акция пока недоступна или завершена.","open":open_for(db,owner)}
    result=dict(row)
    result["allow_renewals"]=allows_renewals(row)
    result["discount_percent"]=percent(row)
    result["list_price_kopecks"]=list_price(row)
    result["open"]=open_for(db,owner)
    try:
        from tariff_schedule import check_checkout
        check_checkout(db,row["tariff_id"],list_price(row))
        snapshot=catalog_snapshot(db,row)
        _,_,name,days,traffic,ip=snapshot
    except (ValueError,TypeError):
        return {**result,"available":False,"reason":"Условия тарифа изменились. Акция временно недоступна."}
    previous=_previous(db,owner)
    from promo_reservations import has_open
    result["previous_count"]=len(previous)
    result["promo_open"]=has_open(db,owner)
    reason=_eligibility(db,row,owner,previous)
    from tariff_device_limits import get
    devices=get(db,row["tariff_id"])
    tag=hashlib.sha256(json.dumps([revision(row),name,days,traffic,ip,devices,
         [p["payment_id"] for p in previous]],
         ensure_ascii=False,separators=(",",":")).encode()).hexdigest()[:16]
    return {**result,"name":name,"traffic_gb":traffic,"ip_limit":ip,"device_limit":devices,
            "tag":tag,"available":reason is None,"reason":reason}


def visit(path,code,owner,*,now=None):
    _owner(owner)
    with tx(path) as db:
        row=_source(db,code)
        if row is not None and effective_state(row,now)=="active" and db.execute(
                "SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone():
            ensure_schema(db)
            db.execute("INSERT OR IGNORE INTO marketing_visits(campaign_id,source_code,telegram_id) VALUES(?,?,?)",
                       (row["id"],code,owner))
        return _quote(db,row,owner,now)


def reserve(path,checkout_id,owner,code,tag,*,now=None,subscription_id=None,expected_terms=None):
    _owner(owner)
    if not isinstance(checkout_id,str) or not re.fullmatch(r"[a-f0-9]{64}",checkout_id):
        raise CampaignConflict("Некорректный счёт")
    upgrade(path)
    with tx(path) as db:
        row=_source(db,code)
        q=_quote(db,row,owner,now)
        if not q["available"]:
            raise CampaignBusy(q["reason"])
        if tag!=q["tag"]:
            raise CampaignConflict("Условия изменились. Откройте ссылку акции заново.")
        if not exists(db,"marketing_visits") or not db.execute("""SELECT 1 FROM marketing_visits
            WHERE campaign_id=? AND source_code=? AND telegram_id=?""",(row["id"],code,owner)).fetchone():
            raise CampaignConflict("Откройте ссылку акции заново.")
        if subscription_id is not None:
            if not allows_renewals(row) or expected_terms is None:
                raise CampaignConflict("Продление по акции недоступно.")
            if tuple(expected_terms)!=(owner,row["tariff_id"],q["name"],row["paid_days"],q["traffic_gb"],q["ip_limit"]):
                raise CampaignConflict("Условия тарифа изменились. Откройте акцию заново.")
        ensure_schema(db)
        from order_terms import ensure_schema as ensure_terms
        ensure_terms(db)
        db.execute("""INSERT INTO checkout_terms(checkout_id,telegram_id,tariff_id,name,duration_days,traffic_gb,ip_limit)
            VALUES(?,?,?,?,?,?,?)""",(checkout_id,owner,row["tariff_id"],q["name"],
            row["paid_days"]+row["bonus_days"],q["traffic_gb"],q["ip_limit"]))
        from order_terms import save_devices
        save_devices(db,checkout_id,q["device_limit"])
        db.execute("""INSERT INTO marketing_claims(checkout_id,campaign_id,source_code,telegram_id,tariff_id,
            price_kopecks,paid_days,bonus_days,discount_percent,list_price_kopecks,state) VALUES(?,?,?,?,?,?,?,?,?,?,'reserved')""",
            (checkout_id,row["id"],code,owner,row["tariff_id"],row["price_kopecks"],row["paid_days"],row["bonus_days"],percent(row),list_price(row) if percent(row) else None))
        if subscription_id is not None:
            from marketing_renewal_target import bind
            bind(db,checkout_id,owner,subscription_id)
        return _claim(db,db.execute("SELECT * FROM marketing_claims WHERE checkout_id=?",(checkout_id,)).fetchone()),q["name"]


def _claim(db,row):
    if row is None:
        return None
    from marketing_renewal_target import metadata_target
    result=dict(row)
    result.update(metadata_target(db,row["checkout_id"],row["telegram_id"]))
    return result


def metadata_for(row):
    return {"promo_reservation_id":row["checkout_id"],"marketing_campaign_id":str(row["campaign_id"]),
            "marketing_source":row["source_code"],"telegram_id":str(row["telegram_id"]),
            "tariff_id":str(row["tariff_id"]),
            "action":row["action"] if "action" in row.keys() else "new_key",
            "subscription_id":row["subscription_id"] if "subscription_id" in row.keys() else ""}


def has_marker(metadata):
    return isinstance(metadata,dict) and ("marketing_campaign_id" in metadata or "marketing_source" in metadata)


def match(row,metadata,amount):
    if not isinstance(metadata,dict) or kopecks(amount,positive=True)!=row["price_kopecks"]:
        raise CampaignConflict("Акционная сумма не совпадает")
    for key,value in metadata_for(row).items():
        if key=="subscription_id" and value=="" and metadata.get(key) in (None,""):
            continue
        if str(metadata.get(key))!=str(value):
            raise CampaignConflict("Акционный счёт не совпадает")


def _terms(db,row):
    validate_offer(row)
    terms=db.execute("""SELECT telegram_id,tariff_id,duration_days,payment_id FROM checkout_terms
        WHERE checkout_id=?""",(row["checkout_id"],)).fetchone()
    if not terms or tuple(terms)!=(row["telegram_id"],row["tariff_id"],row["paid_days"]+row["bonus_days"],row["payment_id"]):
        raise CampaignConflict("Условия акционного счёта не совпадают")


def attach(path,checkout_id,payment_id,metadata,amount):
    if not isinstance(payment_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",payment_id):
        raise CampaignConflict("Некорректный идентификатор счёта")
    with tx(path) as db:
        row=_claim(db,db.execute("SELECT * FROM marketing_claims WHERE checkout_id=?",(checkout_id,)).fetchone())
        if not row:
            raise CampaignConflict("Акционный счёт не найден")
        match(row,metadata,amount)
        _terms(db,row)
        if row["state"]!="reserved":
            if row["payment_id"]==payment_id:
                return False
            raise CampaignConflict("Счёт уже связан с другой оплатой")
        db.execute("""INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status)
            VALUES(?,?,?,?,'pending')""",(payment_id,row["telegram_id"],row["tariff_id"],str(rubles(row["price_kopecks"]))))
        from order_terms import bind
        bind(db,checkout_id,payment_id)
        db.execute("UPDATE marketing_claims SET payment_id=?,state='attached' WHERE checkout_id=?",(payment_id,checkout_id))
        return True


def _payment_row(db,payment_id):
    if not exists(db,TABLE):
        return None
    return _claim(db,db.execute("SELECT * FROM marketing_claims WHERE payment_id=?",(payment_id,)).fetchone())


def validate_binding_db(db,payment_id,metadata,amount):
    row=_payment_row(db,payment_id)
    if row is None:
        if has_marker(metadata):
            raise CampaignConflict("Акционный счёт не зарегистрирован")
        return False
    match(row,metadata,amount)
    _terms(db,row)
    return True


def validate_binding(path,payment_id,metadata,amount):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        return validate_binding_db(db,payment_id,metadata,amount)


def settle(db,payment_id,metadata,amount,status):
    if status not in ("succeeded","canceled"):
        raise CampaignConflict("Неподтверждённое состояние")
    row=_payment_row(db,payment_id)
    if row is None:
        raise CampaignConflict("Акционный счёт не зарегистрирован")
    match(row,metadata,amount)
    _terms(db,row)
    pay=db.execute("SELECT telegram_id,tariff_id,amount_rub,status FROM payments WHERE payment_id=?",(payment_id,)).fetchone()
    allowed=("paid","pending") if status=="succeeded" else ("pending","canceled")
    if not pay or tuple(pay[:2])!=(row["telegram_id"],row["tariff_id"]) or kopecks(pay[2])!=row["price_kopecks"] or pay[3] not in allowed:
        raise CampaignConflict("Локальная оплата не совпадает")
    target="consumed" if status=="succeeded" else "released"
    if row["state"]==target:
        return "done"
    if row["state"]!="attached":
        raise CampaignConflict("Противоречивое состояние счёта")
    db.execute("UPDATE marketing_claims SET state=? WHERE checkout_id=?",(target,row["checkout_id"]))
    return target


def recover_verified_binding(path,payment_id,metadata,amount):
    if not has_marker(metadata):
        return False
    checkout_id=metadata.get("promo_reservation_id")
    with closing(sqlite3.connect(path)) as db:
        db.row_factory=sqlite3.Row
        if not exists(db,TABLE):
            return False
        row=_claim(db,db.execute("SELECT * FROM marketing_claims WHERE checkout_id=?",(checkout_id,)).fetchone())
        if row is None:
            return False
        match(row,metadata,amount)
    attach(path,checkout_id,payment_id,metadata,amount)
    return True


def paid_days_for(db,payment_id,duration):
    """Paid duration for referral rewards, not the longer entitlement."""
    row=_payment_row(db,payment_id)
    if row is None:
        return duration
    _terms(db,row)
    if row["state"]!="consumed" or duration!=row["paid_days"]+row["bonus_days"]:
        raise CampaignConflict("Акционная выдача не подтверждена")
    return row["paid_days"]


def validate_fulfillment(path,payment_id,metadata,amount,duration):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        if validate_binding_db(db,payment_id,metadata,amount):
            paid_days_for(db,payment_id,duration)


def verify_renewal_target(db,payment_id,owner,sid):
    """Call under the subscription lock before a paid write."""
    if not exists(db,TABLE):
        return
    row=db.execute("SELECT checkout_id,telegram_id FROM marketing_claims WHERE payment_id=?",(payment_id,)).fetchone()
    if row is None:
        return
    from marketing_renewal_target import verify_live_target
    if row[1]!=owner or verify_live_target(db,row[0],owner)!=sid:
        raise CampaignConflict("Акционный ключ изменился; требуется сверка")


def _provider_fields(payment,row):
    from payment_mode import require_provider_mode
    from promo_checkout import provider_fields
    require_provider_mode(getattr(payment,"test",None))
    return provider_fields(payment,metadata_for(row),row["price_kopecks"])


def create_checkout(path,provider,checkout_id,owner,code,tag,username,*,subscription_id=None):
    if not isinstance(username,str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}",username):
        raise CampaignConflict("Бот не определён")
    from promo_first_purchase import owner_checkout_lock
    from tariff_schedule import apply_due
    from promo_checkout import payment_link
    from contextlib import nullcontext
    from subscription_renewal import renewal_lock
    if subscription_id is not None and (type(subscription_id) is not int or not 0<subscription_id<2**63):
        raise CampaignConflict("Некорректный ключ")
    with owner_checkout_lock(path,owner), (renewal_lock(path,subscription_id) if subscription_id is not None else nullcontext()):
        apply_due(path)
        expected=None
        if subscription_id is not None:
            from payment_ledger import deferred_renewal_pending, unresolved_paid_renewal
            from subscription_renewal import checkout_preflight
            with closing(sqlite3.connect(path)) as db:
                db.row_factory=sqlite3.Row
                offer=_quote(db,_source(db,code),owner)
                if not offer["available"] or not offer.get("allow_renewals") or offer["tag"]!=tag:
                    raise CampaignConflict("Продление по акции недоступно. Откройте ссылку заново.")
                if deferred_renewal_pending(db,owner,subscription_id) or unresolved_paid_renewal(db,owner,subscription_id):
                    raise CampaignConflict("Предыдущее продление требует сверки.")
            try:
                expected=checkout_preflight(path,subscription_id,owner,offer["tariff_id"],rubles(list_price(offer)),campaign=True)
            except Exception as exc:
                raise CampaignConflict("Не удалось подтвердить возможность продления этого ключа.") from exc
        row,name=reserve(path,checkout_id,owner,code,tag,subscription_id=subscription_id,expected_terms=expected)
        description=(f"VPN: {row['paid_days']} дней, скидка {percent(row)}%" if percent(row)
                     else f"VPN: {row['paid_days']} + {row['bonus_days']} дней (акция), всего {row['paid_days']+row['bonus_days']} дней")
        payload={"amount":{"value":f"{rubles(row['price_kopecks']):.2f}","currency":"RUB"},
            "confirmation":{"type":"redirect","return_url":f"https://t.me/{username}"},
            "capture":True,"description":description[:128],
            "metadata":{k:str(v) for k,v in metadata_for(row).items()}}
        payment=provider.create(payload,checkout_id)
        pid=_provider_fields(payment,row)
        attach(path,checkout_id,pid,payment.metadata,payment.amount.value)
        return row,pid,payment_link(payment) if payment.status=="pending" and payment.paid is False else None


def open_claim(path,owner):
    _owner(owner)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        if not exists(db,TABLE):
            return None
        row=db.execute("""SELECT * FROM marketing_claims WHERE telegram_id=?
            AND state IN ('reserved','attached')""",(owner,)).fetchone()
        return _claim(db,row)


def _recover_payment(provider,row):
    if not callable(getattr(provider,"list",None)):
        return None
    created=datetime.fromisoformat(row["created_at"]).replace(tzinfo=timezone.utc)
    params={"created_at.gte":(created-timedelta(minutes=5)).isoformat().replace("+00:00","Z"),"limit":100}
    found=set()
    cursors=set()
    for _ in range(3):
        page=provider.list(dict(params))
        for item in page.items:
            meta=getattr(item,"metadata",None)
            if isinstance(meta,dict) and meta.get("promo_reservation_id")==row["checkout_id"]:
                found.add(_provider_fields(item,row))
        cursor=page.next_cursor
        if not cursor:
            break
        if cursor in cursors:
            return None
        cursors.add(cursor)
        params["cursor"]=cursor
    else:
        return None
    if len(found)!=1:
        return None
    pid=next(iter(found))
    payment=provider.find_one(pid)
    if _provider_fields(payment,row)!=pid:
        raise CampaignConflict("Несовпадение счёта")
    return payment


def check_open(path,provider,owner):
    """A missing provider order never frees the place. Only verified cancellation does."""
    from promo_checkout import payment_link
    from promo_first_purchase import owner_checkout_lock
    with owner_checkout_lock(path,owner):
        row=open_claim(path,owner)
        if not row:
            return "none",None,None
        if row["state"]=="reserved":
            payment=_recover_payment(provider,row)
            if payment is None:
                return "review",None,None
            pid=_provider_fields(payment,row)
            attach(path,row["checkout_id"],pid,payment.metadata,payment.amount.value)
        else:
            pid=row["payment_id"]
            payment=provider.find_one(pid)
            if _provider_fields(payment,row)!=pid:
                raise CampaignConflict("Несовпадение счёта")
        if payment.status=="pending" and payment.paid is False:
            return "pending",row["price_kopecks"],payment_link(payment)
        if payment.status=="succeeded" and payment.paid is True:
            # The webhook is the only fulfillment path.
            return "paid",row["price_kopecks"],None
        if payment.status=="canceled" and payment.paid is False and getattr(payment,"captured_at",None) is None:
            from refund_fulfillment import record_canceled
            state=record_canceled(path,pid,metadata=payment.metadata,amount=payment.amount.value)
            return ("canceled" if state=="done" else "review"),None,None
        return "review",None,None


def completed_campaign(db,payment_id):
    """Use only the frozen, consumed claim; no inference from tariff or source visits."""
    if not exists(db,TABLE):
        return None
    # Query only the immutable claim, never the current tariff or campaign.
    row=db.execute("""SELECT * FROM marketing_claims
        WHERE payment_id=? AND state='consumed'""",(payment_id,)).fetchone()
    if row is None:
        return None
    cols=[r[1] for r in db.execute("PRAGMA table_info(marketing_claims)")]
    result=dict(zip(cols,row))
    validate_offer(result)
    return result


def completed_campaign_for(path,payment_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        return completed_campaign(db,payment_id)


def check_previous(path,owner,provider):
    """Check at most five owner-bound pending invoices. Never create/cancel
    a provider payment; synchronize only independently confirmed cancellation."""
    _owner(owner)
    from payment_mode import require_provider_mode
    from promo_reservations import validate_binding
    from refund_fulfillment import record_canceled
    from payment_origin import historical
    from payment_admin_check import provider_state
    from promo_checkout import payment_link
    result=[]
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        rows=[dict(p) for p in _previous(db,owner)[:5] if not historical(db,p["payment_id"])]
    for p in rows:
        try:
            payment=provider.find_one(p["payment_id"])
            require_provider_mode(getattr(payment,"test",None))
            amount=getattr(payment,"amount",None)
            data={"id":getattr(payment,"id",None),"status":getattr(payment,"status",None),
                "paid":getattr(payment,"paid",None),"metadata":getattr(payment,"metadata",None),
                "amount":{"currency":getattr(amount,"currency",None),"value":getattr(amount,"value",None)}}
            refunded=getattr(payment,"refunded_amount",None)
            if refunded is not None:
                data["refunded_amount"]={"currency":refunded.currency,"value":refunded.value}
            state,refund=provider_state(p,data)
            validate_binding(path,p["payment_id"],data["metadata"],amount.value)
            if state=="canceled" and refund in (None,0) and getattr(payment,"captured_at",None) is None:
                status=record_canceled(path,p["payment_id"],metadata=data["metadata"],amount=amount.value)
                state="canceled" if status=="done" else "review"
            elif state=="succeeded":
                state="paid"
            result.append((p["id"],state))
        except Exception:
            result.append((p["id"],"review"))
    return result
