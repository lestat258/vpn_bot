"""Explicit full-price balance renewals; reuse the verified renewal and review journal.
No YooKassa invoice is created for this payment method. Promo checkout stays provider-only.
"""
import sqlite3
from contextlib import closing
from hashlib import sha256
from balance_ledger import kopecks, balance_held
from auto_renewal import Candidate, open_payment, pending, attempted_cycle
from subscription_renewal import renew_subscription
from promo_first_purchase import owner_checkout_lock


def expiry_token(end):
    return sha256(end.encode()).hexdigest()[:16]


def require_full_price(db,owner,tariff_id,price):
    from promo_reservations import has_open, _select
    from promo_first_purchase import open_restricted
    if has_open(db,owner) or open_restricted(db,owner):
        raise ValueError("An existing checkout needs reconciliation")
    # Use the same discount selection as provider checkout. Fail closed even
    # for unsupported zero-payable discounts. No consumption or silent bypass.
    saved_factory=db.row_factory
    try:
        db.row_factory=sqlite3.Row
        if _select(db,owner,price,tariff_id) is not None:
            raise ValueError("Discounted renewal uses provider checkout")
    finally:
        db.row_factory=saved_factory


def candidate(path,owner,sid,tariff_id,price,days,token=None):
    if any(type(n) is not int or n<=0 for n in (owner,sid,tariff_id,price,days)):
        raise ValueError("Invalid renewal details")
    with closing(sqlite3.connect(path,timeout=10)) as db:
        db.execute("BEGIN")
        from tariff_schedule import check_checkout
        check_checkout(db,tariff_id,price)
        from refund_access import blocks_renewal
        from expired_key_restore import state as archive_state
        row=db.execute("""SELECT s.end_date,s.tariff_id,t.price_rub,t.duration_days,u.balance
            FROM subscriptions s JOIN users u ON u.telegram_id=s.telegram_id
            JOIN servers v ON v.id=s.server_id JOIN tariffs t ON t.id=?
            WHERE s.id=? AND s.telegram_id=? AND s.is_active=1 AND s.managed_by_vpn4us=1
              AND u.is_blocked=0 AND v.is_active=1 AND t.is_active=1
              AND lower(trim(t.name))<>'admin tariff' AND s.end_date<>''""",(tariff_id,sid,owner)).fetchone()
        if not row or kopecks(row[2],positive=True)!=price or row[3]!=days:
            raise ValueError("Renewal terms changed")
        end,old_tariff,_,_,balance=row
        if token is not None and expiry_token(end)!=token:
            raise ValueError("Subscription changed")
        if (kopecks(balance)<price or balance_held(db,owner) or open_payment(db,owner)
                or pending(db,sid) or attempted_cycle(db,sid,end) or blocks_renewal(db,sid)
                or archive_state(db,sid)=="archived"):
            raise ValueError("Balance renewal unavailable")
        require_full_price(db,owner,tariff_id,price)
        return Candidate(sid,owner,tariff_id,end,price,days,True,old_tariff)


def quote(path,owner,sid,tariff_id,price,days):
    try:
        return expiry_token(candidate(path,owner,sid,tariff_id,price,days).end_date)
    except (ValueError,TypeError,sqlite3.Error):
        return None


def pay(path,owner,sid,tariff_id,price,days,token,api_factory,*,clock=None):
    with owner_checkout_lock(path,owner):
        c=candidate(path,owner,sid,tariff_id,price,days,token)
        return renew_subscription(path,sid,days,tariff_id,api_factory,auto=c,clock=clock)
