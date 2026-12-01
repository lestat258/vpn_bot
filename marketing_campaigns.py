"""Marketing campaign drafts. No checkout, VPN or delivery side effects."""
import re
import secrets
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from balance_ledger import kopecks

MSK=ZoneInfo("Europe/Moscow")
AUDIENCES={"all":"Все пользователи","new":"Без оплаченных покупок","existing":"Ранее оплачивавшие"}
SOURCES={"story":"Истории Telegram","post":"Публикации Telegram","personal":"Личные сообщения","other":"Другой источник"}
TABLE="marketing_campaigns"

def exists(db,name=TABLE):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None

def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS marketing_campaigns (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL, description TEXT NOT NULL,
        starts_at TEXT NOT NULL, ends_at TEXT NOT NULL,
        tariff_id INTEGER NOT NULL, price_kopecks INTEGER NOT NULL CHECK(price_kopecks>0),
        paid_days INTEGER NOT NULL CHECK(paid_days>0),
        bonus_days INTEGER NOT NULL CHECK(bonus_days BETWEEN 1 AND 365),
        audience TEXT NOT NULL CHECK(audience IN ('all','new','existing')),
        max_uses INTEGER CHECK(max_uses IS NULL OR max_uses BETWEEN 1 AND 100000),
        state TEXT NOT NULL DEFAULT 'draft' CHECK(state IN ('draft','active','paused','ended')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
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
        raise ValueError("Некорректный текст")
    value=value.strip()
    if (required and not value) or len(value)>limit or any(unicodedata.category(c).startswith("C") and c!="\n" for c in value):
        raise ValueError("Некорректный текст или превышен лимит")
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

def create(path,*,title,description,start,end,tariff_id,bonus_days,audience,max_uses=""):
    title=clean(title,80)
    if "\n" in title:
        raise ValueError("Название должно быть одной строкой")
    description=clean(description,1000,False)
    starts,ends=terms(start,end)
    tariff_id=number(tariff_id,1,2147483647)
    bonus_days=number(bonus_days,1,365)
    if audience not in AUDIENCES:
        raise ValueError("Неизвестная аудитория")
    limit=None if max_uses=="" else number(max_uses,1,100000)
    with tx(path) as db:
        ensure_schema(db)
        t=db.execute("SELECT price_rub,duration_days FROM tariffs WHERE id=? AND is_active=1",(tariff_id,)).fetchone()
        if t is None or type(t["duration_days"]) is not int or not 1<=t["duration_days"]<=3650:
            raise ValueError("Выберите действующий платный тариф")
        try:
            price=kopecks(t["price_rub"],positive=True)
        except (ValueError,TypeError):
            raise ValueError("Выберите действующий платный тариф") from None
        return db.execute("""INSERT INTO marketing_campaigns(title,description,starts_at,ends_at,tariff_id,
            price_kopecks,paid_days,bonus_days,audience,max_uses) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (title,description,starts,ends,tariff_id,price,t["duration_days"],bonus_days,audience,limit)).lastrowid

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
    with closing(sqlite3.connect(path,timeout=15)) as db:
        db.row_factory=sqlite3.Row
        tariffs=[]
        for t in db.execute("SELECT id,name,price_rub,duration_days FROM tariffs WHERE is_active=1 AND price_rub>0 ORDER BY duration_days,id"):
            if type(t["duration_days"]) is int and 1<=t["duration_days"]<=3650:
                tariffs.append(dict(t))
        if not exists(db):
            return tariffs,[]
        campaigns=[]
        for row in db.execute("SELECT * FROM marketing_campaigns ORDER BY id DESC LIMIT 100"):
            c=dict(row)
            c["start_display"]=datetime.fromisoformat(c["starts_at"]).astimezone(MSK).strftime("%d.%m.%Y")
            c["end_display"]=(datetime.fromisoformat(c["ends_at"]).astimezone(MSK)-timedelta(days=1)).strftime("%d.%m.%Y")
            c["sources"]=[dict(r) for r in db.execute("SELECT kind,label,code FROM marketing_sources WHERE campaign_id=? ORDER BY id",(c["id"],))]
            campaigns.append(c)
        return tariffs,campaigns
