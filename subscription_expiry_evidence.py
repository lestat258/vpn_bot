"""Exact expiry evidence, independent of process timezone.

Legacy native subscriptions stored naive UTC or Moscow wall time. A panel
match alone does not establish DB authority for automatic changes. New
confirmed writes retain the date format and record exact UTC milliseconds
in the same SQLite transaction. No bulk rewrite of historical dates.
"""
from datetime import datetime, timezone, timedelta

MSK=timezone(timedelta(hours=3))


def candidates(value):
    if value=="":
        return (0,)
    if not isinstance(value,str):
        raise ValueError("Invalid local expiry")
    d=datetime.fromisoformat(value)
    if d.tzinfo is not None:
        return (int(d.timestamp()*1000),)
    return tuple(sorted({int(d.replace(tzinfo=z).timestamp()*1000) for z in (timezone.utc,MSK)}))


def compatible(value,epoch):
    return type(epoch) is int and epoch>=0 and any(abs(epoch-x)<=1 for x in candidates(value))


def table(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def reference(db,sid,end):
    values=candidates(end)
    if len(values)==1:
        return values[0]
    if table(db,"subscription_expiry_evidence"):
        row=db.execute("SELECT end_date,expiry_ms FROM subscription_expiry_evidence WHERE subscription_id=?",(sid,)).fetchone()
        if row:
            return row[1] if row[0]==end and compatible(end,row[1]) else None
    if table(db,"admin_key_edits"):
        row=db.execute("""SELECT requested_end,requested_expiry_ms,state FROM admin_key_edits
            WHERE subscription_id=? ORDER BY id DESC LIMIT 1""",(sid,)).fetchone()
        if row and row[2]=="done" and row[0]==end and compatible(end,row[1]):
            return row[1]
    return None


def require_reference(db,sid,end):
    value=reference(db,sid,end)
    if value is None:
        raise ValueError("Legacy expiry timezone is not proven")
    return value


def record(db,sid,end,epoch,source):
    if not compatible(end,epoch):
        raise ValueError("Expiry evidence inconsistent with local date")
    db.execute("""CREATE TABLE IF NOT EXISTS subscription_expiry_evidence(
        subscription_id INTEGER PRIMARY KEY,end_date TEXT NOT NULL,expiry_ms INTEGER NOT NULL,
        source TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""INSERT INTO subscription_expiry_evidence(subscription_id,end_date,expiry_ms,source)
        VALUES(?,?,?,?) ON CONFLICT(subscription_id) DO UPDATE SET end_date=excluded.end_date,
        expiry_ms=excluded.expiry_ms,source=excluded.source,updated_at=CURRENT_TIMESTAMP""",
        (sid,end,epoch,source))


def matches(db,sid,end,actual,*,allow_legacy=False):
    expected=reference(db,sid,end)
    if expected is not None:
        return type(actual) is int and abs(actual-expected)<=1
    return allow_legacy and compatible(end,actual)


def next_end(original,old_ms,new_ms):
    """Preserve the previous wall-clock representation, not the current TZ."""
    d=datetime.fromisoformat(original)
    if d.tzinfo is not None:
        return datetime.fromtimestamp(new_ms/1000,tz=d.tzinfo)
    zones=[z for z in (timezone.utc,MSK) if abs(int(d.replace(tzinfo=z).timestamp()*1000)-old_ms)<=1]
    if len(zones)!=1:
        raise ValueError("Original timezone unconfirmed")
    return datetime.fromtimestamp(new_ms/1000,tz=zones[0]).replace(tzinfo=None)
