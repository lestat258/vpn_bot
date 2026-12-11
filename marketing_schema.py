"""Transactional upgrade of the two campaign tables for pure price discounts.

The legacy bonus-only schema has CHECK(bonus_days >= 1). Rebuild only those
two tables, in one isolated transaction, preserving all historical rows,
foreign keys and known indexes. Reject unexpected schema rather than lose it.
No writes on read-only screens; no changes to payment or subscription tables.
"""
import sqlite3
from contextlib import closing

CAMPAIGNS="""CREATE TABLE IF NOT EXISTS marketing_campaigns (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL, description TEXT NOT NULL,
        starts_at TEXT NOT NULL, ends_at TEXT NOT NULL,
        tariff_id INTEGER NOT NULL, price_kopecks INTEGER NOT NULL CHECK(price_kopecks>0),
        paid_days INTEGER NOT NULL CHECK(paid_days>0),
        bonus_days INTEGER NOT NULL CHECK(bonus_days BETWEEN 0 AND 365),
        discount_percent INTEGER NOT NULL DEFAULT 0 CHECK(discount_percent BETWEEN 0 AND 90),
        list_price_kopecks INTEGER,
        audience TEXT NOT NULL CHECK(audience IN ('all','new','existing')),
        allow_renewals INTEGER NOT NULL DEFAULT 0 CHECK(allow_renewals IN (0,1)),
        max_uses INTEGER CHECK(max_uses IS NULL OR max_uses BETWEEN 1 AND 100000),
        state TEXT NOT NULL DEFAULT 'draft' CHECK(state IN ('draft','active','paused','ended')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK((discount_percent=0 AND bonus_days>0 AND list_price_kopecks IS NULL)
            OR (discount_percent>0 AND bonus_days=0 AND list_price_kopecks IS NOT NULL AND list_price_kopecks>price_kopecks))
    )"""
CLAIMS="""CREATE TABLE IF NOT EXISTS marketing_claims (
        checkout_id TEXT PRIMARY KEY,
        campaign_id INTEGER NOT NULL REFERENCES marketing_campaigns(id),
        source_code TEXT NOT NULL REFERENCES marketing_sources(code),
        telegram_id INTEGER NOT NULL,tariff_id INTEGER NOT NULL,
        price_kopecks INTEGER NOT NULL CHECK(price_kopecks>0),
        paid_days INTEGER NOT NULL CHECK(paid_days>0),
        bonus_days INTEGER NOT NULL CHECK(bonus_days BETWEEN 0 AND 365),
        discount_percent INTEGER NOT NULL DEFAULT 0 CHECK(discount_percent BETWEEN 0 AND 90),
        list_price_kopecks INTEGER,
        payment_id TEXT UNIQUE REFERENCES payments(payment_id),
        state TEXT NOT NULL CHECK(state IN ('reserved','attached','consumed','released')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK((state='reserved' AND payment_id IS NULL) OR (state<>'reserved' AND payment_id IS NOT NULL)),
        CHECK((discount_percent=0 AND bonus_days>0 AND list_price_kopecks IS NULL)
            OR (discount_percent>0 AND bonus_days=0 AND list_price_kopecks IS NOT NULL AND list_price_kopecks>price_kopecks))
    )"""
CLAIM_INDEXES=(
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_marketing_claim_owner
        ON marketing_claims(campaign_id,telegram_id) WHERE state<>'released'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_marketing_claim_open
        ON marketing_claims(telegram_id) WHERE state IN ('reserved','attached')""",
)
OLD_CAMPAIGN_COLUMNS=("id","title","description","starts_at","ends_at","tariff_id","price_kopecks",
    "paid_days","bonus_days","audience","max_uses","state","created_at")
OLD_CLAIM_COLUMNS=("checkout_id","campaign_id","source_code","telegram_id","tariff_id","price_kopecks",
    "paid_days","bonus_days","payment_id","state","created_at")


def _columns(db,name):
    return {r[1] for r in db.execute("PRAGMA table_info("+name+")")}


def _rebuild(db,name,ddl,old,allowed_indexes):
    columns=_columns(db,name)
    if not columns or {"discount_percent","list_price_kopecks"}<=columns:
        return
    if columns!=set(old):
        raise ValueError("Неизвестная структура маркетингового модуля; требуется сверка")
    objects=db.execute("SELECT type,name FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",(name,)).fetchall()
    if any(kind!="index" or obj not in allowed_indexes for kind,obj in objects):
        raise ValueError("Неизвестные индексы маркетингового модуля; требуется сверка")
    temp=name+"_v364"
    if _columns(db,temp):
        raise ValueError("Незавершённое обновление маркетингового модуля")
    db.execute(ddl.replace("CREATE TABLE IF NOT EXISTS "+name+" (","CREATE TABLE "+temp+" (",1))
    fields=",".join(old)
    db.execute("INSERT INTO "+temp+"("+fields+") SELECT "+fields+" FROM "+name)
    if db.execute("SELECT COUNT(*) FROM "+temp).fetchone()!=db.execute("SELECT COUNT(*) FROM "+name).fetchone():
        raise ValueError("Не совпадает количество записей маркетингового модуля")
    db.execute("DROP TABLE "+name)
    db.execute("ALTER TABLE "+temp+" RENAME TO "+name)


def upgrade(path):
    with closing(sqlite3.connect(path,timeout=15)) as db:
        # SQLite's documented table rebuild pattern: disable FK enforcement
        # only for this connection, outside the transaction; validate before commit.
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("PRAGMA legacy_alter_table=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            changed=False
            for name,ddl,old,indexes in (
                ("marketing_campaigns",CAMPAIGNS,OLD_CAMPAIGN_COLUMNS,()),
                ("marketing_claims",CLAIMS,OLD_CLAIM_COLUMNS,("idx_marketing_claim_owner","idx_marketing_claim_open")),
            ):
                columns=_columns(db,name)
                if columns and not {"discount_percent","list_price_kopecks"}<=columns:
                    _rebuild(db,name,ddl,old,indexes)
                    changed=True
            columns=_columns(db,"marketing_campaigns")
            if columns and "allow_renewals" not in columns:
                db.execute("ALTER TABLE marketing_campaigns ADD COLUMN allow_renewals INTEGER NOT NULL DEFAULT 0 CHECK(allow_renewals IN (0,1))")
            if changed:
                if _columns(db,"marketing_claims"):
                    for sql in CLAIM_INDEXES:
                        db.execute(sql)
                for table in ("marketing_campaigns","marketing_sources","marketing_visits","marketing_claims"):
                    if _columns(db,table) and db.execute("PRAGMA foreign_key_check("+table+")").fetchone():
                        raise ValueError("Нарушена целостность маркетингового модуля")
        db.execute("PRAGMA foreign_keys=ON")


def percent(row):
    return row["discount_percent"] if "discount_percent" in row.keys() else 0


def list_price(row):
    return row["list_price_kopecks"] if percent(row) else row["price_kopecks"]


def discounted_price(price,discount):
    if type(price) is not int or price<=0 or type(discount) is not int or not 1<=discount<=90:
        raise ValueError("Некорректная скидка")
    result=(price*(100-discount)+50)//100
    if not 0<result<price:
        raise ValueError("Скидка должна уменьшать цену, но не до нуля")
    return result


def validate_offer(row):
    discount=percent(row)
    if discount:
        if row["bonus_days"]!=0 or discounted_price(list_price(row),discount)!=row["price_kopecks"]:
            raise ValueError("Некорректные условия скидки")
    elif not 1<=row["bonus_days"]<=365:
        raise ValueError("Некорректные подарочные дни")
    if type(row["paid_days"]) is not int or not 1<=row["paid_days"]<=3650 or row["paid_days"]+row["bonus_days"]>3660:
        raise ValueError("Некорректный срок акции")


def allows_renewals(row):
    """Legacy campaigns remain new-key only; enabling renewals is explicit."""
    return "allow_renewals" in row.keys() and row["allow_renewals"]==1
