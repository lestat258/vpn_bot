"""Read-only report over scheduled canary observations, with bounded history.

The worker publishes its actual configuration to the database: the web process
need not share its environment. A name is an operator label, not a proof of
physical exit location. No addresses, port numbers, credentials or URLs stored.
"""
import json
import sqlite3
import time
from pathlib import Path
from contextlib import closing
from datetime import datetime,timezone,timedelta
from panel_quality import summarize
from tax_fulfillment import transaction

MSK=timezone(timedelta(hours=3))
RETENTION=7*86400
MAX_AGE=150


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS route_quality_config(
        id INTEGER PRIMARY KEY CHECK(id=1),observed_at INTEGER NOT NULL,
        state TEXT NOT NULL,routes_json TEXT NOT NULL,
        reference_state TEXT,reference_ms INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS route_quality_samples(
        identity TEXT NOT NULL,minute INTEGER NOT NULL,observed_at INTEGER NOT NULL,
        state TEXT NOT NULL,raw TEXT NOT NULL,elapsed_ms INTEGER,
        quality TEXT NOT NULL,reference_state TEXT NOT NULL,reference_ms INTEGER,
        PRIMARY KEY(identity,minute))""")


def record(path,batch,*,now=None):
    now=int(time.time()) if now is None else int(now)
    config=batch["configuration"]
    routes=batch["routes"]
    reference=batch.get("reference")
    if config not in ("enabled","disabled","invalid") or len(routes)>8:
        raise ValueError("Invalid route history")
    if config!="enabled" and routes:
        raise ValueError("Invalid route state")
    public=[{k:r[k] for k in ("identity","name","threshold")} for r in routes]
    with transaction(path) as db:
        schema(db)
        old=db.execute("SELECT observed_at FROM route_quality_config WHERE id=1").fetchone()
        if old and old[0]>now:
            return False
        for r in routes:
            if r["state"] not in ("ok","failed","unknown") or r["raw"] not in ("ok","failed","unknown") or r["quality"] not in ("normal","slow","unknown","not_configured"):
                raise ValueError("Invalid route observation")
            db.execute("INSERT OR IGNORE INTO route_quality_samples VALUES(?,?,?,?,?,?,?,?,?)",
                (r["identity"],now//60,now,r["state"],r["raw"],r["elapsed_ms"],r["quality"],
                 reference["state"],reference["elapsed_ms"]))
        db.execute("""INSERT INTO route_quality_config VALUES(1,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET observed_at=excluded.observed_at,state=excluded.state,
            routes_json=excluded.routes_json,reference_state=excluded.reference_state,reference_ms=excluded.reference_ms""",
            (now,config,json.dumps(public,ensure_ascii=False),reference["state"] if reference else None,
             reference["elapsed_ms"] if reference else None))
        db.execute("DELETE FROM route_quality_samples WHERE minute<?",((now-RETENTION)//60,))
    return True


def fmt(t):
    return datetime.fromtimestamp(t,MSK).strftime("%d.%m.%Y %H:%M:%S") if t is not None else None


def period(rows,expected):
    out=summarize([(r["state"],r["elapsed_ms"]) for r in rows],expected)
    out.update(slow=sum(r["quality"]=="slow" for r in rows),
               slow_unknown=sum(r["state"]=="ok" and r["quality"]=="unknown" for r in rows),
               reference_unknown=sum(r["reference_state"]!="ok" for r in rows),
               missing=max(0,expected-len(rows)))
    return out


def report(path,*,now=None):
    now=int(time.time()) if now is None else int(now)
    result=dict(configuration="unobserved",fresh=False,checked_at=None,reference=None,routes=[])
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='route_quality_config'").fetchone():
            return result
        config=db.execute("SELECT * FROM route_quality_config WHERE id=1").fetchone()
        if not config:
            return result
        fresh=0<=now-config["observed_at"]<=MAX_AGE
        result.update(configuration=config["state"],fresh=fresh,checked_at=fmt(config["observed_at"]),
                      reference=dict(state=config["reference_state"],elapsed_ms=config["reference_ms"]) if fresh and config["reference_state"] else None)
        minute=now//60
        for r in json.loads(config["routes_json"]):
            rows=[dict(x) for x in db.execute("""SELECT observed_at,minute,state,raw,elapsed_ms,quality,reference_state
                FROM route_quality_samples WHERE identity=? AND minute BETWEEN ? AND ? AND observed_at<=?
                ORDER BY minute""",(r["identity"],minute-1439,minute,now))]
            latest=rows[-1] if rows else None
            current=latest if fresh and latest and 0<=now-latest["observed_at"]<=MAX_AGE else None
            hours=[x for x in rows if x["minute"]>=minute-59]
            result["routes"].append(dict(name=r["name"],threshold=r["threshold"],
                checked_at=fmt(latest["observed_at"]) if latest else None,
                current=current,hour=period(hours,60),day=period(rows,1440)))
    return result
