"""Additive, fail-closed sales visibility for tariffs.

Special tariffs keep tariffs.is_active=0 even when enabled in their own
scope. Old application versions therefore cannot offer or renew them.
The scope table is created only during an authenticated catalog mutation.
Ordinary checkout never accepts an explicit campaign scope from a client.
"""
SCOPES = ("public", "campaign", "manual")
TABLE = "tariff_visibility"


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                           (TABLE,)).fetchone())


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS tariff_visibility(
        tariff_id INTEGER PRIMARY KEY REFERENCES tariffs(id),
        scope TEXT NOT NULL CHECK(scope IN ('campaign','manual')),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
    )""")
    # Keep special tariffs excluded from all older public-sales SQL as well.
    db.execute("""CREATE TRIGGER IF NOT EXISTS tariff_visibility_public_guard
        BEFORE UPDATE OF is_active ON tariffs
        WHEN NEW.is_active<>0 AND EXISTS(
          SELECT 1 FROM tariff_visibility WHERE tariff_id=OLD.id)
        BEGIN SELECT RAISE(ABORT,'Special tariff cannot be activated publicly'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS tariff_visibility_insert_guard
        BEFORE INSERT ON tariff_visibility
        WHEN NOT EXISTS(SELECT 1 FROM tariffs WHERE id=NEW.tariff_id AND is_active=0)
        BEGIN SELECT RAISE(ABORT,'Special tariff must be inactive publicly'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS tariff_visibility_update_guard
        BEFORE UPDATE ON tariff_visibility
        WHEN NOT EXISTS(SELECT 1 FROM tariffs WHERE id=NEW.tariff_id AND is_active=0)
        BEGIN SELECT RAISE(ABORT,'Special tariff must be inactive publicly'); END""")


def validate(scope, price):
    if scope not in SCOPES:
        raise ValueError("Выберите доступность тарифа.")
    if scope == "campaign" and price <= 0:
        raise ValueError("Для акций нужен платный тариф.")
    return scope


def special(db, tariff_id):
    if exists(db):
        return db.execute("SELECT scope,enabled FROM tariff_visibility WHERE tariff_id=?",
                          (tariff_id,)).fetchone()
    return None


def state(db, tariff_id, public_active):
    row = special(db, tariff_id)
    return (row[0], row[1]) if row is not None else ("public", public_active)


def predicate(db, scope):
    """Fixed internal SQL fragment, used only with an unaliased tariffs table."""
    if scope not in SCOPES:
        raise ValueError("Invalid tariff scope")
    if scope == "public" or not exists(db):
        return "is_active=1"
    return ("(is_active=1 OR (is_active=0 AND EXISTS("
            "SELECT 1 FROM tariff_visibility WHERE tariff_id=tariffs.id "
            "AND scope='" + scope + "' AND enabled=1)))")


def check_scope_change(db, tariff_id, before, after):
    if before == after:
        return
    # A visibility change cannot retroactively change the meaning of orders,
    # existing subscriptions, campaign links or scheduled price changes.
    for table in ("subscriptions", "payments", "checkout_terms",
                  "marketing_campaigns", "marketing_claims",
                  "tariff_price_schedule_v23"):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (table,)).fetchone() and db.execute(
                          "SELECT 1 FROM "+table+" WHERE tariff_id=? LIMIT 1",
                          (tariff_id,)).fetchone():
            raise ValueError("Доступность использованного тарифа изменить нельзя. Создайте новый тариф.")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        if db.execute("""SELECT 1 FROM settings WHERE key IN
            ('trial_tariff_id','website_monthly_tariff_id') AND value=?""",
                      (str(tariff_id),)).fetchone():
            raise ValueError("Тариф уже выбран для сайта или пробного доступа. Создайте новый.")


def clear_special(db, tariff_id):
    if exists(db):
        db.execute("DELETE FROM tariff_visibility WHERE tariff_id=?", (tariff_id,))


def save_special(db, tariff_id, scope, enabled):
    if scope not in ("campaign", "manual"):
        raise ValueError("Invalid special tariff scope")
    ensure_schema(db)
    db.execute("""INSERT INTO tariff_visibility(tariff_id,scope,enabled) VALUES(?,?,?)
        ON CONFLICT(tariff_id) DO UPDATE SET scope=excluded.scope,enabled=excluded.enabled""",
               (tariff_id, scope, int(enabled)))


def deactivate(db, tariff_id):
    if exists(db):
        db.execute("UPDATE tariff_visibility SET enabled=0 WHERE tariff_id=?", (tariff_id,))


def disable_special_auto_renew(db, subscription_id, tariff_id):
    # A campaign renewal can switch a formerly public subscription to a
    # special tariff. Never debit automatically or leave it excluded from
    # expiry archiving due to an obsolete auto-renew flag.
    if tariff_id is not None and special(db, tariff_id) is not None:
        db.execute("UPDATE subscriptions SET auto_renew=0 WHERE id=?", (subscription_id,))
