"""Persistent admin sessions. Bearer tokens are never stored in SQLite."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing

REMEMBER_TTL=30*24*3600
NORMAL_TTL=12*3600
KEYS=("admin_username","admin_password","admin_id","first_login","2fa_enabled","2fa_secret_key")
TOKEN=re.compile(r"[A-Za-z0-9_-]{43}\Z")

def snapshot(db):
    rows=dict(db.execute("SELECT key,value FROM settings WHERE key IN (?,?,?,?,?,?)",KEYS))
    return tuple(rows.get(k) or "" for k in KEYS)

def credentials(path):
    with closing(sqlite3.connect(path,timeout=10)) as db:
        return snapshot(db)

def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()

def binding(token,values):
    return hmac.digest(token.encode("ascii"),json.dumps(values,ensure_ascii=False).encode("utf-8"),"sha256").hex()

def valid_token(token):
    return isinstance(token,str) and TOKEN.fullmatch(token) is not None

def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS web_admin_sessions (
        token_hash TEXT PRIMARY KEY, credential_binding TEXT NOT NULL,
        expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL
    )""")

def create(path,authenticated,remember,*,now=None):
    now=int(time.time()) if now is None else int(now)
    ttl=REMEMBER_TTL if remember else NORMAL_TTL
    token=secrets.token_urlsafe(32)
    with closing(sqlite3.connect(path,timeout=10)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        values=snapshot(db)
        if values!=authenticated or not values[0] or not values[1]:
            raise ValueError("Credentials changed during login")
        ensure(db)
        db.execute("DELETE FROM web_admin_sessions WHERE expires_at<=?",(now,))
        db.execute("INSERT INTO web_admin_sessions VALUES(?,?,?,?)",(digest(token),binding(token,values),now+ttl,now))
        db.execute("""DELETE FROM web_admin_sessions WHERE token_hash IN (
            SELECT token_hash FROM web_admin_sessions ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET 30)""")
    return token,ttl

def authenticated(path,token,*,now=None):
    if not valid_token(token):
        return False
    now=int(time.time()) if now is None else int(now)
    try:
        with closing(sqlite3.connect(path,timeout=10)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_admin_sessions'").fetchone():
                return False
            db.execute("BEGIN")
            row=db.execute("SELECT credential_binding,expires_at FROM web_admin_sessions WHERE token_hash=?",(digest(token),)).fetchone()
            return bool(row and row[1]>now and hmac.compare_digest(row[0],binding(token,snapshot(db))))
    except (sqlite3.Error,ValueError,TypeError):
        return False

def revoke(path,token):
    if valid_token(token):
        with closing(sqlite3.connect(path,timeout=10)) as db,db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_admin_sessions'").fetchone():
                db.execute("DELETE FROM web_admin_sessions WHERE token_hash=?",(digest(token),))

def revoke_all(path):
    with closing(sqlite3.connect(path,timeout=10)) as db,db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_admin_sessions'").fetchone():
            db.execute("DELETE FROM web_admin_sessions")
