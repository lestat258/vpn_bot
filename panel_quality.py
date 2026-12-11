"""Bounded history of scheduled management API observations; not VPN tunnel tests."""
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from datetime import datetime,timezone,timedelta

RETENTION=7*86400
MSK=timezone(timedelta(hours=3))


def record(db,server_id,identity,now,measurement):
    state=measurement.get("state")
    elapsed=measurement.get("elapsed_ms")
    if state not in ("ok","failed","unknown"):
        raise ValueError("Invalid quality observation")
    if state!="ok":
        elapsed=None
    elif type(elapsed) not in (int,float) or not math.isfinite(elapsed) or not 0<=elapsed<=60000:
        raise ValueError("Invalid API duration")
    db.execute("""CREATE TABLE IF NOT EXISTS panel_quality_samples(
        server_id INTEGER NOT NULL,identity TEXT NOT NULL,minute INTEGER NOT NULL,
        observed_at INTEGER NOT NULL,state TEXT NOT NULL,elapsed_ms REAL,
        PRIMARY KEY(server_id,minute))""")
    # Only the first scheduled observation in a minute counts; manual checks
    # never enter the history. No client IDs or credentials are recorded.
    db.execute("""INSERT OR IGNORE INTO panel_quality_samples VALUES(?,?,?,?,?,?)""",
               (server_id,identity,now//60,now,state,elapsed))
    db.execute("DELETE FROM panel_quality_samples WHERE minute<?",((now-RETENTION)//60,))


def summarize(rows,expected):
    states=[r[0] for r in rows]
    valid=[r[1] for r in rows if r[0]=="ok" and type(r[1]) in (int,float) and math.isfinite(r[1])]
    ok=states.count("ok")
    failed=states.count("failed")
    unknown=states.count("unknown")
    observed=len(rows)
    return dict(ok=ok,failed=failed,unknown=unknown,observed=observed,expected=expected,
                coverage=round(100*observed/expected,1),
                success=round(100*ok/(ok+failed),1) if ok+failed else None,
                median_ms=round(median(valid)) if valid else None,
                p95_ms=round(sorted(valid)[math.ceil(.95*len(valid))-1]) if valid else None)


def report(path,*,now=None):
    from server_telemetry import fingerprint
    now=int(datetime.now(timezone.utc).timestamp()) if now is None else int(now)
    minute=now//60
    out=[]
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        available=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_quality_samples'").fetchone()
        for row in db.execute("SELECT id,name,url,api_token FROM servers WHERE is_active=1 ORDER BY id"):
            periods={}
            for label,minutes in (("hour",60),("day",1440)):
                samples=db.execute("""SELECT state,elapsed_ms FROM panel_quality_samples
                    WHERE server_id=? AND identity=? AND minute BETWEEN ? AND ?
                    AND observed_at<=? ORDER BY minute""",
                    (row["id"],fingerprint(row),minute-minutes+1,minute,now)).fetchall() if available else []
                periods[label]=summarize(samples,minutes)
            latest=db.execute("""SELECT observed_at,state FROM panel_quality_samples
                WHERE server_id=? AND identity=? AND minute<=? AND observed_at<=?
                ORDER BY minute DESC LIMIT 1""",(row["id"],fingerprint(row),minute,now)).fetchone() if available else None
            out.append(dict(id=row["id"],name=row["name"],**periods,
                checked_at=datetime.fromtimestamp(latest[0],MSK).strftime("%d.%m.%Y %H:%M:%S") if latest else None,
                fresh=bool(latest and 0<=now-latest[0]<=150),last_state=latest[1] if latest else None))
    return out
