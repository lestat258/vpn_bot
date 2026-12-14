"""Campaign catalog, explicit lifecycle and source reporting; no provider writes."""
import re
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from balance_ledger import kopecks,rubles
from marketing_schema import CAMPAIGNS,upgrade,percent,list_price,discounted_price,validate_offer,allows_renewals,ensure_renewal_scope

MSK=ZoneInfo("Europe/Moscow")
AUDIENCES={"all":"Все пользователи","new":"Без оплаченных покупок","existing":"Ранее оплачивавшие"}
SOURCES={"story":"Истории Telegram","post":"Публикации Telegram","personal":"Личные сообщения","other":"Другой источник"}
TABLE="marketing_campaigns"

def exists(db,name=TABLE):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None

def ensure_schema(db):
    db.execute(CAMPAIGNS)
    ensure_renewal_scope(db)
    db.execute("""CREATE TABLE IF NOT EXISTS marketing_sources (
        id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES marketing_campaigns(id),
        kind TEXT NOT NULL CHECK(kind IN ('story','post','personal','other')),
        label TEXT NOT NULL, code TEXT NOT NULL UNIQUE,
        UNIQUE(campaign_id,label)
    )""")

@contextmanager
def tx(path):
    with closing(sqlite3.connect(path,timeout=15)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        db.row_factory=sqlite3.Row
        with db:
            yield db

def clean(value,limit,required=True):
    if not isinstance(value,str):
        raise ValueError("Некорректный тип текста")

    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()

    if required and not value:
        raise ValueError("Обязательное текстовое поле не заполнено")

    if len(value) > limit:
        raise ValueError(
            f"Превышен лимит текста: {len(value)} из {limit} символов"
        )

    for c in value:
        if unicodedata.category(c).startswith("C") and c != "\n":
            raise ValueError(
                f"Недопустимый символ в тексте: U+{ord(c):04X}"
            )

    return value

def number(raw,low,high):
    if type(raw) is int:
        value=raw
    elif isinstance(raw,str) and re.fullmatch(r"[0-9]{1,10}",raw):
        value=int(raw)
    else:
        raise ValueError("Введите целое число")
    if not low<=value<=high:
        raise ValueError("Число вне допустимого диапазона")
    return value

def day(raw):
    if not isinstance(raw,str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",raw):
        raise ValueError("Укажите дату")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError("Некорректная дата") from None

def terms(start,end):
    a,b=day(start),day(end)
    if a>b or (b-a).days>365 or not 2020<=a.year<=2100 or not 2020<=b.year<=2100:
        raise ValueError("Некорректный период акции")
    return tuple(datetime.combine(d,time.min,MSK).astimezone(timezone.utc).isoformat()
                 for d in (a,b+timedelta(days=1)))

def _draft_values(db,*,title,description,start,end,tariff_id,bonus_days,audience,max_uses="",discount_percent="0",offer_type="",allow_renewals="0"):
    title=clean(title,80)
    if "\n" in title:
        raise ValueError("Название должно быть одной строкой")
    description=clean(description,1000,False)
    starts,ends=terms(start,end)
    tariff_id=number(tariff_id,1,2147483647)
    discount=number(discount_percent or "0",0,90)
    if offer_type not in ("","bonus","discount") or (offer_type=="discount" and not discount) or (offer_type=="bonus" and discount):
        raise ValueError("Выберите корректный вид акции и условия")
    if discount:
        bonus_days=number(bonus_days or "0",0,0)
    else:
        bonus_days=number(bonus_days,1,365)
    renewals=number(allow_renewals or "0",0,1)
    if audience not in AUDIENCES:
        raise ValueError("Неизвестная аудитория")
    limit=None if max_uses=="" else number(max_uses,1,100000)
    from tariff_visibility import predicate
    t=db.execute("""SELECT name,price_rub,duration_days FROM tariffs WHERE id=? AND """+predicate(db,"campaign")+"""
        AND lower(trim(name))<>'admin tariff'""",(tariff_id,)).fetchone()
    if t is None or type(t["duration_days"]) is not int or not 1<=t["duration_days"]<=3650 or t["duration_days"]+bonus_days>3660:
        raise ValueError("Выберите действующий платный тариф. Общий срок не более 3660 дней.")
    try:
        price=kopecks(t["price_rub"],positive=True)
    except (ValueError,TypeError):
        raise ValueError("Выберите действующий платный тариф") from None
    effective=discounted_price(price,discount) if discount else price
    return (title,description,starts,ends,tariff_id,effective,t["duration_days"],bonus_days,audience,limit,discount,price if discount else None,renewals)


def _insert(db,values):
    return db.execute("""INSERT INTO marketing_campaigns(title,description,starts_at,ends_at,tariff_id,
        price_kopecks,paid_days,bonus_days,audience,max_uses,discount_percent,list_price_kopecks,allow_renewals) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",values).lastrowid


def create(path,**fields):
    upgrade(path)
    with tx(path) as db:
        ensure_schema(db)
        return _insert(db,_draft_values(db,**fields))


FIELDS=("title","description","starts_at","ends_at","tariff_id","price_kopecks","paid_days","bonus_days","audience","max_uses")


def revision(row):
    values=[row["id"],row["state"],*(row[k] for k in FIELDS)]
    if percent(row):
        values.extend((percent(row),list_price(row)))
    if allows_renewals(row):
        values.append("renewals_enabled")
    return hashlib.sha256(json.dumps(values,
        ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def _current(db,campaign_id,expected):
    campaign_id=number(campaign_id,1,2147483647)
    if not exists(db):
        raise ValueError("Акция не найдена")
    row=db.execute("SELECT * FROM marketing_campaigns WHERE id=?",(campaign_id,)).fetchone()
    if not row or not isinstance(expected,str) or revision(row)!=expected:
        raise ValueError("Акция изменилась. Обновите страницу.")
    return row


def edit(path,campaign_id,expected,**fields):
    upgrade(path)
    with tx(path) as db:
        row=_current(db,campaign_id,expected)
        if row["state"]!="draft":
            raise ValueError("Редактировать можно только черновик")
        values=_draft_values(db,**fields)
        db.execute("""UPDATE marketing_campaigns SET title=?,description=?,starts_at=?,ends_at=?,tariff_id=?,
            price_kopecks=?,paid_days=?,bonus_days=?,audience=?,max_uses=?,discount_percent=?,list_price_kopecks=?,allow_renewals=? WHERE id=?""",(*values,campaign_id))


def duplicate(path,campaign_id,expected):
    upgrade(path)
    with tx(path) as db:
        row=_current(db,campaign_id,expected)
        # Snapshot is preserved until the copy is explicitly edited. Sources
        # and claims are never cloned; old links must not change meaning.
        values=[row[k] for k in FIELDS]+[percent(row),list_price(row) if percent(row) else None,int(allows_renewals(row))]
        values[0]=row["title"][:70]+" (копия)"
        return _insert(db,values)


def delete_draft(path,campaign_id,expected):
    with tx(path) as db:
        row=_current(db,campaign_id,expected)
        if row["state"]!="draft":
            raise ValueError("Удалить можно только неопубликованный черновик")
        for table in ("marketing_visits","marketing_claims"):
            if exists(db,table) and db.execute("SELECT 1 FROM "+table+" WHERE campaign_id=? LIMIT 1",(campaign_id,)).fetchone():
                raise ValueError("У акции уже есть история участия")
        db.execute("DELETE FROM marketing_sources WHERE campaign_id=?",(campaign_id,))
        db.execute("DELETE FROM marketing_campaigns WHERE id=?",(campaign_id,))


def source_remove(path,campaign_id,expected,source_code):
    with tx(path) as db:
        row=_current(db,campaign_id,expected)
        if row["state"]!="draft":
            raise ValueError("Удалять источник можно только из черновика")
        if not isinstance(source_code,str) or not re.fullmatch(r"m_[a-f0-9]{24}",source_code):
            raise ValueError("Источник не найден")
        if db.execute("DELETE FROM marketing_sources WHERE campaign_id=? AND code=?",
                      (campaign_id,source_code)).rowcount!=1:
            raise ValueError("Источник не найден")


def _now(now=None):
    value=datetime.now(timezone.utc) if now is None else now
    if not isinstance(value,datetime) or value.tzinfo is None:
        raise ValueError("Неизвестное время")
    return value.astimezone(timezone.utc)


def effective_state(row,now=None):
    stamp=_now(now)
    if row["state"]=="active":
        if stamp>=datetime.fromisoformat(row["ends_at"]):
            return "expired"
        if stamp<datetime.fromisoformat(row["starts_at"]):
            return "scheduled"
    return row["state"]


def catalog_snapshot(db,row):
    from order_terms import catalog_terms
    validate_offer(row)
    terms_now=catalog_terms(db,1,row["tariff_id"],list_price(row),campaign=True)
    if terms_now[3]!=row["paid_days"]:
        raise ValueError("Тариф или срок изменился. Создайте актуальный черновик.")
    return terms_now


def change_state(path,campaign_id,expected,target,*,now=None):
    if target not in ("active","paused","ended"):
        raise ValueError("Неизвестное действие")
    stamp=_now(now)
    with tx(path) as db:
        row=_current(db,campaign_id,expected)
        if target not in {"draft":("active",),"active":("paused","ended"),"paused":("active","ended")}.get(row["state"],()):
            raise ValueError("Недопустимый переход статуса")
        if target=="active":
            if stamp>=datetime.fromisoformat(row["ends_at"]):
                raise ValueError("Срок акции истёк")
            from tariff_schedule import check_checkout
            check_checkout(db,row["tariff_id"],list_price(row))
            catalog_snapshot(db,row)
            if not bot_username(db):
                raise ValueError("Имя запущенного Telegram-бота не подтверждено")
            if not db.execute("SELECT 1 FROM marketing_sources WHERE campaign_id=? LIMIT 1",(campaign_id,)).fetchone():
                raise ValueError("Добавьте хотя бы один источник")
        db.execute("UPDATE marketing_campaigns SET state=? WHERE id=?",(target,campaign_id))


def remember_bot(path,username,bot_id,running_token):
    """Only invoked after successful Telegram get_me. No token in link data."""
    if not isinstance(username,str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}",username) or type(bot_id) is not int or bot_id<=0:
        raise ValueError("Не удалось определить бота")
    with tx(path) as db:
        row=db.execute("SELECT value FROM settings WHERE key='bot_token'").fetchone()
        if not row or not row[0]:
            raise ValueError("Токен бота не настроен")
        from encryption import unwrap_token,cipher_from_stored_key
        import hmac
        stored=unwrap_token(row[0])
        if stored is not None:
            key=db.execute("SELECT value FROM settings WHERE key='encryption_key'").fetchone()
            if key is None:
                raise ValueError("Ключ шифрования недоступен")
            actual=cipher_from_stored_key(key[0]).decrypt(stored).decode()
        else:
            actual=row[0]
        if not isinstance(running_token,str) or not hmac.compare_digest(str(actual),running_token) or running_token.split(":",1)[0]!=str(bot_id):
            raise ValueError("Настройки бота изменились. Перезапустите бота.")
        db.execute("""CREATE TABLE IF NOT EXISTS marketing_bot_identity (
            id INTEGER PRIMARY KEY CHECK(id=1),username TEXT NOT NULL,bot_id INTEGER NOT NULL,token_hash TEXT NOT NULL)""")
        db.execute("""INSERT INTO marketing_bot_identity VALUES(1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET username=excluded.username,bot_id=excluded.bot_id,token_hash=excluded.token_hash""",
            (username,bot_id,hashlib.sha256(str(row[0]).encode()).hexdigest()))


def bot_username(db):
    if not exists(db,"marketing_bot_identity") or not exists(db,"settings"):
        return None
    row=db.execute("SELECT username,token_hash FROM marketing_bot_identity WHERE id=1").fetchone()
    token=db.execute("SELECT value FROM settings WHERE key='bot_token'").fetchone()
    if not row or not token or not token[0] or row[1]!=hashlib.sha256(str(token[0]).encode()).hexdigest():
        return None
    return row[0] if re.fullmatch(r"[A-Za-z0-9_]{5,32}",row[0]) else None


def add_source(path,campaign_id,kind,label):
    label=clean(label,60)
    if "\n" in label or kind not in SOURCES:
        raise ValueError("Некорректный источник")
    campaign_id=number(campaign_id,1,2147483647)
    with tx(path) as db:
        ensure_schema(db)
        if not db.execute("SELECT 1 FROM marketing_campaigns WHERE id=? AND state='draft'",(campaign_id,)).fetchone():
            raise ValueError("Черновик не найден")
        if db.execute("SELECT COUNT(*) FROM marketing_sources WHERE campaign_id=?",(campaign_id,)).fetchone()[0]>=30:
            raise ValueError("Достигнут лимит источников")
        code="m_"+secrets.token_hex(12)
        try:
            db.execute("INSERT INTO marketing_sources(campaign_id,kind,label,code) VALUES(?,?,?,?)",(campaign_id,kind,label,code))
        except sqlite3.IntegrityError:
            raise ValueError("Источник уже существует") from None
        return code

def overview(path):
    """Read only: opening the page never creates tables or enables a campaign."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        username=bot_username(db)
        tariffs=[]
        from tariff_visibility import predicate
        for t in db.execute("SELECT id,name,price_rub,duration_days FROM tariffs WHERE "+predicate(db,"campaign")+" AND price_rub>0 AND lower(trim(name))<>'admin tariff' ORDER BY duration_days,id"):
            if type(t["duration_days"]) is int and 1<=t["duration_days"]<=3650:
                tariffs.append(dict(t))
        if not exists(db):
            return tariffs,[]
        campaigns=[]
        for row in db.execute("SELECT * FROM marketing_campaigns ORDER BY id DESC LIMIT 100"):
            c=dict(row)
            c["allow_renewals"]=int(allows_renewals(row))
            c["discount_percent"]=percent(row)
            c["list_price_kopecks"]=list_price(row)
            c["start_display"]=datetime.fromisoformat(c["starts_at"]).astimezone(MSK).strftime("%d.%m.%Y")
            c["end_display"]=(datetime.fromisoformat(c["ends_at"]).astimezone(MSK)-timedelta(days=1)).strftime("%d.%m.%Y")
            c["start"]=datetime.fromisoformat(c["starts_at"]).astimezone(MSK).date().isoformat()
            c["end"]=(datetime.fromisoformat(c["ends_at"]).astimezone(MSK).date()-timedelta(days=1)).isoformat()
            c["revision"]=revision(row)
            c["effective_state"]=effective_state(row)
            c["sources"]=[dict(r) for r in db.execute("SELECT kind,label,code FROM marketing_sources WHERE campaign_id=? ORDER BY id",(c["id"],))]
            c["link_ready"]=bool(username)
            c["stats"]=campaign_stats(db,c["id"])
            for source in c["sources"]:
                source["link"]=f"https://t.me/{username}?start={source['code']}" if username and c["effective_state"] in ("active","scheduled") else None
                source["stats"]=campaign_stats(db,c["id"],source["code"])
            campaigns.append(c)
        return tariffs,campaigns


def campaign_stats(db,campaign_id,code=None):
    result={"visitors":0,"invoices":0,"fulfilled":0,"refunded":0,"revenue_kopecks":0,"held":0,
            "fulfilled_new_keys":0,"fulfilled_renewals":0,"conversion":None}
    where="campaign_id=?"+(" AND source_code=?" if code is not None else "")
    params=(campaign_id,code) if code is not None else (campaign_id,)
    if exists(db,"marketing_visits"):
        result["visitors"]=db.execute("SELECT COUNT(DISTINCT telegram_id) FROM marketing_visits WHERE "+where,params).fetchone()[0]
    if not exists(db,"marketing_claims"):
        return result
    result["invoices"],result["held"]=db.execute("""SELECT COUNT(CASE WHEN payment_id IS NOT NULL THEN 1 END),
        COUNT(CASE WHEN state IN ('reserved','attached') THEN 1 END) FROM marketing_claims WHERE """+where,params).fetchone()
    if not exists(db,"payment_processing"):
        return result
    scope="c.campaign_id=?"+(" AND c.source_code=?" if code is not None else "")
    fulfilled,refunded,revenue=db.execute("""SELECT
        COUNT(CASE WHEN c.state='consumed' AND p.status='paid' AND j.payment_state='verified'
            AND j.vpn_state='done' AND j.is_legacy=0 THEN 1 END),
        COUNT(CASE WHEN j.refund_state<>'none' THEN 1 END),
        COALESCE(SUM(CASE WHEN c.state='consumed' AND p.status='paid' AND j.payment_state='verified'
            AND j.vpn_state='done' AND j.is_legacy=0 AND j.refund_state='none'
            AND p.amount_rub=c.price_kopecks/100.0 THEN c.price_kopecks ELSE 0 END),0)
        FROM marketing_claims c JOIN payments p USING(payment_id)
        JOIN payment_processing j USING(payment_id) WHERE """+scope,params).fetchone()
    renewals=0
    if exists(db,"marketing_renewal_targets"):
        renewals=db.execute("""SELECT COUNT(*) FROM marketing_claims c
            JOIN marketing_renewal_targets t USING(checkout_id)
            JOIN payments p USING(payment_id) JOIN payment_processing j USING(payment_id)
            WHERE c.state='consumed' AND p.status='paid' AND j.payment_state='verified'
            AND j.vpn_state='done' AND j.is_legacy=0 AND """+scope,params).fetchone()[0]
    result.update(fulfilled=fulfilled,refunded=refunded,revenue_kopecks=revenue,
                  fulfilled_new_keys=fulfilled-renewals,fulfilled_renewals=renewals,
                  conversion=round(100*fulfilled/result["visitors"],1) if result["visitors"] else None)
    return result


def broadcast_prefill(path,code):
    """Read-only handoff to the normal broadcast composer, not a send."""
    if not isinstance(code,str) or not re.fullmatch(r"m_[a-f0-9]{24}",code):
        raise ValueError("Некорректный источник акции")
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        if not exists(db):
            raise ValueError("Акция не найдена")
        row=db.execute("""SELECT c.*,s.code FROM marketing_campaigns c JOIN marketing_sources s
            ON s.campaign_id=c.id WHERE s.code=?""",(code,)).fetchone()
        username=bot_username(db)
        if not row or effective_state(row) not in ("active","scheduled") or not username:
            raise ValueError("Акция или ссылка недоступна")
        from tariff_schedule import check_checkout
        check_checkout(db,row["tariff_id"],list_price(row))
        catalog_snapshot(db,row)
        from html import escape
        from balance_ledger import rubles
        from admin_number_format import display_money
        description=escape(row["description"].strip())
        description_block=description+"\n\n" if description else ""
        start=datetime.fromisoformat(row["starts_at"]).astimezone(MSK).strftime("%d.%m.%Y")
        end=(datetime.fromisoformat(row["ends_at"]).astimezone(MSK)-timedelta(days=1)).strftime("%d.%m.%Y")
        terms_text=(f"Скидка {percent(row)}%: {row['paid_days']} дней за <b>{display_money(rubles(row['price_kopecks']))} ₽</b> вместо {display_money(rubles(list_price(row)))} ₽."
                    if percent(row) else f"{row['paid_days']} + {row['bonus_days']} дней за <b>{display_money(rubles(row['price_kopecks']))} ₽</b>.")
        message=(f"🎁 <b>{escape(row['title'])}</b>\n\n"
                 f"{description_block}"
                 f"{terms_text}\n"
                 f"{'Новый ключ или продление.' if allows_renewals(row) else 'Новый ключ.'} Акция {start}–{end} (МСК). Одно участие, промокоды не суммируются.")
        return {"message":message,"button":("Участвовать в акции",f"https://t.me/{username}?start={code}"),
                "kind":{"all":"all","new":"never","existing":"paid"}[row["audience"]],
                "notice":"Черновик рассылки по акции. Проверьте получателей и время отправки. Отправка только после подтверждения; условия проверяются при открытии ссылки."}
