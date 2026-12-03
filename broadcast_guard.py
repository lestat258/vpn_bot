"""Independent, fail-closed delivery attempt journal.

Not part of data.db snapshots. Restoring a main database cannot erase attempts.
Missing/replaced guard generations invalidate old queued jobs. Full machine
snapshot rollback (including this file) still requires operator reconciliation.
"""
import os
import secrets
import sqlite3
from pathlib import Path
from contextlib import closing,contextmanager


def guard_path(path):
    return Path(path).resolve().with_name("broadcast-delivery-guard.db")


@contextmanager
def connection(path,*,create=False):
    target=guard_path(path)
    if create:
        # Keep new guard databases private, without replacing an existing file.
        try:
            fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    with closing(sqlite3.connect(target.as_uri()+"?mode=rw",uri=True,timeout=15)) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        with db:
            if create:
                db.execute("""CREATE TABLE IF NOT EXISTS guard_identity(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),generation TEXT NOT NULL)""")
                db.execute("INSERT OR IGNORE INTO guard_identity VALUES(1,?)",(secrets.token_hex(32),))
                db.execute("""CREATE TABLE IF NOT EXISTS attempted(
                    job_key TEXT NOT NULL,telegram_id INTEGER NOT NULL,
                    PRIMARY KEY(job_key,telegram_id))""")
            yield db


def generation(path,*,create=False):
    try:
        with connection(path,create=create) as db:
            row=db.execute("SELECT generation FROM guard_identity WHERE singleton=1").fetchone()
            return row[0] if row and isinstance(row[0],str) and len(row[0])==64 else None
    except (sqlite3.Error,OSError):
        if create:
            raise
        return None


def claim(path,expected,job_key,uid):
    if not expected or not job_key:
        return False
    # Return true only after the independent commit. If this succeeds but
    # the process dies before the API call, the outcome remains unknown.
    with connection(path) as db:
        row=db.execute("SELECT generation FROM guard_identity WHERE singleton=1").fetchone()
        if row!=(expected,):
            return False
        return db.execute("INSERT OR IGNORE INTO attempted VALUES(?,?)",(job_key,uid)).rowcount==1
