"""Crash-safe, fail-closed journal for NEW vpn4us VPN subscriptions.

No 3x-ui requests are made from this module. A committed 'prepared' record is
intentionally never auto-retried or auto-cleared: operators must reconcile it.
"""
import sqlite3
from contextlib import closing
from pathlib import Path


class IssueJournalError(RuntimeError):
    pass


DDL = '''
CREATE TABLE IF NOT EXISTS vpn4us_issue_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    telegram_id INTEGER NOT NULL,
    server_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    tariff_id INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared','verified','review')),
    subscription_id INTEGER,
    client_uuid TEXT,
    subid TEXT,
    issue_code TEXT,
    CHECK(state != 'verified' OR
          (subscription_id IS NOT NULL AND client_uuid IS NOT NULL AND subid IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_vpn4us_issue_unresolved_user
    ON vpn4us_issue_journal(telegram_id)
    WHERE state IN ('prepared','review');
CREATE UNIQUE INDEX IF NOT EXISTS ux_vpn4us_issue_server_email
    ON vpn4us_issue_journal(server_id,email);
CREATE UNIQUE INDEX IF NOT EXISTS ux_vpn4us_issue_subscription
    ON vpn4us_issue_journal(subscription_id)
    WHERE subscription_id IS NOT NULL;
'''


def ensure_schema(db):
    """Accepts an existing sqlite3.Connection. Called ONLY by installer."""
    db.executescript(DDL)


def _integer(value, name):
    if isinstance(value, bool):
        raise IssueJournalError('Invalid ' + name)
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise IssueJournalError('Invalid ' + name) from None
    if result <= 0:
        raise IssueJournalError('Invalid ' + name)
    return result


def start_issue(db_path, telegram_id, server_id, email, tariff_id, *, allow_additional_key=False):
    """Commit journal BEFORE the one allowed /clients/add POST.

    A pending entry deliberately survives all API/DB failures until reviewed.
    It blocks retries for this user, even if a retry generates a new email.
    """
    telegram_id = _integer(telegram_id, 'telegram ID')
    server_id = _integer(server_id, 'server ID')
    tariff_id = _integer(tariff_id, 'tariff ID')
    if not isinstance(email, str) or not email or len(email) > 250 or email.strip() != email:
        raise IssueJournalError('Invalid client email')
    with closing(sqlite3.connect(str(db_path), timeout=20)) as db, db:
        db.execute('PRAGMA busy_timeout=20000')
        db.execute('BEGIN IMMEDIATE')
        # No writes when unexpectedly unconfigured: fail closed.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vpn4us_issue_journal'").fetchone():
            raise IssueJournalError('Issue journal is not installed')
        if db.execute('''SELECT 1 FROM vpn4us_issue_journal WHERE telegram_id=?
                         AND state IN ('prepared','review') LIMIT 1''', (telegram_id,)).fetchone():
            raise IssueJournalError('Previous issue unresolved: reconcile before retry')
        if db.execute('''SELECT 1 FROM vpn4us_issue_journal WHERE server_id=? AND email=? LIMIT 1''',
                      (server_id,email)).fetchone():
            raise IssueJournalError('Client email already used in issue journal')
        if not allow_additional_key and db.execute('''SELECT 1 FROM subscriptions WHERE telegram_id=? AND managed_by_vpn4us=1
                         AND is_active=1 LIMIT 1''', (telegram_id,)).fetchone():
            raise IssueJournalError('Active subscription already exists: use renewal/recovery')
        if not db.execute('SELECT 1 FROM users WHERE telegram_id=?', (telegram_id,)).fetchone():
            raise IssueJournalError('User missing from database')
        if not db.execute('SELECT 1 FROM servers WHERE id=? AND is_active=1', (server_id,)).fetchone():
            raise IssueJournalError('Server disabled or missing')
        db.execute('''INSERT INTO vpn4us_issue_journal
            (telegram_id,server_id,email,tariff_id,state) VALUES (?,?,?,?,'prepared')''',
            (telegram_id,server_id,email,tariff_id))
        issue_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    return issue_id


def finalize_issue(cursor, issue_id, server_id, telegram_id, email, sub_pk, client_uuid, subid):
    """Finalize in the SAME transaction as subscription INSERT and membership INSERT.

    This function deliberately does not commit. Caller MUST commit once.
    """
    issue_id = _integer(issue_id, 'issue ID')
    server_id = _integer(server_id, 'server ID')
    telegram_id = _integer(telegram_id, 'telegram ID')
    sub_pk = _integer(sub_pk, 'subscription ID')
    if not all(isinstance(x, str) and x.strip() for x in (email, client_uuid, subid)):
        raise IssueJournalError('Incomplete verified client identity')
    issue = cursor.execute('''SELECT telegram_id,server_id,email,state FROM vpn4us_issue_journal
                              WHERE id=?''', (issue_id,)).fetchone()
    if issue != (telegram_id,server_id,email,'prepared'):
        raise IssueJournalError('Issue identity/state changed before commit')
    sub = cursor.execute('''SELECT telegram_id,server_id,xui_email,xui_client_uid,xui_subid,managed_by_vpn4us
                            FROM subscriptions WHERE id=?''', (sub_pk,)).fetchone()
    if sub != (telegram_id,server_id,email,client_uuid,subid,1):
        raise IssueJournalError('Subscription and journal identities do not match')
    count = cursor.execute('''SELECT COUNT(*) FROM subscription_inbound_memberships
                              WHERE subscription_id=? AND server_id=?''', (sub_pk,server_id)).fetchone()[0]
    if count < 1:
        raise IssueJournalError('Subscription inbound memberships are empty')
    updated = cursor.execute('''UPDATE vpn4us_issue_journal SET
           state='verified',subscription_id=?,client_uuid=?,subid=?,updated_at=CURRENT_TIMESTAMP
           WHERE id=? AND state='prepared' ''',
           (sub_pk,client_uuid,subid,issue_id))
    if updated.rowcount != 1:
        raise IssueJournalError('Unable to finalize issue journal')
    return True


def pending_summary(db_path):
    """No personal identifiers or secrets in returned summary."""
    with closing(sqlite3.connect(f'file:{Path(db_path).resolve()}?mode=ro', uri=True)) as db:
        return {state: count for state,count in db.execute('''SELECT state,COUNT(*)
                         FROM vpn4us_issue_journal GROUP BY state''')}


# Trial eligibility survives expiration, paid renewal and key deletion.
TRIAL_NAME = "Пробный доступ"
TRIAL_TERMS = (0, 3, 20, 10)


def ensure_trial_schema(db):
    """Caller owns an immediate transaction; never change existing paid tariffs."""
    db.execute("""CREATE TABLE IF NOT EXISTS trial_claims(
        telegram_id INTEGER PRIMARY KEY, tariff_id INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('reserved','done','historical')),
        subscription_id INTEGER, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""INSERT OR IGNORE INTO trial_claims(telegram_id,tariff_id,state)
        SELECT telegram_id,MIN(tariff_id),'historical' FROM payments
        WHERE tariff_id>0 AND amount_rub=0 AND status='paid' GROUP BY telegram_id""")
    db.execute("""INSERT OR IGNORE INTO trial_claims(telegram_id,tariff_id,state)
        SELECT s.telegram_id,MIN(s.tariff_id),'historical' FROM subscriptions s
        JOIN tariffs t ON t.id=s.tariff_id WHERE t.price_rub=0 GROUP BY s.telegram_id""")
    if db.execute("SELECT 1 FROM settings WHERE key='trial_tariff_id'").fetchone():
        return
    rows=db.execute("""SELECT id FROM tariffs WHERE name=? AND price_rub=0
        AND duration_days=3 AND traffic_gb=20 AND ip_limit=10 ORDER BY id""",(TRIAL_NAME,)).fetchall()
    if len(rows)>1:
        raise ValueError("Ambiguous trial tariff configuration")
    tid=rows[0][0] if rows else db.execute("""INSERT INTO tariffs
        (name,price_rub,duration_days,traffic_gb,ip_limit,is_active)
        VALUES(?,0,3,20,10,1)""",(TRIAL_NAME,)).lastrowid
    db.execute("INSERT INTO settings(key,value) VALUES('trial_tariff_id',?)",(str(tid),))


def trial_used(db,owner):
    return bool((db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trial_claims'").fetchone()
        and db.execute("SELECT 1 FROM trial_claims WHERE telegram_id=?",(owner,)).fetchone())
        or db.execute("""SELECT 1 FROM payments WHERE telegram_id=?
            AND tariff_id>0 AND amount_rub=0 AND status='paid' LIMIT 1""",(owner,)).fetchone()
        or db.execute("""SELECT 1 FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id
            WHERE s.telegram_id=? AND t.price_rub=0 LIMIT 1""",(owner,)).fetchone())


def reserve_trial(path,owner,tariff_id):
    with closing(sqlite3.connect(path,timeout=20)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        config=db.execute("SELECT value FROM settings WHERE key='trial_tariff_id'").fetchone()
        tariff=db.execute("""SELECT name,price_rub,duration_days,traffic_gb,ip_limit
            FROM tariffs WHERE id=? AND is_active=1""",(tariff_id,)).fetchone()
        if not config or config[0]!=str(tariff_id) or tariff!=(TRIAL_NAME,*TRIAL_TERMS):
            return "unavailable"
        if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone():
            return "unavailable"
        if trial_used(db,owner):
            return "used"
        db.execute("INSERT INTO trial_claims(telegram_id,tariff_id,state) VALUES(?,?,'reserved')",(owner,tariff_id))
        from tariff_device_limits import get
        db.execute("""CREATE TABLE IF NOT EXISTS trial_device_limits(telegram_id INTEGER PRIMARY KEY,
            tariff_id INTEGER NOT NULL,device_limit INTEGER NOT NULL CHECK(device_limit BETWEEN 0 AND 100))""")
        db.execute("INSERT INTO trial_device_limits VALUES(?,?,?)",(owner,tariff_id,get(db,tariff_id)))
        return "reserved"


def trial_device_limit(path,owner,tariff_id):
    from tariff_device_limits import exists,validate
    with closing(sqlite3.connect(path)) as db:
        if not exists(db,"trial_device_limits"):
            return None
        row=db.execute("""SELECT d.device_limit FROM trial_device_limits d JOIN trial_claims c
            ON c.telegram_id=d.telegram_id AND c.tariff_id=d.tariff_id WHERE d.telegram_id=? AND d.tariff_id=?
            AND c.state='reserved'""",(owner,tariff_id)).fetchone()
        return validate(row[0]) if row else None


def finish_trial(path,owner,tariff_id,subscription_id):
    with closing(sqlite3.connect(path,timeout=20)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("""SELECT 1 FROM subscriptions WHERE id=? AND telegram_id=?
            AND tariff_id=? AND managed_by_vpn4us=1""",(subscription_id,owner,tariff_id)).fetchone():
            raise ValueError("Trial subscription not confirmed")
        cur=db.execute("""UPDATE trial_claims SET state='done',subscription_id=?
            WHERE telegram_id=? AND tariff_id=? AND state='reserved'""",(subscription_id,owner,tariff_id))
        if cur.rowcount!=1:
            raise ValueError("Trial claim requires review")
        db.execute("""INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status)
            VALUES(?,?,?,0,'paid')""",(f"trial:{owner}",owner,tariff_id))
