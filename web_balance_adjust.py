"""Explicit, session-bound administrative balance adjustments using shared ledger."""
import hmac
import secrets
import sqlite3
import time
from pathlib import Path
from contextlib import closing
from balance_ledger import kopecks,MAX_KOPECKS,balance_held,transaction,apply_operation
from marketing_analytics import exists
from web_admin_sessions import valid_token,digest,binding,snapshot


def actor_for(db,session):
    if not valid_token(session) or not exists(db,"web_admin_sessions"):
        raise ValueError("Session expired")
    row=db.execute("SELECT credential_binding,expires_at FROM web_admin_sessions WHERE token_hash=?",(digest(session),)).fetchone()
    values=snapshot(db)
    if not row or row[1]<=int(time.time()) or not hmac.compare_digest(row[0],binding(session,values)):
        raise ValueError("Session expired")
    try:
        actor=int(values[2])
    except ValueError:
        raise ValueError("Admin not configured") from None
    if not 0<actor<2**63 or values[3]=="true":
        raise ValueError("Admin not configured")
    return actor


def current(db,owner):
    if type(owner) is not int or not 0<owner<2**63:
        raise ValueError("Invalid user")
    row=db.execute("SELECT balance FROM users WHERE telegram_id=?",(owner,)).fetchone()
    if not row:
        raise ValueError("User missing")
    last=db.execute("""SELECT rowid,operation_id FROM balance_operations WHERE telegram_id=?
        ORDER BY rowid DESC LIMIT 1""",(owner,)).fetchone() if exists(db,"balance_operations") else None
    return kopecks(row[0]),tuple(last) if last else None


def prepare(path,session,owner,action,amount):
    if action not in ("credit","withdraw") or not isinstance(amount,str) or len(amount)>24:
        raise ValueError("Invalid adjustment")
    n=kopecks(amount.strip().replace(",","."),positive=True,maximum=MAX_KOPECKS)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        actor=actor_for(db,session)
        before,last=current(db,owner)
        delta=n if action=="credit" else -n
        if before+delta<0 or (delta<0 and balance_held(db,owner)):
            raise ValueError("Insufficient or held balance")
    return (owner,actor,before,last,delta,"web-adjust:"+secrets.token_hex(16))


def apply(path,session,plan):
    owner,actor,before,last,delta,oid=plan
    if type(delta) is not int or not 0<abs(delta)<=MAX_KOPECKS:
        raise ValueError("Invalid adjustment")
    kind="admin_credit" if delta>0 else "admin_withdraw"
    with transaction(path) as db:
        if actor_for(db,session)!=actor:
            raise ValueError("Admin changed")
        old=db.execute("SELECT operation_id FROM balance_operations WHERE operation_id=?",(oid,)).fetchone()
        if old:
            return apply_operation(db,oid,owner,kind,delta,actor=actor)
        if current(db,owner)!=(before,last):
            raise ValueError("Balance changed")
        return apply_operation(db,oid,owner,kind,delta,actor=actor)
