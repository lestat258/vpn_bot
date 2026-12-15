"""Immutable terms selected before sending the customer to the payment provider."""
from balance_ledger import kopecks
from tariff_schedule import PriceChanged


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS checkout_terms (
        checkout_id TEXT PRIMARY KEY, payment_id TEXT UNIQUE,
        telegram_id INTEGER NOT NULL, tariff_id INTEGER NOT NULL,
        name TEXT NOT NULL, duration_days INTEGER NOT NULL,
        traffic_gb REAL NOT NULL, ip_limit INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS checkout_device_limits(
        checkout_id TEXT PRIMARY KEY REFERENCES checkout_terms(checkout_id) ON DELETE CASCADE,
        device_limit INTEGER NOT NULL CHECK(device_limit BETWEEN 0 AND 100))""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_terms_tariff ON checkout_terms(tariff_id)")


def catalog_terms(db, owner, tariff_id, price, *, campaign=False):
    from tariff_visibility import predicate
    scope=predicate(db,"campaign" if campaign else "public")
    row = db.execute("""SELECT name,duration_days,traffic_gb,ip_limit,price_rub FROM tariffs
        WHERE id=? AND """+scope+""" AND duration_days>0 AND lower(trim(name))!='admin tariff'""",
        (tariff_id,)).fetchone()
    if not row or kopecks(row[4], positive=True) != price:
        raise PriceChanged("Тариф изменился. Откройте список тарифов заново.")
    from manual_key_terms import validate_terms
    days, traffic, ip_limit = validate_terms(row[1],row[2] or 0,row[3] if row[3] is not None else 3)
    return (owner, tariff_id, row[0], days, traffic, ip_limit)


def capture(db, checkout_id, owner, tariff_id, price, *, expected_terms=None):
    terms = catalog_terms(db, owner, tariff_id, price)
    if expected_terms is not None and terms != expected_terms:
        raise PriceChanged("Условия тарифа изменились. Оформите новый заказ.")
    ensure_schema(db)
    from tariff_device_limits import get
    devices=get(db,tariff_id)
    inserted=db.execute("""INSERT INTO checkout_terms
        (checkout_id,telegram_id,tariff_id,name,duration_days,traffic_gb,ip_limit)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(checkout_id) DO NOTHING""", (checkout_id, *terms))
    saved = db.execute("""SELECT telegram_id,tariff_id,name,duration_days,traffic_gb,ip_limit
        FROM checkout_terms WHERE checkout_id=?""", (checkout_id,)).fetchone()
    if tuple(saved) != terms:
        raise ValueError("Условия заказа изменились. Оформите новый заказ.")

    if inserted.rowcount==1:
        save_devices(db,checkout_id,devices)
    else:
        previous=db.execute("SELECT device_limit FROM checkout_device_limits WHERE checkout_id=?",(checkout_id,)).fetchone()
        if previous is not None and previous[0]!=devices:
            raise PriceChanged("Условия заказа изменились. Оформите новый заказ.")


def save_devices(db,checkout_id,devices):
    from tariff_device_limits import validate
    devices=validate(devices)
    db.execute("INSERT INTO checkout_device_limits(checkout_id,device_limit) VALUES(?,?) ON CONFLICT(checkout_id) DO NOTHING",(checkout_id,devices))
    if db.execute("SELECT device_limit FROM checkout_device_limits WHERE checkout_id=?",(checkout_id,)).fetchone()[0]!=devices:
        raise PriceChanged("Условия заказа изменились. Оформите новый заказ.")


def bind(db, checkout_id, payment_id):
    # Pre-migration reservations have no snapshot. Fulfillment flags them for review.
    ensure_schema(db)
    db.execute("""UPDATE checkout_terms SET payment_id=?
        WHERE checkout_id=? AND payment_id IS NULL""", (payment_id, checkout_id))
    row = db.execute("SELECT payment_id FROM checkout_terms WHERE checkout_id=?", (checkout_id,)).fetchone()
    if row and row[0] != payment_id:
        raise ValueError("Заказ уже связан с другим платежом")
