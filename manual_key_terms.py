"""Manual issuance terms; never infer unlimited from a missing value."""
from decimal import Decimal, InvalidOperation
import sqlite3
from contextlib import closing
from vpn_creation_guard import gb_to_bytes

ADMIN_TARIFF_NAME = "admin tariff"
def admin_eligible(db):
    from tariff_visibility import predicate
    return "(lower(trim(name))='admin tariff' OR ("+predicate(db,"manual")+" AND duration_days>0))"


def admin_tariffs(db):
    return db.execute("SELECT id,name,price_rub,duration_days,traffic_gb,ip_limit "
                      "FROM tariffs WHERE " + admin_eligible(db) + " ORDER BY id").fetchall()


def admin_tariff(db, tariff_id):
    return db.execute("SELECT id,name,price_rub,duration_days,traffic_gb,ip_limit "
                      "FROM tariffs WHERE id=? AND " + admin_eligible(db), (tariff_id,)).fetchone()


def is_admin_tariff(name):
    return isinstance(name, str) and name.strip().casefold() == ADMIN_TARIFF_NAME


def parse_term(raw, default, kind):
    if raw == "/skip":
        raw = default
    if isinstance(raw, bool) or raw is None:
        raise ValueError("Missing or invalid limit")
    try:
        value = Decimal(str(raw).strip().replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid limit") from exc
    maximum = {"days": 36500, "traffic": 1000000, "ip": 100000}[kind]
    if not value.is_finite() or not 0 <= value <= maximum:
        raise ValueError("Limit out of range")
    if kind != "traffic":
        if value != value.to_integral_value():
            raise ValueError("Integer required")
        return int(value)
    try:
        traffic_bytes = gb_to_bytes(value)
    except Exception as exc:
        raise ValueError("Invalid traffic limit") from exc
    if value > 0 and traffic_bytes == 0:
        raise ValueError("Positive traffic must not round to unlimited")
    return float(value)


def validate_terms(days, traffic_gb, ip_limit):
    return (parse_term(days, None, "days"), parse_term(traffic_gb, None, "traffic"),
            parse_term(ip_limit, None, "ip"))


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS manual_subscription_terms (
        subscription_id INTEGER PRIMARY KEY REFERENCES subscriptions(id) ON DELETE CASCADE,
        traffic_gb REAL NOT NULL CHECK(traffic_gb>=0),
        ip_limit INTEGER NOT NULL CHECK(ip_limit>=0),
        issued_days INTEGER NOT NULL CHECK(issued_days>=0)
    )""")


def require_schema(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='manual_subscription_terms'").fetchone():
        raise ValueError("Manual issuance schema is not installed")


def record_terms(db, subscription_id, days, traffic_gb, ip_limit):
    days, traffic_gb, ip_limit = validate_terms(days, traffic_gb, ip_limit)
    require_schema(db)
    db.execute("INSERT INTO manual_subscription_terms "
               "(subscription_id,traffic_gb,ip_limit,issued_days) VALUES(?,?,?,?)",
               (subscription_id, traffic_gb, ip_limit, days))


def effective_limits(path, subscription_id, tariff_traffic, tariff_ip):
    with closing(sqlite3.connect(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='manual_subscription_terms'").fetchone():
            row = db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms "
                             "WHERE subscription_id=?", (subscription_id,)).fetchone()
            if row is not None:
                return row
    return tariff_traffic, tariff_ip


def limit_label(value, unit=""):
    return "Без ограничений" if value == 0 else f"{value:g}{unit}"


def ip_limit_label(value):
    """Display actual configured limit; missing/invalid is not unlimited."""
    try:
        limit = parse_term(value, None, "ip")
    except ValueError:
        return "Не указан"
    return "Без ограничений" if limit == 0 else str(limit)
