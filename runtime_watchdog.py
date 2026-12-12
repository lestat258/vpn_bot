"""Independent local service watchdog; no panel requests or service mutations."""
import asyncio
import logging
import math
import os
import socket
import subprocess
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from system_monitor import init_tables, record_cycle, deliver
from tax_fulfillment import transaction
from dashboard_metrics import read_db

LOG = logging.getLogger(__name__)
PROFILES = {
    "production": ("panel2", "/var/lib/vpn4us/data/data.db",
        ("vpn-bot", "vpn-admin", "vpn-webhook", "x-ui"),
        "vpn4us-db-backup"),
    "test": ("node1", "/var/lib/vpn4us-test/data/data.db",
        ("vpn4us-test-bot", "vpn4us-test-admin", "vpn4us-test-webhook", "vpn4us-test-panel"),
        "vpn4us-test-db-backup"),
}
UNKNOWN = "Нет данных"
GOOD = "Работает"
BAD = "Не работает"
STALE = "Просрочено"
PROPS = ("ActiveState","Result","NRestarts","ExecMainStatus","ExecMainExitTimestamp","LoadState")


def read_unit(unit):
    """Fixed unit names supplied by a trusted profile, not by the DB."""
    if unit not in {u for p in PROFILES.values() for u in (*p[2],p[3])}:
        raise ValueError("Unit outside watchdog scope")
    try:
        p = subprocess.run(
            ["/usr/bin/systemctl","show",unit+".service","--no-pager",
             *["--property="+prop for prop in PROPS]],
            capture_output=True,text=True,timeout=4,check=True,
            env={**os.environ,"LC_ALL":"C","TZ":"UTC","SYSTEMD_PAGER":"cat"})
        return dict(line.split("=",1) for line in p.stdout.splitlines() if "=" in line)
    except (OSError,ValueError,subprocess.SubprocessError):
        return {}


def service_state(unit):
    if unit.get("LoadState") not in ("loaded","masked"):
        return UNKNOWN
    state=unit.get("ActiveState")
    if state=="active":
        return GOOD
    if state in ("inactive","failed","activating","deactivating","reloading","maintenance"):
        return BAD
    return UNKNOWN


def backup_state(unit, now):
    if unit.get("LoadState")!="loaded":
        return UNKNOWN
    if unit.get("ActiveState") in ("activating","active","deactivating"):
        return UNKNOWN
    if unit.get("Result") not in ("success",None,""):
        return BAD
    if unit.get("ExecMainStatus") not in ("0",None,""):
        return BAD
    if unit.get("Result") != "success" or unit.get("ExecMainStatus") != "0":
        return UNKNOWN
    try:
        stamp=datetime.strptime(unit["ExecMainExitTimestamp"],"%a %Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc).timestamp()
    except (KeyError,ValueError):
        return UNKNOWN
    if now < stamp:
        return UNKNOWN
    return GOOD if now-stamp<=26*3600 else STALE


def heartbeat_state(path, now):
    with closing(read_db(path)) as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE name='system_monitor_heartbeat'").fetchone()
        row=db.execute("SELECT checked_at FROM system_monitor_heartbeat WHERE id=1").fetchone() if exists else None
        if not row:
            return STALE
        stamp=row[0]
    if type(stamp) not in (int,float) or not math.isfinite(stamp):
        return UNKNOWN
    age=now-stamp
        return UNKNOWN if age<0 else GOOD if age<=180 else STALE


def maintenance_window(path, busy, now):
    # A busy release controller can defer outage alerts for at most 10 minutes.
    # An unavailable/rejected socket is not evidence of planned maintenance.
    with transaction(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS system_monitor_watchdog_maintenance(id INTEGER PRIMARY KEY CHECK(id=1), since REAL NOT NULL)")
        if not busy:
            db.execute("DELETE FROM system_monitor_watchdog_maintenance")
            return False
        db.execute("INSERT OR IGNORE INTO system_monitor_watchdog_maintenance VALUES(1,?)",(now,))
        since=db.execute("SELECT since FROM system_monitor_watchdog_maintenance WHERE id=1").fetchone()[0]
        return 0<=now-since<600


def restart_events(path, counts, now, *, suppressed=False):
    """Persist counters. A decrease is a new baseline, never a restart alert."""
    with transaction(path) as db:
        init_tables(db)
        db.execute("CREATE TABLE IF NOT EXISTS system_monitor_watchdog_restarts(unit TEXT PRIMARY KEY, count INTEGER NOT NULL)")
        for unit,count in counts.items():
            if type(count) is not int or count<0:
                continue
            old=db.execute("SELECT count FROM system_monitor_watchdog_restarts WHERE unit=?",(unit,)).fetchone()
            db.execute("INSERT INTO system_monitor_watchdog_restarts VALUES(?,?) ON CONFLICT(unit) DO UPDATE SET count=excluded.count",(unit,count))
            if suppressed or old is None or count<=old[0]:
                continue
            key="watchdog:restart:"+unit
            last=db.execute("SELECT MAX(occurred_at) FROM system_monitor_events WHERE key=?",(key,)).fetchone()[0]
            if last is None or now-last>=3600:
                db.execute("INSERT INTO system_monitor_events(key,label,kind,value,occurred_at) VALUES(?,?,?,?,?)",
                           (key,"Автоперезапуск · "+unit,"restarted",f"Зафиксировано: +{count-old[0]}",now))


async def release_busy():
    from release_control_client import query
    try:
        status=await asyncio.wait_for(query("status"),4)
        return status.get("state")=="busy"
    except Exception as exc:
        LOG.warning("Watchdog maintenance status unavailable: %s",type(exc).__name__)
        return False


async def cycle(path, profile, *, now=None, reader=read_unit, busy_probe=release_busy, sender=None):
    if profile not in PROFILES:
        raise ValueError("Unknown watchdog profile")
    _,_,units,backup=PROFILES[profile]
    now=time.time() if now is None else now
    async def probe(u):
        try:
            value=await asyncio.to_thread(reader,u)
            return value if isinstance(value,dict) else {}
        except Exception as exc:
            LOG.warning("Watchdog unit observation unavailable: %s (%s)",u,type(exc).__name__)
            return {}
    results=await asyncio.gather(*(probe(u) for u in (*units,backup)))
    raw=dict(zip((*units,backup),results))
    states={u:service_state(raw[u]) for u in units}
    webhook=units[2]
    try:
        heartbeat=await asyncio.to_thread(heartbeat_state,path,now)
    except Exception as exc:
        LOG.warning("Watchdog heartbeat unavailable: %s",type(exc).__name__)
        heartbeat=UNKNOWN
    # A known webhook outage already explains missing monitor data.
    if states[webhook]!=GOOD:
        heartbeat=UNKNOWN
    unhealthy=any(v==BAD for v in states.values()) or heartbeat==STALE
    busy=False
    if unhealthy:
        try:
            busy=(await asyncio.wait_for(busy_probe(),4)) is True
        except Exception as exc:
            LOG.warning("Watchdog maintenance status unavailable: %s",type(exc).__name__)
    suppress=await asyncio.to_thread(maintenance_window,path,busy,now)
    observations={"watchdog:service:"+u:("Служба · "+u,UNKNOWN if suppress else state)
                  for u,state in states.items()}
    observations["watchdog:heartbeat"]=("Цикл мониторинга · "+profile,UNKNOWN if suppress else heartbeat)
    observations["watchdog:backup"]=("Резервная копия · "+profile,backup_state(raw[backup],now))
    await asyncio.to_thread(record_cycle,path,observations,now=now,update_heartbeat=False)
    counts={}
    for u in units:
        value=raw[u].get("NRestarts","")
        if isinstance(value,str) and value.isdigit():
            counts[u]=int(value)
    await asyncio.to_thread(restart_events,path,counts,now,suppressed=suppress)
    # Atomic shared claim means webhook and watchdog cannot replay one event.
    await deliver(path,sender=sender,max_events=2)


def main():
    import argparse
    from runtime_config import DB_PATH
    p=argparse.ArgumentParser()
    p.add_argument("--profile",choices=PROFILES,required=True)
    profile=p.parse_args().profile
    host,path,_,_=PROFILES[profile]
    if socket.gethostname().split(".")[0]!=host or Path(DB_PATH).resolve()!=Path(path):
        raise SystemExit("Watchdog profile/host/database mismatch")
    if not Path(path).is_file():
        raise SystemExit("Watchdog database missing")
    asyncio.run(cycle(path,profile))


if __name__=="__main__":
    main()
