"""Verify the latest encrypted SQLite archive without restoring into production.

Bounded memory, no plaintext on disk, no secrets or archive paths in the result.
A successful check proves decryption and SQLite structural consistency only.
"""
import hashlib
import os
import sqlite3
import stat
import time
from contextlib import closing
from datetime import datetime,timezone,timedelta
from pathlib import Path

MAX_ARCHIVE=32*1024*1024
MSK=timezone(timedelta(hours=3))
MAX_AGE=26*3600
LABELS={"ok":"Расшифровка и целостность SQLite подтверждены","bad":"Проверка архива не пройдена",
        "unknown":"Проверка не подтверждена","missing":"Нет зашифрованной копии","stale":"Последняя проверка устарела"}


def latest(path):
    directory=Path(path).resolve().parent/"backups"/"secure"
    items=[]
    for p in directory.glob("db-*.enc"):
        try:
            s=p.lstat()
        except OSError:
            continue
        if stat.S_ISREG(s.st_mode):
            items.append((s.st_mtime_ns,p.name,p,s))
    if not items:
        return None
    _,_,p,s=max(items,key=lambda i:(i[0],i[1]))
    return p,s


def identity(p,s):
    return hashlib.sha256(repr((p.name,s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)).encode()).hexdigest()


def key_identity(path):
    try:
        s=Path(path).lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_mode&0o077:
            return None
        return identity(Path(path),s)
    except OSError:
        return None


def key_path(path,keyfile=None):
    return keyfile or os.environ.get("VPN4US_BACKUP_KEY_FILE",str(Path(path).resolve().parent/"backup.key"))


def read_private(path,limit):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as f:
        s=os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or s.st_mode&0o077 or not 0<s.st_size<=limit:
            raise ValueError("Invalid private file")
        data=f.read(limit+1)
        if len(data)!=s.st_size:
            raise ValueError("File changed")
        return data,s


def inspect(archive,keyfile):
    from cryptography.fernet import Fernet,InvalidToken
    try:
        encrypted,s=read_private(archive,MAX_ARCHIVE)
        key,_=read_private(keyfile,256)
        cipher=Fernet(key.strip())
    except (OSError,ValueError):
        return "unknown",None
    token=identity(archive,s)
    try:
        payload=cipher.decrypt(encrypted)
    except InvalidToken:
        return "bad",token
    if len(payload)<100 or payload[:16]!=b"SQLite format 3\x00":
        return "bad",token
    # A standalone SQLite backup can retain WAL-mode header bytes. Only the
    # detached in-memory image is switched to rollback mode for deserialize.
    if payload[18:20]==b"\x02\x02":
        payload=payload[:18]+b"\x01\x01"+payload[20:]
    if payload[18:20]!=b"\x01\x01":
        return "bad",token
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            if not hasattr(db,"deserialize"):
                return "unknown",token
            db.deserialize(payload)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            deadline=time.monotonic()+5
            db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
            rows=db.execute("PRAGMA quick_check(1)").fetchall()
            return ("ok" if rows==[("ok",)] else "bad"),token
    except sqlite3.DatabaseError as exc:
        return ("unknown" if getattr(exc,"sqlite_errorcode",None)==sqlite3.SQLITE_INTERRUPT else "bad"),token


def verify(path,*,now=None,keyfile=None):
    now=int(time.time()) if now is None else int(now)
    archive=latest(path)
    if not archive:
        return False
    p,s=archive
    ident=identity(p,s)
    keyfile=key_path(path,keyfile)
    kid=key_identity(keyfile)
    state,observed=inspect(p,keyfile)
    current=latest(path)
    if not current or identity(*current)!=ident or observed not in (None,ident) or key_identity(keyfile)!=kid:
        return False
    with closing(sqlite3.connect(path,timeout=3)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS backup_verification_v40(
            id INTEGER PRIMARY KEY CHECK(id=1),identity TEXT NOT NULL,checked_at INTEGER NOT NULL,state TEXT NOT NULL,key_identity TEXT)""")
        db.execute("""INSERT INTO backup_verification_v40 VALUES(1,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET identity=excluded.identity,checked_at=excluded.checked_at,state=excluded.state,key_identity=excluded.key_identity
            WHERE excluded.checked_at>=backup_verification_v40.checked_at""",(ident,now,state,kid))
    return True


def latest_evidence(path,*,now=None,keyfile=None):
    now=int(time.time()) if now is None else int(now)
    archive=latest(path)
    state="unknown"
    checked=None
    if not archive:
        state="missing"
    else:
        p,s=archive
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='backup_verification_v40'").fetchone():
                row=db.execute("SELECT identity,checked_at,state,key_identity FROM backup_verification_v40 WHERE id=1").fetchone()
                if row and row[0]==identity(p,s) and row[3]==key_identity(key_path(path,keyfile)):
                    checked=row[1]
                    state=row[2] if 0<=now-checked<=MAX_AGE else "stale"
    return dict(state=state,label=LABELS.get(state,LABELS["unknown"]),
                checked_at=datetime.fromtimestamp(checked,MSK).strftime("%d.%m.%Y %H:%M:%S") if checked is not None else None)


def due(path,*,now=None):
    now=int(time.time()) if now is None else int(now)
    # Retry a missing/unconfirmed archive at most once per hour in the worker.
    return latest_evidence(path,now=now)["state"]!="ok"
