"""SQLite state machine for exactly-once *claims*, not guaranteed exactly-once external effects.

Call claim() only after independent YooKassa verification.  Never automatically
retry an externally attempted VPN action whose outcome is uncertain.
"""
from runtime_config import DB_PATH
import sqlite3
from contextlib import contextmanager


WAITING_ROUTES = 'waiting_visible_routes:'


WAITING_RENEWAL_TEXT = ("Продление этого ключа уже оплачено и ожидает исполнения. "
                        "Повторная оплата не требуется. Мы сообщим вам о результате.")


def deferred_renewal_pending(db,owner,sid):
    """Read-only check scoped to the exact payer and renewal target.

    The durable notice row also covers the short processing interval during
    resume, and a review-required result. Never use an unrelated open order.
    """
    if type(owner) is not int or type(sid) is not int or min(owner,sid)<=0:
        return False
    if not {"payment_state","vpn_state","last_error","is_legacy","refund_state"} <= {
            r[1] for r in db.execute("PRAGMA table_info(payment_processing)")}:
        return False
    has_outbox=bool(db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
        AND name='deferred_payment_outbox'""").fetchone())
    receipt=(" OR EXISTS(SELECT 1 FROM deferred_payment_outbox d "
             "WHERE d.payment_id=j.payment_id AND d.subscription_id=?)") if has_outbox else ""
    return bool(db.execute("""SELECT 1 FROM payments p JOIN payment_processing j USING(payment_id)
        WHERE p.telegram_id=? AND p.tariff_id>0 AND p.amount_rub>0 AND p.status='pending'
          AND j.payment_state='verified' AND j.is_legacy=0 AND j.refund_state='none'
          AND j.vpn_state IN ('not_started','processing','needs_review')
          AND (j.last_error=?"""+receipt+") LIMIT 1",
        (owner,WAITING_ROUTES+str(sid),sid) if has_outbox else (owner,WAITING_ROUTES+str(sid))).fetchone())


def unresolved_paid_renewal(db,owner,sid):
    """Exact bound renewal; unrelated verified orders do not block this key."""
    if type(owner) is not int or type(sid) is not int or min(owner,sid)<=0:
        return False
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"payments","payment_processing"}<=tables:
        return False
    if not {"payment_state","vpn_state","refund_state","is_legacy"}<={r[1] for r in db.execute("PRAGMA table_info(payment_processing)")}:
        return False
    clauses=[]
    params=[owner]
    if {"manual_renewal_attempts","checkout_terms"}<=tables:
        clauses.append("""EXISTS(SELECT 1 FROM manual_renewal_attempts m
            JOIN checkout_terms c ON c.checkout_id=m.checkout_id
            WHERE c.payment_id=p.payment_id AND m.subscription_id=?
            AND m.telegram_id=p.telegram_id AND c.telegram_id=p.telegram_id
            AND c.tariff_id=p.tariff_id)""")
        params.append(sid)
    if "restricted_paid_renewal_ops" in tables:
        clauses.append("""EXISTS(SELECT 1 FROM restricted_paid_renewal_ops r
            WHERE r.payment_id=p.payment_id AND r.subscription_id=?
            AND r.telegram_id=p.telegram_id)""")
        params.append(sid)
    if "promo_reservations" in tables:
        clauses.append("""EXISTS(SELECT 1 FROM promo_reservations r
            WHERE r.payment_id=p.payment_id AND r.action='renew'
            AND r.subscription_id=? AND r.telegram_id=p.telegram_id
            AND r.tariff_id=p.tariff_id)""")
        params.append(sid)
    if {"marketing_claims","marketing_renewal_targets"}<=tables:
        clauses.append("""EXISTS(SELECT 1 FROM marketing_claims c
            JOIN marketing_renewal_targets t USING(checkout_id)
            WHERE c.payment_id=p.payment_id AND t.subscription_id=?
            AND t.telegram_id=p.telegram_id AND c.telegram_id=p.telegram_id
            AND c.tariff_id=p.tariff_id)""")
        params.append(sid)
    if not clauses:
        return False
    return bool(db.execute("""SELECT 1 FROM payments p
        JOIN payment_processing j ON j.payment_id=p.payment_id
        WHERE p.telegram_id=? AND p.status='pending' AND p.tariff_id>0
        AND p.amount_rub>0 AND j.payment_state='verified'
        AND j.vpn_state IN ('not_started','processing','needs_review')
        AND j.refund_state='none' AND j.is_legacy=0 AND ("""+
        " OR ".join(clauses)+") LIMIT 1",params).fetchone())


def waiting_renewal(path,owner,sid):
    from contextlib import closing
    from pathlib import Path
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        return deferred_renewal_pending(db,owner,sid) or unresolved_paid_renewal(db,owner,sid)


class PaymentLedger:
    def __init__(self, path=DB_PATH):
        self.path = path

    @contextmanager
    def _tx(self):
        con = sqlite3.connect(self.path, timeout=15)
        con.row_factory = sqlite3.Row
        try:
            con.execute('PRAGMA foreign_keys=ON')
            con.execute('BEGIN IMMEDIATE')
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def claim(self, payment_id, *, resume_target=None):
        """Returns claimed, done, held, missing, or legacy."""
        with self._tx() as db:
            pay = db.execute(
                'SELECT status, amount_rub FROM payments WHERE payment_id=?',
                (payment_id,)
            ).fetchone()
            if pay is None:
                return 'missing'
            from payment_origin import historical
            if historical(db,payment_id):
                return 'legacy'
            if pay['amount_rub'] is None or pay['amount_rub'] <= 0:
                return 'held'  # Free trials do not pass through YooKassa.
            existing = db.execute('''
                SELECT is_legacy, vpn_state, refund_state, last_error
                FROM payment_processing WHERE payment_id=?
            ''', (payment_id,)).fetchone()
            if existing and existing['is_legacy']:
                return 'legacy'
            if existing and existing['vpn_state'] == 'done':
                return 'done'
            if pay['status'] != 'pending':
                return 'held'

            from tax_fulfillment import initial_tax_state
            db.execute('''
                INSERT OR IGNORE INTO payment_processing
                  (payment_id, payment_state, vpn_state, tax_state)
                VALUES (?, 'verified', 'not_started', ?)
            ''', (payment_id, initial_tax_state(db)))
            state = db.execute('''
                SELECT is_legacy, vpn_state, refund_state, last_error
                FROM payment_processing WHERE payment_id=?
            ''', (payment_id,)).fetchone()
            if state['is_legacy']:
                return 'legacy'
            if state['vpn_state'] == 'done':
                return 'done'
            if state['refund_state'] != 'none':
                return 'held'
            if state['vpn_state'] != 'not_started':
                return 'held'  # processing or needs_review: never retry blindly.
            marker=state['last_error'] or ''
            if marker.startswith(WAITING_ROUTES) and marker != WAITING_ROUTES + str(resume_target):
                return 'held'
            db.execute('''
                UPDATE payment_processing
                   SET payment_state='verified', vpn_state='processing', last_error=NULL,
                       updated_at=CURRENT_TIMESTAMP
                 WHERE payment_id=? AND vpn_state='not_started'
            ''', (payment_id,))
            return 'claimed'

    def complete(self, payment_id, subscription_id, *, duration_days=None, action=None,
                 refundable_purchase=False):
        """Commit successful VPN effect. Raises if payment is not claimed."""
        if not isinstance(subscription_id, int) or subscription_id <= 0:
            raise ValueError('Missing positive subscription_id')
        with self._tx() as db:
            self.complete_in_transaction(db,payment_id,subscription_id,duration_days=duration_days,
                                         action=action,refundable_purchase=refundable_purchase)

    @staticmethod
    def complete_in_transaction(db,payment_id,subscription_id,*,duration_days=None,action=None,
                                refundable_purchase=False):
        """Reuse the normal completion path inside an explicitly owned transaction."""
        if type(subscription_id) is not int or subscription_id<=0:
            raise ValueError("Missing positive subscription_id")
        status = db.execute(
            'SELECT status FROM payments WHERE payment_id=?', (payment_id,)
        ).fetchone()
        if not status or status['status'] != 'pending':
            raise RuntimeError('Payment no longer pending; manual review required')
        cur = db.execute('''
            UPDATE payment_processing
               SET vpn_state='done', subscription_id=?, last_error=NULL,
                   updated_at=CURRENT_TIMESTAMP
             WHERE payment_id=? AND is_legacy=0 AND vpn_state='processing'
        ''', (subscription_id, payment_id))
        if cur.rowcount != 1:
            raise RuntimeError('Invalid VPN state; manual review required')
        db.execute(
            "UPDATE payments SET status='paid' WHERE payment_id=?",
            (payment_id,)
        )
        from purchase_admin_notifications import enqueue
        enqueue(db,payment_id,subscription_id,action,duration_days)
        if refundable_purchase:
            from refund_access import remember_purchase
            remember_purchase(db, payment_id, subscription_id)
        from referral_accrual import record_completed_purchase, record_safely
        from marketing_checkout import paid_days_for
        referral_duration=paid_days_for(db,payment_id,duration_days)
        record_safely(db,payment_id,"accrual",record_completed_purchase,referral_duration,action)

    def mark_review(self, payment_id, reason):
        """Retain uncertain outcome for manual reconciliation. No auto-retry."""
        with self._tx() as db:
            db.execute('''
                UPDATE payment_processing
                   SET vpn_state='needs_review', last_error=?,
                       updated_at=CURRENT_TIMESTAMP
                 WHERE payment_id=? AND vpn_state='processing'
            ''', (str(reason)[:300], payment_id))


    def defer_no_routes(self,payment_id,sid):
        """Only for a confirmed preflight refusal, before any external write."""
        if type(sid) is not int or sid<=0:
            raise ValueError("Invalid renewal target")
        with self._tx() as db:
            changed=db.execute("""UPDATE payment_processing
                SET vpn_state='not_started',last_error=?,updated_at=CURRENT_TIMESTAMP
                WHERE payment_id=? AND payment_state='verified' AND vpn_state='processing'
                  AND is_legacy=0 AND refund_state='none'
                  AND EXISTS(SELECT 1 FROM payments p WHERE p.payment_id=payment_processing.payment_id
                      AND p.status='pending' AND p.tariff_id>0)""",
                (WAITING_ROUTES+str(sid),payment_id))
            if changed.rowcount!=1:
                raise ValueError("Payment state changed before deferral")
            from purchase_admin_notifications import enqueue_deferred
            enqueue_deferred(db,payment_id,sid)

    def due_deferred(self,limit=10):
        """Throttle existing worker checks; never release an uncertain claim."""
        with self._tx() as db:
            rows=db.execute("""SELECT j.payment_id FROM payment_processing j
                 JOIN payments p USING(payment_id)
                 WHERE p.status='pending' AND j.payment_state='verified'
                   AND j.vpn_state='not_started' AND j.refund_state='none' AND j.is_legacy=0
                   AND substr(j.last_error,1,?)=?
                   AND j.updated_at<=datetime('now','-5 minutes')
                 ORDER BY j.updated_at,j.payment_id LIMIT ?""",
                 (len(WAITING_ROUTES),WAITING_ROUTES,limit)).fetchall()
            ids=[r[0] for r in rows]
            db.executemany("UPDATE payment_processing SET updated_at=CURRENT_TIMESTAMP WHERE payment_id=?",
                           [(pid,) for pid in ids])
            return ids
