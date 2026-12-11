"""V37 foundation: immutable target of an explicit campaign renewal.

No network calls or commits here. Call inside the checkout transaction.
Legacy claims without a target remain new-key purchases. Keep target rows
through settlement/cancellation, including after a subscription is removed.
"""
import hashlib
import json


class TargetConflict(ValueError):
    pass


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS marketing_renewal_targets (
        checkout_id TEXT PRIMARY KEY REFERENCES marketing_claims(checkout_id),
        telegram_id INTEGER NOT NULL,
        subscription_id INTEGER NOT NULL CHECK(subscription_id>0),
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64)
    )""")


def _exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='marketing_renewal_targets'").fetchone())


def _fingerprint(db, owner, sid):
    if type(owner) is not int or owner<=0 or type(sid) is not int or sid<=0:
        raise TargetConflict("Invalid renewal identity")
    row=db.execute("""SELECT s.server_id,s.xui_email,s.xui_client_uid,s.xui_subid
        FROM subscriptions s JOIN users u ON u.telegram_id=s.telegram_id
        JOIN servers v ON v.id=s.server_id
        WHERE s.id=? AND s.telegram_id=? AND s.is_active=1
          AND s.managed_by_vpn4us=1 AND u.is_blocked=0 AND v.is_active=1
          AND s.end_date IS NOT NULL AND s.end_date<>''""",(sid,owner)).fetchone()
    if row is None or any(value is None or value=='' for value in row):
        raise TargetConflict("Renewal target unavailable")
    return hashlib.sha256(json.dumps(list(row),separators=(',',':')).encode()).hexdigest()


def bind(db, checkout_id, owner, sid):
    """Reserve exactly one owned key; never replace an existing target."""
    claim=db.execute("SELECT telegram_id,state FROM marketing_claims WHERE checkout_id=?",(checkout_id,)).fetchone()
    if claim is None or tuple(claim)!=(owner,'reserved'):
        raise TargetConflict("Campaign claim unavailable")
    fingerprint=_fingerprint(db,owner,sid)
    ensure_schema(db)
    prior=db.execute("SELECT telegram_id,subscription_id,fingerprint FROM marketing_renewal_targets WHERE checkout_id=?",(checkout_id,)).fetchone()
    if prior is not None:
        if tuple(prior)!=(owner,sid,fingerprint):
            raise TargetConflict("Campaign renewal target changed")
        return
    db.execute("INSERT INTO marketing_renewal_targets VALUES(?,?,?,?)",(checkout_id,owner,sid,fingerprint))


def metadata_target(db, checkout_id, owner):
    """Return immutable provider metadata, including for historical claims."""
    row=db.execute("SELECT telegram_id,subscription_id FROM marketing_renewal_targets WHERE checkout_id=?",(checkout_id,)).fetchone() if _exists(db) else None
    if row is None:
        return {'action':'new_key','subscription_id':''}
    if row[0]!=owner:
        raise TargetConflict("Campaign renewal owner mismatch")
    return {'action':'renew','subscription_id':str(row[1])}


def verify_live_target(db, checkout_id, owner):
    """Revalidate identity before fulfillment; never fall back to another key."""
    meta=metadata_target(db,checkout_id,owner)
    if meta['action']=='new_key':
        return None
    sid=int(meta['subscription_id'])
    expected=db.execute("SELECT fingerprint FROM marketing_renewal_targets WHERE checkout_id=?",(checkout_id,)).fetchone()[0]
    if _fingerprint(db,owner,sid)!=expected:
        raise TargetConflict("Campaign renewal identity changed")
    return sid
