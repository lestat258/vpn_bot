"""Disable the verified key from a fully refunded new purchase at most once."""

import asyncio
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from tax_fulfillment import transaction

LOG = logging.getLogger(__name__)
DDL = """
CREATE TABLE IF NOT EXISTS refunded_subscription_access (
    payment_id TEXT PRIMARY KEY,
    subscription_id INTEGER NOT NULL,
    purchased_end TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('eligible','queued','applying','done','review','unconfirmed'))
)
"""


def enabled():
    return os.environ.get("VPN4US_REFUND_DISABLE_ACCESS") == "1"


def installed(db):
    return db.execute("""
        SELECT 1 FROM sqlite_master WHERE type='table' AND name='refunded_subscription_access'
    """).fetchone() is not None


def remember_purchase(db, payment_id, subscription_id):
    if not db.execute("""
        SELECT 1 FROM sqlite_master WHERE type='table' AND name='vpn4us_issue_journal'
    """).fetchone():
        return
    db.execute(DDL)
    db.execute("""
        INSERT INTO refunded_subscription_access(payment_id,subscription_id,purchased_end,state)
        SELECT p.payment_id,s.id,s.end_date,'eligible'
        FROM payments p JOIN subscriptions s ON s.id=? AND s.telegram_id=p.telegram_id
        JOIN vpn4us_issue_journal i ON i.subscription_id=s.id AND i.state='verified'
          AND i.telegram_id=s.telegram_id AND i.tariff_id=p.tariff_id
          AND i.server_id=s.server_id AND i.email=s.xui_email
          AND i.client_uuid=s.xui_client_uid AND i.subid=s.xui_subid
        WHERE p.payment_id=? AND p.origin='native' AND p.tariff_id>0 AND p.amount_rub>0
          AND s.is_active=1 AND s.managed_by_vpn4us=1 AND s.end_date<>''
        ON CONFLICT(payment_id) DO NOTHING
    """, (subscription_id, payment_id))


def queue(db, payment_id):
    if enabled() and installed(db):
        db.execute("""
            UPDATE refunded_subscription_access SET state='queued'
            WHERE payment_id=? AND state='eligible'
        """, (payment_id,))


def payment_refund_hold(db, subscription_id):
    """Do not grant access on a refunded entitlement even without an access job.

    A refund on any linked full purchase/renewal requires reconciliation;
    do not infer which remaining entitlement survives a later payment.
    Partial refunds are held for review too. Older test/legacy schemas
    without payment-to-subscription links cannot establish such a hold.
    """
    columns={r[1] for r in db.execute("PRAGMA table_info(payment_processing)")}
    if not {"subscription_id","refund_state"}<=columns:
        return False
    return db.execute("""SELECT 1 FROM payment_processing WHERE subscription_id=?
        AND refund_state IS NOT NULL AND refund_state<>'none' LIMIT 1""",
        (subscription_id,)).fetchone() is not None


def access_refund_hold(db, subscription_id):
    return payment_refund_hold(db,subscription_id) or (installed(db) and db.execute("""
        SELECT 1 FROM refunded_subscription_access WHERE subscription_id=?
          AND state IN ('queued','applying','review','unconfirmed','done')
    """, (subscription_id,)).fetchone() is not None)


def blocks_removal(db, subscription_id):
    """Removing access must not be forbidden by a completed refund.

    Preserve unresolved financial and access operations for review. A
    completed financial refund or completed access disable is historical
    evidence, not an in-flight operation.
    """
    from admin_key_removal import blocked
    from admin_key_edit import blocked as edit_blocked
    from expired_key_restore import blocks_renewal as restore_blocked
    from lifecycle_sync import blocked as sync_blocked
    if blocked(db,subscription_id) or edit_blocked(db,subscription_id) or restore_blocked(db,subscription_id) or sync_blocked(db,subscription_id):
        return True
    columns={r[1] for r in db.execute("PRAGMA table_info(payment_processing)")}
    if {"subscription_id","refund_state"}<=columns and db.execute("""
        SELECT 1 FROM payment_processing WHERE subscription_id=?
        AND refund_state IS NOT NULL AND refund_state NOT IN ('none','full_done') LIMIT 1
    """,(subscription_id,)).fetchone():
        return True
    return installed(db) and db.execute("""
        SELECT 1 FROM refunded_subscription_access WHERE subscription_id=?
          AND state IN ('queued','applying','review','unconfirmed') LIMIT 1
    """,(subscription_id,)).fetchone() is not None


def blocks_renewal(db, subscription_id):
    from admin_key_removal import blocked
    from admin_key_edit import blocked as edit_blocked
    from expired_key_restore import blocks_renewal as restore_blocked
    from lifecycle_sync import blocked as sync_blocked
    if blocked(db,subscription_id) or edit_blocked(db,subscription_id) or restore_blocked(db,subscription_id) or sync_blocked(db,subscription_id):
        return True
    return access_refund_hold(db,subscription_id)


def _target(db, job):
    from auto_renewal import open_payment, pending
    from referral_redemption import pending as bonus_pending

    owner_and_key = db.execute("""
        SELECT s.*,v.url,v.api_token,v.is_active AS server_active
        FROM subscriptions s JOIN servers v ON v.id=s.server_id
        JOIN vpn4us_issue_journal i ON i.subscription_id=s.id AND i.state='verified'
          AND i.telegram_id=s.telegram_id AND i.server_id=s.server_id
          AND i.email=s.xui_email AND i.client_uuid=s.xui_client_uid AND i.subid=s.xui_subid
        JOIN payment_processing j ON j.subscription_id=s.id AND j.vpn_state='done'
          AND j.payment_state='verified' AND j.is_legacy=0
        JOIN payments p ON p.payment_id=j.payment_id AND p.telegram_id=s.telegram_id
          AND p.origin='native' AND p.status='paid' AND p.tariff_id>0
        WHERE s.id=? AND j.payment_id=? AND s.managed_by_vpn4us=1
    """, (job["subscription_id"], job["payment_id"])).fetchone()
    if (not owner_and_key or not owner_and_key["server_active"]
            or owner_and_key["end_date"] != job["purchased_end"]):
        raise ValueError("Subscription identity or purchased term changed")
    sid = job["subscription_id"]
    from admin_key_edit import blocked as edit_blocked
    from lifecycle_sync import blocked as sync_blocked
    from expired_key_restore import blocks_membership_sync
    from admin_key_removal import blocked as removal_blocked
    if removal_blocked(db,sid) or edit_blocked(db,sid) or sync_blocked(db,sid) or blocks_membership_sync(db,sid):
        raise ValueError("Key operation requires review")
    if (open_payment(db, owner_and_key["telegram_id"]) or pending(db, sid)
            or bonus_pending(db, sid) or db.execute("""
                SELECT 1 FROM payment_processing WHERE subscription_id=?
                  AND payment_id<>? AND vpn_state='done'
            """, (sid, job["payment_id"])).fetchone()):
        raise ValueError("Another entitlement or payment requires review")
    return owner_and_key


def _memberships(db, key):
    return tuple(row[0] for row in db.execute("""
        SELECT inbound_id FROM subscription_inbound_memberships
        WHERE subscription_id=? AND server_id=? ORDER BY inbound_id
    """, (key["id"], key["server_id"])))


def _panel_state(api, key, expected):
    from subscription_renewal import client_state

    client, inbounds, _ = client_state(api, key["xui_email"], key["xui_client_uid"], key["xui_subid"])
    end_ms = int(datetime.fromisoformat(key["end_date"]).timestamp() * 1000)
    if not expected or inbounds != expected or abs(client["expiryTime"] - end_ms) > 1:
        raise ValueError("Panel entitlement differs from purchase")
    return client


def _finish(path, payment_id, key, expected):
    with transaction(path) as db:
        job = db.execute("SELECT * FROM refunded_subscription_access WHERE payment_id=?",
                         (payment_id,)).fetchone()
        current = _target(db, job)
        if dict(current) != dict(key) or _memberships(db, current) != expected:
            raise ValueError("Subscription changed during refund processing")
        db.execute("UPDATE subscriptions SET is_active=0,auto_renew=0 WHERE id=?", (key["id"],))
        db.execute("UPDATE refunded_subscription_access SET state='done' WHERE payment_id=?",
                   (payment_id,))


def _disable(path, payment_id, subscription_id, api_factory):
    from subscription_renewal import renewal_lock

    with renewal_lock(path, subscription_id):
        try:
            with transaction(path) as db:
                job = db.execute("SELECT * FROM refunded_subscription_access WHERE payment_id=?",
                                 (payment_id,)).fetchone()
                if not job or job["state"] not in ("queued", "applying"):
                    return
                key = _target(db, job)
                expected = _memberships(db, key)
            api = api_factory(url=key["url"], api_token=key["api_token"])
            before = _panel_state(api, key, expected)
            if before["enable"]:
                if job["state"] == "applying":
                    raise ValueError("Previous disable has no verified result")
                with transaction(path) as db:
                    if (dict(_target(db, job)) != dict(key)
                            or _memberships(db, key) != expected):
                        raise ValueError("Subscription changed before disable")
                    db.execute("UPDATE refunded_subscription_access SET state='applying' WHERE payment_id=?",
                               (payment_id,))
                try:
                    api._request("POST", "/panel/api/clients/bulkDisable",
                                 {"emails": [key["xui_email"]]}, retries=1)
                except Exception:
                    LOG.warning("Refund access response unavailable; checking panel state")
                after = _panel_state(api, key, expected)
                if after["enable"] or after["totalGB"] != before["totalGB"]:
                    raise ValueError("Disable not confirmed by panel")
            _finish(path, payment_id, key, expected)
        except Exception as exc:
            with transaction(path) as db:
                db.execute("""
                    UPDATE refunded_subscription_access
                    SET state=CASE WHEN state='applying' THEN 'unconfirmed' ELSE 'review' END
                    WHERE payment_id=? AND state IN ('queued','applying')
                """, (payment_id,))
            LOG.warning("Refund access requires reconciliation: %s", type(exc).__name__)


def _pending_jobs(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)) as db:
        if not installed(db):
            return []
        return db.execute("""
            SELECT payment_id,subscription_id FROM refunded_subscription_access
            WHERE state IN ('queued','applying') ORDER BY rowid
        """).fetchall()


async def drain(path, verifier, *, api_factory=None):
    if not enabled():
        return
    if api_factory is None:
        from xui_client import XUIClient
        api_factory = XUIClient
    for payment_id, sid in await asyncio.to_thread(_pending_jobs, path):
        try:
            if await verifier(payment_id):
                await asyncio.to_thread(_disable, path, payment_id, sid, api_factory)
        except Exception as exc:
            LOG.warning("Refund access check deferred: %s", type(exc).__name__)
