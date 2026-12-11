"""Observed daily customer-state snapshots. No reconstruction of past states."""
from datetime import datetime,timedelta,timezone,date
from contextlib import closing
import sqlite3
from business_control import customer_rows
from marketing_analytics import exists

MSK=timezone(timedelta(hours=3))
DAYS=400


def capture(path,*,now=None):
    now=now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Timezone required")
    # The timestamp identifies the actual observed state, not midnight.
    day=now.astimezone(MSK).date()
    stamp=now.astimezone(timezone.utc).isoformat()
    with closing(sqlite3.connect(path,timeout=5)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS retention_observations(
            day TEXT PRIMARY KEY,observed_at TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS retention_customers(
            day TEXT NOT NULL,telegram_id INTEGER NOT NULL,active INTEGER NOT NULL CHECK(active IN (0,1)),
            PRIMARY KEY(day,telegram_id))""")
        if db.execute("SELECT 1 FROM retention_observations WHERE day=?",(day.isoformat(),)).fetchone():
            return False
        # Refuse a backward clock jump rather than rewriting the timeline.
        if db.execute("SELECT 1 FROM retention_observations WHERE day>? LIMIT 1",(day.isoformat(),)).fetchone():
            raise ValueError("Clock moved backwards")
        # In production the timestamp is the current clock. All rows are read in
        # one transaction; only analytics tables are written.
        rows=list(customer_rows(db))
        db.execute("INSERT INTO retention_observations VALUES(?,?)",(day.isoformat(),stamp))
        db.executemany("INSERT INTO retention_customers VALUES(?,?,?)",
                       ((day.isoformat(),owner,active) for owner,active in rows))
        cutoff=(day-timedelta(days=DAYS-1)).isoformat()
        db.execute("DELETE FROM retention_customers WHERE day<?",(cutoff,))
        db.execute("DELETE FROM retention_observations WHERE day<?",(cutoff,))
    return True


def report(db,first,last):
    if not exists(db,"retention_observations") or not exists(db,"retention_customers"):
        return []
    dates=db.execute("SELECT day,observed_at FROM retention_observations WHERE day BETWEEN ? AND ? ORDER BY day",
                     ((first-timedelta(days=1)).isoformat(),last.isoformat())).fetchall()
    result=[]
    prev_day=None
    previous={}
    for day,stamp in dates:
        current=dict(db.execute("SELECT telegram_id,active FROM retention_customers WHERE day=?",(day,)))
        item=dict(day=day,observed_at=stamp,active=sum(current.values()),eligible=len(current),
                  comparable=None,lost=None,reactivated=None,outside=None,rate=None)
        if prev_day is not None and date.fromisoformat(day)-date.fromisoformat(prev_day)==timedelta(days=1):
            prior_active={owner for owner,active in previous.items() if active}
            comparable=prior_active.intersection(current)
            lost=sum(not current[owner] for owner in comparable)
            item.update(comparable=len(comparable),lost=lost,
                outside=len(prior_active)-len(comparable),
                reactivated=sum(active and owner in previous and not previous[owner] for owner,active in current.items()),
                rate=round(100*lost/len(comparable),1) if comparable else None)
        if day>=first.isoformat():
            result.append(item)
        previous,prev_day=current,day
    return result
