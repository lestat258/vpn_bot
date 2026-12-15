"""Conservative HWID policy for paid restoration of a verified archive.

A restored old zero-limit subscription gains the standard limit only if
the rollout is enabled and there is exact local evidence of customer
issuance/use (completed native payment or completed trial for this key).
Administrative/manual-only tariffs remain exempt, including the original
issuance tariff. Unknown historical provenance retains the prior limit.
No guessing from payment owner alone, tariff name alone, or manual terms.
"""
from manual_key_terms import is_admin_tariff
from tariff_visibility import special


def table(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def columns(db,name):
    return {row[1] for row in db.execute("PRAGMA table_info("+name+")")}


def customer_tariff(db,tid):
    if type(tid) is not int or tid<=0:
        return False
    row=db.execute("SELECT name FROM tariffs WHERE id=?",(tid,)).fetchone()
    scope=special(db,tid)
    return bool(row and isinstance(row[0],str) and row[0].strip()
                and not is_admin_tariff(row[0]) and not (scope and scope[0]=="manual"))


def restored_limit(db,key,renewal_tariff,old_limit,*,payment_id=None):
    if type(old_limit) is not int or old_limit<0:
        raise ValueError("Invalid archived HWID limit")
    if old_limit:
        return old_limit
    if table(db,"issued_device_limits") and db.execute("SELECT 1 FROM issued_device_limits WHERE subscription_id=?",(key["id"],)).fetchone():
        # The limit was deliberately set at issuance; do not silently replace zero.
        return old_limit
    if not table(db,"settings"):
        return old_limit
    flag=db.execute("SELECT value FROM settings WHERE key='hwid_new_keys'").fetchone()
    if not flag or flag[0]!="5":
        return old_limit
    if "tariff_id" not in columns(db,"vpn4us_issue_journal"):
        return old_limit
    rows=db.execute("""SELECT tariff_id FROM vpn4us_issue_journal WHERE
        subscription_id=? AND state='verified' AND telegram_id=? AND server_id=?
        AND email=? AND client_uuid=? AND subid=?""",
        (key["id"],key["telegram_id"],key["server_id"],key["xui_email"],
         key["xui_client_uid"],key["xui_subid"])).fetchall()
    if len(rows)!=1 or not all(customer_tariff(db,tid) for tid in
                              (rows[0][0],key["tariff_id"],renewal_tariff)):
        return old_limit
    sid,owner=key["id"],key["telegram_id"]
    # A linked completed trial is stronger than an owner-wide historical flag.
    trial=(table(db,"trial_claims") and "subscription_id" in columns(db,"trial_claims")
           and db.execute("""SELECT 1 FROM trial_claims WHERE subscription_id=?
               AND telegram_id=? AND tariff_id=? AND state='done'""",
               (sid,owner,rows[0][0])).fetchone())
    paid=("subscription_id" in columns(db,"payment_processing")
          and db.execute("""SELECT 1 FROM payment_processing j JOIN payments p USING(payment_id)
              WHERE j.subscription_id=? AND p.telegram_id=? AND p.origin='native'
                AND p.status='paid' AND p.amount_rub>0 AND j.payment_state='verified'
                AND j.vpn_state='done' AND j.refund_state='none' AND j.is_legacy=0 LIMIT 1""",
              (sid,owner)).fetchone())
    if not (trial or paid):
        return old_limit
    if payment_id is not None and table(db,"checkout_device_limits"):
        cap=db.execute("""SELECT d.device_limit FROM checkout_device_limits d JOIN checkout_terms t USING(checkout_id)
            WHERE t.payment_id=? AND t.telegram_id=? AND t.tariff_id=?""",(payment_id,owner,renewal_tariff)).fetchone()
        if cap is not None:
            from tariff_device_limits import validate
            return validate(cap[0])
    return 5


def stale_zero_snapshot(db,sid):
    # A recorded positive HWID change can never safely be replaced by an old
    # zero-limit active backup, even if the current global rollout is disabled.
    if table(db,"issued_device_limits") and db.execute("SELECT 1 FROM issued_device_limits WHERE subscription_id=? AND device_limit>0",(sid,)).fetchone():
        return True
    return table(db,"device_rollout_journal") and bool(db.execute(
        """SELECT 1 FROM device_rollout_journal WHERE subscription_id=?
           AND (old_limit>0 OR new_limit>0) LIMIT 1""",(sid,)).fetchone())
