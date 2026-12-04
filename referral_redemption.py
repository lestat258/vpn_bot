"""Reserved whole-day bonus redemptions, no monetary or fiscal effects.

No public caller until a separate UI and reconciliation release.
"""
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from referral_accrual import valid_sql, credited_units, table_exists, setting, enabled as accrual_enabled


@dataclass(frozen=True)
class Redemption:
    request_id: str
    owner: int
    subscription_id: int
    original_end: str
    days: int
    payment_id: str | None = None
    previous_request_id: str | None = None


def enabled(db):
    return (os.environ.get("VPN4US_SAFE_REFERRAL_REDEEM")=="1"
            and setting(db,"referral_redeem_enabled")=="true" and accrual_enabled(db))


def unresolved_filter(db):
    if not table_exists(db,"referral_redemption_resolutions"):
        return ""
    return """ AND NOT EXISTS(SELECT 1 FROM referral_redemption_resolutions rr
        WHERE rr.request_id=referral_redemptions.request_id AND rr.outcome='retry_authorized')"""


def owner_pending(db,owner):
    return table_exists(db,"referral_redemptions") and bool(db.execute(
        "SELECT 1 FROM referral_redemptions WHERE owner=? AND state IN ('reserved','needs_review')"
        +unresolved_filter(db)+" LIMIT 1",(owner,)).fetchone())


def pending(db,sid):
    if not table_exists(db,"referral_redemptions"):
        return False
    return bool(db.execute("""SELECT 1 FROM referral_redemptions
        WHERE subscription_id=? AND state IN ('reserved','needs_review')"""+unresolved_filter(db)+" LIMIT 1",(sid,)).fetchone())


def spent(db,owner):
    if not table_exists(db,"referral_redemptions"):
        return 0
    return db.execute("""SELECT COALESCE(SUM(centidays),0) FROM referral_redemptions
         WHERE owner=? AND state IN ('reserved','needs_review','done')"""+unresolved_filter(db),(owner,)).fetchone()[0]


def available(db,owner):
    earned=db.execute(f"SELECT COALESCE(SUM({credited_units(db)}),0) "+valid_sql(db),(owner,)).fetchone()[0] if table_exists(db,"referral_purchase_awards") else 0
    # Preserve signed deficits after a refund; do not erase consumed awards.
    return earned-spent(db,owner)


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=15)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS referral_redemptions(
        request_id TEXT PRIMARY KEY, owner INTEGER NOT NULL, subscription_id INTEGER NOT NULL,
        original_end TEXT NOT NULL, original_ms INTEGER NOT NULL,target_ms INTEGER NOT NULL,
        days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 3660),
        centidays INTEGER NOT NULL CHECK(centidays=days*100),
        server_id INTEGER NOT NULL, email TEXT NOT NULL, client_uid TEXT NOT NULL,
        client_subid TEXT NOT NULL, server_hash TEXT NOT NULL, inbounds TEXT NOT NULL,
        total_gb INTEGER NOT NULL, original_enabled INTEGER NOT NULL CHECK(original_enabled IN (0,1)),
        state TEXT NOT NULL CHECK(state IN ('reserved','needs_review','done')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_referral_redemption_owner
        ON referral_redemptions(owner,state)""")


def ensure_link_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS referral_redemption_links(
        payment_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE)""")


def award_request_id(payment_id,previous_request_id=None):
    seed="referral-award:"+payment_id
    if previous_request_id is not None:
        seed+=":retry:"+previous_request_id
    return sha256(seed.encode()).hexdigest()[:32]


def retry_authorized(db,pid,previous):
    return table_exists(db,"referral_redemption_resolutions") and bool(db.execute(
        """SELECT 1 FROM referral_redemption_resolutions
        WHERE request_id=? AND payment_id=? AND outcome='retry_authorized'""",(previous,pid)).fetchone())


def active_keys(db,owner,now):
    from datetime import datetime
    rows=db.execute("""SELECT s.id,s.end_date FROM subscriptions s
        JOIN users u ON u.telegram_id=s.telegram_id
        JOIN servers v ON v.id=s.server_id
        WHERE s.telegram_id=? AND s.is_active=1 AND s.managed_by_vpn4us=1
          AND u.is_blocked=0 AND v.is_active=1 ORDER BY s.id""",(owner,)).fetchall()
    # Do not select a different key simply because one is under review.
    active=[]
    for sid,end in rows:
        # A lifetime key cannot benefit from adding days. Do not hide finite keys.
        if end == "":
            continue
        try:
            if int(datetime.fromisoformat(end).timestamp()*1000)>now:
                active.append((sid,end))
        except (TypeError,ValueError,OverflowError):
            return []
    return active


def primary_key(db,owner):
    if not table_exists(db,"referral_primary_keys"):
        return None
    row=db.execute("SELECT subscription_id FROM referral_primary_keys WHERE owner=?",(owner,)).fetchone()
    return row[0] if row else None


def eligible_keys(db,owner,now):
    from auto_renewal import pending as any_pending
    active=active_keys(db,owner,now)
    selected=primary_key(db,owner)
    # A saved preference is never silently redirected to another key.
    if selected is not None:
        active=[row for row in active if row[0]==selected]
    if len(active)!=1 or any_pending(db,active[0][0]):
        return []
    return active


def select_primary(path,owner,sid,now):
    if type(owner) is not int or owner<=0 or type(sid) is not int or sid<=0:
        raise ValueError("Invalid key choice")
    from auto_renewal import pending as any_pending
    with transaction(path) as db:
        if sid not in {row[0] for row in active_keys(db,owner,now)} or any_pending(db,sid):
            raise ValueError("Key no longer available")
        if owner_pending(db,owner):
            raise ValueError("Bonus operation awaits reconciliation")
        db.execute("""CREATE TABLE IF NOT EXISTS referral_primary_keys(
            owner INTEGER PRIMARY KEY, subscription_id INTEGER NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""INSERT INTO referral_primary_keys(owner,subscription_id) VALUES(?,?)
            ON CONFLICT(owner) DO UPDATE SET subscription_id=excluded.subscription_id,
            updated_at=CURRENT_TIMESTAMP""",(owner,sid))


def key_choices(path,owner,now):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        # Minimal legacy schemas may lack managed subscription fields.
        if not {"managed_by_vpn4us","server_id","end_date","is_active"}<={r[1] for r in db.execute("PRAGMA table_info(subscriptions)")}:
            return [],None
        return active_keys(db,owner,now),primary_key(db,owner)


def validate(c):
    if (not isinstance(c,Redemption) or not isinstance(c.request_id,str)
        or not re.fullmatch(r"[0-9a-f]{32}",c.request_id)
        or type(c.owner) is not int or c.owner<=0
        or type(c.subscription_id) is not int or c.subscription_id<=0
        or type(c.days) is not int or not 1<=c.days<=3660
        or not isinstance(c.original_end,str)):
        raise ValueError("Invalid redemption")
    if c.previous_request_id is not None and (c.payment_id is None or not isinstance(c.previous_request_id,str)
        or not re.fullmatch(r"[0-9a-f]{32}",c.previous_request_id)):
        raise ValueError("Invalid previous attempt")
    if c.payment_id is not None and (not isinstance(c.payment_id,str) or not c.payment_id or c.request_id!=award_request_id(c.payment_id,c.previous_request_id)):
        raise ValueError("Invalid linked award")


def reserve(path,c,*,now=None,target_ms,server_id,uid,subid,email,url,token,inbounds,before):
    from auto_renewal import pending as any_pending, open_payment
    validate(c)
    with transaction(path) as db:
        if not enabled(db) or any_pending(db,c.subscription_id) or open_payment(db,c.owner):
            raise ValueError("Redemption unavailable or competing renewal")
        ensure_schema(db)
        if db.execute("SELECT 1 FROM referral_redemptions WHERE request_id=?",(c.request_id,)).fetchone():
            raise ValueError("Redemption already attempted")
        row=db.execute("""SELECT s.telegram_id,s.end_date,s.server_id,s.xui_client_uid,
            s.xui_subid,s.xui_email,v.url,v.api_token
            FROM subscriptions s JOIN users u ON u.telegram_id=s.telegram_id
            JOIN servers v ON v.id=s.server_id
            WHERE s.id=? AND s.is_active=1 AND s.managed_by_vpn4us=1
              AND u.is_blocked=0 AND v.is_active=1""",(c.subscription_id,)).fetchone()
        if row!=(c.owner,c.original_end,server_id,uid,subid,email,url,token):
            raise ValueError("Redemption facts changed")
        if c.payment_id is not None:
            ensure_link_schema(db)
            if now is None or eligible_keys(db,c.owner,now)!=[(c.subscription_id,c.original_end)]:
                raise ValueError("No unique active bonus key")
            link=db.execute("SELECT request_id FROM referral_redemption_links WHERE payment_id=?",(c.payment_id,)).fetchone()
            if link:
                if link[0]!=c.previous_request_id or not retry_authorized(db,c.payment_id,link[0]):
                    raise ValueError("Award already linked")
            elif c.previous_request_id is not None:
                raise ValueError("Previous attempt missing")
            award=db.execute(f"SELECT {credited_units(db)} "+valid_sql(db)+" AND a.payment_id=?",(c.owner,c.payment_id)).fetchone()
            if not award or award[0]!=c.days*100 or not before["enable"] or before["expiryTime"]<=now:
                raise ValueError("Award or active remote key changed")
            if owner_pending(db,c.owner):
                raise ValueError("Owner has unresolved bonus extension")
        actual=tuple(r[0] for r in db.execute("""SELECT inbound_id FROM subscription_inbound_memberships
            WHERE subscription_id=? AND server_id=? ORDER BY inbound_id""",(c.subscription_id,server_id)))
        if actual!=inbounds or available(db,c.owner)<c.days*100:
            raise ValueError("Membership changed or insufficient bonus days")
        db.execute("""INSERT INTO referral_redemptions(request_id,owner,subscription_id,original_end,
            original_ms,target_ms,days,centidays,server_id,email,client_uid,client_subid,server_hash,
            inbounds,total_gb,original_enabled,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'reserved')""",
            (c.request_id,c.owner,c.subscription_id,c.original_end,before["expiryTime"],target_ms,
             c.days,c.days*100,server_id,email,uid,subid,sha256(url.encode()).hexdigest(),
             json.dumps(list(inbounds),separators=(",",":")),before["totalGB"],int(before["enable"])))
        if c.payment_id is not None:
            if c.previous_request_id is None:
                db.execute("INSERT INTO referral_redemption_links(payment_id,request_id) VALUES(?,?)",
                           (c.payment_id,c.request_id))
            else:
                cur=db.execute("UPDATE referral_redemption_links SET request_id=? WHERE payment_id=? AND request_id=?",
                               (c.request_id,c.payment_id,c.previous_request_id))
                if cur.rowcount!=1:
                    raise ValueError("Previous link changed")
        return c.request_id


def complete(db,request_id,sid,server_id,inbounds):
    actual=tuple(r[0] for r in db.execute("""SELECT inbound_id FROM subscription_inbound_memberships
        WHERE subscription_id=? AND server_id=? ORDER BY inbound_id""",(sid,server_id)))
    if actual!=inbounds:
        raise ValueError("Membership changed after redemption")
    cur=db.execute("""UPDATE referral_redemptions SET state='done',updated_at=CURRENT_TIMESTAMP
        WHERE request_id=? AND subscription_id=? AND server_id=? AND state='reserved'""",(request_id,sid,server_id))
    if cur.rowcount!=1:
        raise ValueError("Redemption reservation missing")


def review(path,request_id):
    with transaction(path) as db:
        db.execute("""UPDATE referral_redemptions SET state='needs_review',updated_at=CURRENT_TIMESTAMP
            WHERE request_id=? AND state='reserved'""",(request_id,))


def process(path,c,api_factory,*,clock=None):
    validate(c)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if not enabled(db):
            raise ValueError("Redemption disabled")
        if table_exists(db,"referral_redemptions") and db.execute(
            "SELECT 1 FROM referral_redemptions WHERE request_id=?",(c.request_id,)).fetchone():
            raise ValueError("Redemption already attempted")
    from subscription_renewal import renew_subscription
    return renew_subscription(path,c.subscription_id,c.days,None,api_factory,clock=clock,bonus=c)
