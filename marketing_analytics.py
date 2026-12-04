"""Read-only acquisition metrics, with explicit event and cohort definitions.

Only confirmed trial fulfillment records with the dedicated trial payment ID
are used for trial conversion; legacy inferred claims are not dates of issue.
Paid purchases exclude zero amounts and balance deposits. Order timestamps
are creation times, not independently verified payment completion times.
"""
from datetime import datetime,timedelta,timezone

MSK=timezone(timedelta(hours=3))


def exists(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def acquisition(db,first,last):
    bounds=(first.isoformat(),last.isoformat())
    users=db.execute("""SELECT COUNT(DISTINCT telegram_id) FROM users
        WHERE date(created_at,'+3 hours') BETWEEN ? AND ?""",bounds).fetchone()[0]
    buyers=db.execute("""SELECT COUNT(*) FROM (
        SELECT telegram_id,MIN(datetime(created_at)) AS first_order FROM payments
        WHERE status='paid' AND amount_rub>0 AND tariff_id>0
        GROUP BY telegram_id)
        WHERE date(first_order,'+3 hours') BETWEEN ? AND ?""",bounds).fetchone()[0]
    result={"registered":users,"first_buyers":buyers,"trials":None,
            "converted":None,"conversion":None}
    if not exists(db,"trial_claims"):
        return result
    cohort=db.execute("""WITH confirmed AS (
        SELECT c.telegram_id,datetime(p.created_at) AS trial_at
        FROM trial_claims c JOIN payments p
          ON p.payment_id='trial:'||CAST(c.telegram_id AS TEXT)
          AND p.telegram_id=c.telegram_id AND p.tariff_id=c.tariff_id
        WHERE c.state='done' AND p.status='paid' AND p.amount_rub=0
          AND date(p.created_at,'+3 hours') BETWEEN ? AND ?
    ), first_orders AS (
        SELECT telegram_id,MIN(datetime(created_at)) AS first_order FROM payments
        WHERE status='paid' AND amount_rub>0 AND tariff_id>0 GROUP BY telegram_id
    ) SELECT COUNT(*),COUNT(CASE WHEN f.first_order>c.trial_at
        AND date(f.first_order,'+3 hours')<=? THEN 1 END)
    FROM confirmed c LEFT JOIN first_orders f USING(telegram_id)
    WHERE f.first_order IS NULL OR f.first_order>c.trial_at""",(*bounds,last.isoformat())).fetchone()
    trials,converted=cohort
    return {**result,"trials":trials,"converted":converted,
            "conversion":round(100*converted/trials,1) if trials else None}
