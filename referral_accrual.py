"""Direct-referral achievement tiers; new awards rounded up to whole days.

Only freshly completed, verified cash subscription orders can earn awards.
No cash, VPN or receipt side effects. Redemption is deliberately disabled.
"""
import os
import logging
import sqlite3
import json
from contextlib import closing
from pathlib import Path
from referral import ReferralManager

LOG=logging.getLogger(__name__)

DEFAULT_LEVELS=((1,"Новичок",10),(5,"Партнёр",20),(10,"Амбассадор",30),
                (25,"Эксперт",40),(50,"Легенда",50))


def table_exists(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def setting(db,key):
    if not table_exists(db,"settings"):
        return None
    row=db.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
    return row[0] if row else None


def enabled(db):
    return os.environ.get("VPN4US_SAFE_REFERRAL_ACCRUAL")=="1" and setting(db,"referral_accrual_enabled")=="true"


def levels(db):
    raw=setting(db,"referral_levels")
    if raw is None:
        return DEFAULT_LEVELS
    return validate_levels(json.loads(raw))


def validate_levels(rows):
    if not isinstance(rows,list) or not 1<=len(rows)<=10:
        raise ValueError("Invalid referral levels")
    result=[]
    for row in rows:
        if not isinstance(row,list) or len(row)!=3:
            raise ValueError("Invalid referral level")
        threshold,name,rate=row
        if (type(threshold) is not int or not 1<=threshold<=100000
                or not isinstance(name,str) or not 1<=len(name.strip())<=40
                or type(rate) is not int or not 1<=rate<=100):
            raise ValueError("Invalid referral level values")
        if result and (threshold<=result[-1][0] or rate<result[-1][2]):
            raise ValueError("Nonmonotonic referral levels")
        result.append((threshold,name.strip(),rate))
    if result[0][0]!=1:
        raise ValueError("First level must start at one")
    return tuple(result)


def tier(rows,count):
    return next((r for r in reversed(rows) if count>=r[0]),(0,"Без уровня",0))


def credited_units(db):
    """SQL expression for alias a; preserve pre-policy awards without repricing."""
    columns={r[1] for r in db.execute("PRAGMA table_info(referral_purchase_awards)")}
    return "COALESCE(a.credited_centidays,a.centidays)" if "credited_centidays" in columns else "a.centidays"


def rounded_centidays(duration,rate):
    return ((duration*rate+99)//100)*100


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS referral_purchase_awards(
        payment_id TEXT PRIMARY KEY, payer_id INTEGER NOT NULL,
        recipient_id INTEGER NOT NULL, subscription_id INTEGER NOT NULL,
        duration_days INTEGER NOT NULL CHECK(duration_days>0),
        qualifying_count INTEGER NOT NULL CHECK(qualifying_count>0),
        level_name TEXT NOT NULL, rate_percent INTEGER NOT NULL CHECK(rate_percent BETWEEN 1 AND 100),
        centidays INTEGER NOT NULL CHECK(centidays=duration_days*rate_percent),
        action TEXT NOT NULL CHECK(action IN ('new_key','renew')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK(payer_id<>recipient_id))""")
    if "credited_centidays" not in {r[1] for r in db.execute("PRAGMA table_info(referral_purchase_awards)")}:
        db.execute("""ALTER TABLE referral_purchase_awards ADD COLUMN credited_centidays INTEGER
            CHECK(credited_centidays IS NULL OR credited_centidays=((duration_days*rate_percent+99)/100)*100)""")
    if "auto_operation_id" not in {r[1] for r in db.execute("PRAGMA table_info(referral_purchase_awards)")}:
        db.execute("ALTER TABLE referral_purchase_awards ADD COLUMN auto_operation_id TEXT")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_referral_auto_operation
        ON referral_purchase_awards(auto_operation_id) WHERE auto_operation_id IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_referral_award_recipient
        ON referral_purchase_awards(recipient_id,created_at)""")
    db.execute("""CREATE TABLE IF NOT EXISTS referral_accrual_reviews(
        payment_id TEXT PRIMARY KEY, reason TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")


def valid_predicate(db):
    direct="""EXISTS(SELECT 1 FROM payments p JOIN payment_processing j USING(payment_id)
        WHERE p.payment_id=a.payment_id AND p.telegram_id=a.payer_id
        AND p.status='paid' AND p.tariff_id>0 AND p.amount_rub>0
        AND j.payment_state='verified' AND j.vpn_state='done'
        AND j.is_legacy=0 AND j.refund_state='none')"""
    if "auto_operation_id" not in {r[1] for r in db.execute("PRAGMA table_info(referral_purchase_awards)")}:
        return direct
    direct="(a.auto_operation_id IS NULL AND "+direct+")"
    if not all(table_exists(db,t) for t in (
        "auto_renewal_operations","auto_renewal_cash_sources","balance_operations","balance_deposit_orders")):
        return direct
    from auto_renewal_cash import valid_award_sql
    return "("+direct+" OR "+valid_award_sql()+")"


def valid_sql(db):
    return "FROM referral_purchase_awards a WHERE a.recipient_id=? AND "+valid_predicate(db)


def qualified(db,recipient):
    """Count distinct verified payers, including explicitly audited legacy status.

    Legacy qualifications never enter the award ledger or spendable balance.
    Require the restored direct relationship to still exist.
    """
    result=set()
    if table_exists(db,"referral_purchase_awards"):
        result.update(r[0] for r in db.execute(
            "SELECT DISTINCT a.payer_id "+valid_sql(db),(recipient,)))
    if table_exists(db,"referral_legacy_qualified"):
        result.update(r[0] for r in db.execute("""
            SELECT l.payer_id FROM referral_legacy_qualified l
            JOIN users u ON u.telegram_id=l.payer_id AND u.referrer_id=l.recipient_id
            JOIN users r ON r.telegram_id=l.recipient_id
            WHERE l.recipient_id=? AND l.payer_id<>l.recipient_id
              AND l.historical_payment_count>0 AND l.source='yadreno-cutover'
        """,(recipient,)))
    return result

 
def active_tiers(db):
    """Opt-in, independent from accrual and redemption gates."""
    return setting(db, "referral_active_tiers_enabled") == "true"


def active_paid_keys(db, payer, sid=None):
    """A paid tariff can remain valid even if retired from the catalogue."""
    sql = """SELECT s.id FROM subscriptions s
        JOIN tariffs t ON t.id=s.tariff_id
        JOIN users u ON u.telegram_id=s.telegram_id
        WHERE s.telegram_id=? AND u.is_blocked=0
          AND s.is_active=1 AND t.price_rub>0
          AND (s.end_date='' OR datetime(s.end_date)>datetime('now'))"""
    args = (payer,)
    if sid is not None:
        sql += " AND s.id=?"
        args += (sid,)
    return {r[0] for r in db.execute(sql,args)}


def level_payers(db, recipient):
    """Current tier eligibility; historical qualification is kept separately."""
    history = qualified(db, recipient)
    if not active_tiers(db):
        return history
    result = set()
    for payer in history:
        if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND referrer_id=? AND is_blocked=0",
                          (payer,recipient)).fetchone():
            continue
        keys = active_paid_keys(db,payer)
        if not keys:
            continue
        # Modern awards are linked to a particular subscription.
        if table_exists(db,"referral_purchase_awards"):
            paid_keys = {r[0] for r in db.execute(
                "SELECT DISTINCT a.subscription_id "+valid_sql(db)+" AND a.payer_id=?",
                (recipient,payer))}
            if keys & paid_keys:
                result.add(payer)
                continue
        # Imported history may not carry reliable subscription IDs.
        if table_exists(db,"referral_legacy_qualified") and db.execute("""
            SELECT 1 FROM referral_legacy_qualified
            WHERE recipient_id=? AND payer_id=? AND historical_payment_count>0
              AND source='yadreno-cutover'
        """,(recipient,payer)).fetchone():
            result.add(payer)
    return result


class AwardEnqueueError(RuntimeError):
    """An award was calculated, but its notification could not be queued."""
    def __init__(self,original,frozen):
        super().__init__("Award enqueue failed")
        self.error_type=type(original).__name__
        self.frozen=frozen


def record_safely(db,event_id,phase,operation,*args):
    """Isolate optional referral writes, but keep a durable review marker.

    Caller owns the surrounding payment/renewal transaction. A broken
    savepoint or inability to persist the failure must still fail closed.
    No replay or recalculation of a previously failed award is permitted.
    """
    if phase not in ("accrual","cash_capture"):
        raise ValueError("Invalid referral phase")
    if table_exists(db,"referral_accrual_failures") and db.execute(
        "SELECT 1 FROM referral_accrual_failures WHERE event_id=? AND phase=?",
        (event_id,phase)).fetchone():
        return "needs_review"
    db.execute("SAVEPOINT referral_optional")
    try:
        result=operation(db,event_id,*args)
    except Exception as exc:
        db.execute("ROLLBACK TO referral_optional")
        db.execute("RELEASE referral_optional")
        db.execute("""CREATE TABLE IF NOT EXISTS referral_accrual_failures(
            event_id TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('accrual','cash_capture')),
            error_type TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(event_id,phase))""")
        error_type=exc.error_type if isinstance(exc,AwardEnqueueError) else type(exc).__name__
        db.execute("INSERT INTO referral_accrual_failures(event_id,phase,error_type) VALUES(?,?,?)",
                   (event_id,phase,error_type[:80]))
        if phase=="accrual" and isinstance(exc,AwardEnqueueError):
            from referral_accrual_review import save_frozen
            save_frozen(db,event_id,exc.frozen)
        LOG.error("Optional referral phase requires reconciliation: %s / %s",phase,error_type)
        return "needs_review"
    else:
        db.execute("RELEASE referral_optional")
        return result


def record_completed_purchase(db,payment_id,duration_days,action):
    from payment_origin import historical
    if historical(db,payment_id):
        return "ineligible"
    if not enabled(db):
        return "disabled"
    row=db.execute("""SELECT p.telegram_id,p.tariff_id,p.amount_rub,p.status,
        j.payment_state,j.vpn_state,j.refund_state,j.is_legacy,j.subscription_id
        FROM payments p JOIN payment_processing j USING(payment_id)
        WHERE p.payment_id=?""",(payment_id,)).fetchone()
    if not row:
        return "ineligible"
    payer,tariff,amount,status,verified,vpn,refund,legacy,sid=tuple(row)
    if not (tariff>0 and amount>0 and status=="paid" and verified=="verified"
            and vpn=="done" and not legacy and type(sid) is int and sid>0):
        return "ineligible"
    if payment_id.startswith("auto-renew:"):
        return "ineligible"
    return record_award(db,payment_id,payer,sid,duration_days,action,refund)


def record_completed_auto(db,operation_id):
    if not enabled(db) or not table_exists(db,"auto_renewal_cash_sources"):
        return "disabled"
    row=db.execute("""SELECT telegram_id,subscription_id,tariff_id,duration_days,amount_kopecks,state
        FROM auto_renewal_operations WHERE operation_id=?""",(operation_id,)).fetchone()
    if not row or not operation_id.startswith("auto-renew:"):
        return "ineligible"
    payer,sid,tariff,duration,amount,state=tuple(row)
    from auto_renewal_cash import confirmed_cash
    if state!="done" or tariff<=0 or not confirmed_cash(db,operation_id,payer,amount):
        return "ineligible"
    return record_award(db,operation_id,payer,sid,duration,"renew","none",auto_operation_id=operation_id)


def record_award(db,payment_id,payer,sid,duration_days,action,refund,*,auto_operation_id=None):
    ensure_schema(db)
    if db.execute("SELECT 1 FROM referral_purchase_awards WHERE payment_id=?",(payment_id,)).fetchone():
        return "already_recorded"
    if db.execute("SELECT 1 FROM referral_accrual_reviews WHERE payment_id=?",(payment_id,)).fetchone():
        return "needs_review"
    def hold(reason):
        db.execute("INSERT INTO referral_accrual_reviews(payment_id,reason) VALUES(?,?)",(payment_id,reason))
        return "needs_review"
    if type(duration_days) is not int or not 1<=duration_days<=3660 or action not in ("new_key","renew"):
        return hold("invalid_purchase_duration_or_action")
    if refund!="none":
        return hold("refund_present")
    if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(payer,)).fetchone():
        return hold("payer_unavailable")
    chain,valid=ReferralManager._chain(db,payer)
    if not valid:
        return hold("invalid_referral_chain")
    if not chain:
        return "no_referrer"
    recipient=chain[0]
    if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(recipient,)).fetchone():
        return hold("recipient_unavailable")
    if not db.execute("SELECT 1 FROM subscriptions WHERE id=? AND telegram_id=?",(sid,payer)).fetchone():
        return hold("subscription_ownership_unconfirmed")
    try:
        rows=levels(db)
    except (TypeError,ValueError):
        return hold("invalid_level_policy")
    prior=level_payers(db,recipient)
    if active_tiers(db) and not active_paid_keys(db,payer,sid):
        return hold("paid_subscription_not_active")
    count=len(prior|{payer})
    target,name,rate=tier(rows,count)
    promoted=target>tier(rows,len(prior))[0]
    db.execute("""INSERT INTO referral_purchase_awards
        (payment_id,payer_id,recipient_id,subscription_id,duration_days,qualifying_count,
        level_name,rate_percent,centidays,action,credited_centidays,auto_operation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (payment_id,payer,recipient,sid,duration_days,count,name,rate,duration_days*rate,action,rounded_centidays(duration_days,rate),auto_operation_id))
    from referral_notifications import enqueue
    frozen=tuple(db.execute("""SELECT payment_id,payer_id,recipient_id,subscription_id,duration_days,
        qualifying_count,level_name,rate_percent,centidays,action,credited_centidays,auto_operation_id,created_at
        FROM referral_purchase_awards WHERE payment_id=?""",(payment_id,)).fetchone())+(int(promoted),)
    try:
        enqueue(db,payment_id,promoted)
    except Exception as exc:
        raise AwardEnqueueError(exc,frozen) from exc
    return "awarded"


def snapshot(path,recipient):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        rows=levels(db)
        count=len(level_payers(db,recipient))
        current=tier(rows,count)
        next_level=next((r for r in rows if r[0]>count),None)
        invited=db.execute("SELECT COUNT(*) FROM users WHERE referrer_id=? AND telegram_id<>?",(recipient,recipient)).fetchone()[0]
        total=month=0
        history=[]
        if table_exists(db,"referral_purchase_awards"):
            units=credited_units(db)
            total=db.execute(f"SELECT COALESCE(SUM({units}),0) "+valid_sql(db),(recipient,)).fetchone()[0]
            month=db.execute(f"SELECT COALESCE(SUM({units}),0) "+valid_sql(db)+" AND a.created_at>=datetime('now','start of month')",(recipient,)).fetchone()[0]
            history=db.execute(f"""SELECT a.created_at,a.action,a.duration_days,a.rate_percent,{units},
                CASE WHEN {valid_predicate(db)} THEN 1 ELSE 0 END
                FROM referral_purchase_awards a
                WHERE a.recipient_id=? ORDER BY a.created_at DESC,a.payment_id DESC LIMIT 10""",(recipient,)).fetchall()
        from referral_redemption import spent, enabled as application_enabled
        available_centidays=total-spent(db,recipient)
        applied=db.execute("SELECT COALESCE(SUM(centidays),0) FROM referral_redemptions WHERE owner=? AND state='done'",(recipient,)).fetchone()[0] if table_exists(db,"referral_redemptions") else 0
        return dict(invited=invited,paid=count,current=current,next=next_level,levels=rows,
                    active_tiers=active_tiers(db),
                    available_centidays=available_centidays,applied_centidays=applied,
                    application_enabled=application_enabled(db),
                    centidays=total,month_centidays=month,history=history,enabled=enabled(db))


def confirmed_days(path,recipient):
    return snapshot(path,recipient)["centidays"]/100
