"""V23 additive defaults; caller owns a write transaction.

Do not overwrite administrator choices, existing tariff IDs/terms, payments,
user balances, subscriptions, provider credentials or activation gates.
"""
import logging

LOG=logging.getLogger(__name__)


def apply(db):
    from sync_admin import DEFAULTS
    defaults={**DEFAULTS,"ios_icons_enabled":"true","auto_renew_enabled":"false"}
    for key,value in defaults.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",(key,value))
    rows=db.execute("""SELECT id,price_rub,duration_days,traffic_gb,ip_limit,is_active
        FROM tariffs WHERE lower(trim(name))='admin tariff' ORDER BY id""").fetchall()
    if not rows:
        db.execute("""INSERT INTO tariffs(name,price_rub,duration_days,traffic_gb,ip_limit,is_active)
            VALUES('Admin Tariff',0,0,0,0,0)""")
        return "created"
    if len(rows)!=1 or tuple(rows[0])[1:]!=(0,0,0,0,0):
        LOG.warning("Existing Admin Tariff requires manual review; not modified")
        return "review"
    return "existing"
