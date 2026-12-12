"""Independent read-only probes and durable incident transitions.

Only dedicated monitor and retention-observation tables are written. No retries after ambiguous Telegram
delivery. CPU uses counters over the interval, not a momentary sample.
"""
import asyncio
import logging
import math
import time
from contextlib import closing
from datetime import datetime, timezone, timedelta
from html import escape
from pathlib import Path

from dashboard_metrics import local_metrics, cpu_ticks, cpu_percent, probe_panels, read_db
from tax_fulfillment import transaction
from payment_admin_alerts import send

LOG = logging.getLogger(__name__)
INTERVAL = 60
MAX_GAP = 150
LIMITS = {"cpu": (90, 80), "memory": (85, 80), "disk": (85, 80)}
LABELS = {"cpu": "CPU сервера админки", "memory": "Память сервера админки", "disk": "Диск сервера админки"}


def init_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS system_monitor_state (
        key TEXT PRIMARY KEY, label TEXT NOT NULL, active INTEGER NOT NULL,
        bad_since REAL, bad_count INTEGER NOT NULL, good_count INTEGER NOT NULL,
        checked_at REAL NOT NULL, value TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS system_monitor_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, label TEXT NOT NULL,
        kind TEXT NOT NULL, value TEXT NOT NULL, occurred_at REAL NOT NULL,
        delivery TEXT NOT NULL DEFAULT 'pending'
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS system_monitor_heartbeat (
        id INTEGER PRIMARY KEY CHECK(id=1), checked_at REAL NOT NULL
    )""")


def classify(key, value):
    if key.startswith("routecanary:"):
        return ("good" if isinstance(value,str) and value.startswith("HTTPS 204 · ") else
                "bad" if isinstance(value,str) and (value=="Проверка не прошла" or value.startswith("Медленный контрольный запрос · ")) else "unknown")
    if key.startswith("opsworker:"):
        return {"Задача выполняется":"good","Цикл завершён":"good","Задача остановлена":"bad","Цикл не завершён":"bad"}.get(value,"unknown")
    if key.startswith("opsbackup:"):
        return {"Архив проверен":"good","Архив не прошёл проверку":"bad"}.get(value,"unknown")
    if key.startswith(("watchdog:","opsqueue:")):
        return {"Работает":"good","Не работает":"bad","Просрочено":"bad"}.get(value,"unknown")
    if key.startswith("panel:"):
        if value == "API доступен":
            return "good"
        if value == "Не подтверждён":
            return "bad"
        return "unknown"
    metric = key.rsplit(":", 1)[-1]
    if metric not in LIMITS or not isinstance(value,(int,float)) or not math.isfinite(value) or not 0 <= value <= 100:
        return "unknown"
    high, low = LIMITS[metric]
    if (value >= high if metric == "disk" else value > high):
        return "bad"
    if value <= low:
        return "good"
    return "neutral"


def record_cycle(path, observations, *, now, checked_keys=None, update_heartbeat=True, canary_keys=None):
    """A transaction records state and event atomically. Unknown never recovers."""
    with transaction(path) as db:
        init_tables(db)
        for key,(label,value) in observations.items():
            old = db.execute("SELECT * FROM system_monitor_state WHERE key=?",(key,)).fetchone()
            active = bool(old and old["active"])
            continuous = bool(old and 0 < now-old["checked_at"] <= MAX_GAP)
            bad_since = old["bad_since"] if continuous else None
            bad_count = old["bad_count"] if continuous else 0
            good_count = old["good_count"] if continuous else 0
            status = classify(key,value)
            kind = None
            if status == "bad":
                if bad_since is None:
                    bad_since = now
                bad_count += 1
                good_count = 0
                metric = key.rsplit(":", 1)[-1]
                threshold = (bad_count >= 3 if key.startswith(("panel:","watchdog:","routecanary:","opsqueue:","opsworker:","opsbackup:")) else
                             True if metric == "disk" else now-bad_since >= 300)
                if not active and threshold:
                    active,kind = True,"opened"
                elif active and threshold and key.startswith("watchdog:"):
                    last=db.execute("SELECT MAX(occurred_at) FROM system_monitor_events WHERE key=? AND kind IN ('opened','reminder')",(key,)).fetchone()[0]
                    if last is not None and now-last>=3600:
                        kind="reminder"
            elif status == "good":
                bad_since,bad_count = None,0
                good_count += 1
                if active and good_count >= 2:
                    active,kind = False,"recovered"
            else:
                bad_since,bad_count,good_count = None,0,0
            display = (str(value) if key.startswith(("panel:","watchdog:","routecanary:","opsqueue:","opsworker:","opsbackup:")) else
                       f"{value:.1f}%" if status != "unknown" else "Нет данных")
            db.execute("""INSERT INTO system_monitor_state(key,label,active,bad_since,bad_count,good_count,checked_at,value)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
                label=excluded.label,active=excluded.active,bad_since=excluded.bad_since,
                bad_count=excluded.bad_count,good_count=excluded.good_count,
                checked_at=excluded.checked_at,value=excluded.value""",
                (key,label,int(active),bad_since,bad_count,good_count,now,display))
            if kind:
                db.execute("INSERT INTO system_monitor_events(key,label,kind,value,occurred_at) VALUES (?,?,?,?,?)",
                           (key,label,kind,display,now))
        # Disabled or deleted servers leave monitoring scope, not a fake recovery.
        if checked_keys is not None:
            for row in db.execute("SELECT key,label,active FROM system_monitor_state WHERE key LIKE 'panel:%' OR key LIKE 'node:%'").fetchall():
                if row["key"] not in checked_keys:
                    if row["active"]:
                        db.execute("INSERT INTO system_monitor_events(key,label,kind,value,occurred_at,delivery) VALUES (?,?,?,?,?,'not_required')",
                                   (row["key"],row["label"],"removed","Исключён из мониторинга",now))
                    db.execute("DELETE FROM system_monitor_state WHERE key=?",(row["key"],))
        if canary_keys is not None:
            for row in db.execute("SELECT key,label,active FROM system_monitor_state WHERE key LIKE 'routecanary:%'").fetchall():
                if row["key"] not in canary_keys:
                    if row["active"]:
                        db.execute("INSERT INTO system_monitor_events(key,label,kind,value,occurred_at,delivery) VALUES (?,?,?,?,?,'not_required')",
                            (row["key"],row["label"],"removed","Исключён из мониторинга",now))
                    db.execute("DELETE FROM system_monitor_state WHERE key=?",(row["key"],))
        if update_heartbeat:
            db.execute("INSERT INTO system_monitor_heartbeat(id,checked_at) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at",(now,))


def event_work(path):
    with closing(read_db(path)) as db:
        db.execute("BEGIN")
        names={row[0] for row in db.execute("""SELECT name FROM sqlite_master
            WHERE type='table' AND name IN ('system_monitor_state','system_monitor_events','system_monitor_heartbeat')""")}
        # Preserve the existing lazy initialization behavior.
        if len(names)!=3:
            return True
        return bool(db.execute("SELECT 1 FROM system_monitor_events WHERE delivery='pending' LIMIT 1").fetchone())


def claim_event(path):
    if not event_work(path):
        return None
    with transaction(path) as db:
        init_tables(db)
        setting=db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
        if not setting or not str(setting[0]).isdigit() or int(setting[0]) <= 0:
            return None
        event=db.execute("SELECT * FROM system_monitor_events WHERE delivery='pending' ORDER BY id LIMIT 1").fetchone()
        if event is None:
            return None
        db.execute("UPDATE system_monitor_events SET delivery='attempted' WHERE id=?",(event["id"],))
        return int(setting[0]),dict(event)


def finish_event(path, event_id, state):
    with transaction(path) as db:
        db.execute("UPDATE system_monitor_events SET delivery=? WHERE id=? AND delivery='attempted'",(state,event_id))


async def deliver(path, *, sender=None, max_events=10):
    # Bound the batch; a claimed send is never replayed even after a restart.
    for _ in range(max_events):
        claimed=await asyncio.to_thread(claim_event,path)
        if claimed is None:
            break
        recipient,event=claimed
        from monitoring_view import notice_message
        message=notice_message(event)
        try:
            await asyncio.wait_for((sender or send)(recipient,message),20)
        except Exception as exc:
            LOG.warning("Monitor notification not confirmed: %s",type(exc).__name__)
            state="unconfirmed"
        else:
            state="sent"
        await asyncio.to_thread(finish_event,path,event["id"],state)


def linked_observations(panel, now):
    observations = {}
    for row in panel["linked_nodes"]:
        node_id = row["id"]
        # Indirect nodes do not have a stable ID or resource samples on this panel.
        if node_id <= 0 or row.get("enable") is not True:
            continue
        name = str(row.get("name") or node_id) + " · через " + panel["name"]
        identity = f"{panel['id']}:linked:{node_id}"
        status = row.get("status")
        heartbeat = row.get("lastHeartbeat")
        fresh = type(heartbeat) is int and 0 <= now - heartbeat <= MAX_GAP
        state = "Не проверен"
        if status == "offline":
            state = "Не подтверждён"
        elif status == "online" and fresh:
            state = "API доступен"
        observations["panel:" + identity] = ("Статус ноды · " + name, state)
        unavailable = row.get("unavailableMetrics")
        if not isinstance(unavailable, list):
            unavailable = []
        for metric, field, key, label in (
            ("cpu", "cpuPct", "cpu", "CPU"),
            ("memory", "memPct", "mem", "Память"),
        ):
            value = row.get(field)
            if state != "API доступен" or key in unavailable or type(value) not in (int, float):
                value = None
            observations[f"node:{identity}:{metric}"] = (label + " · " + name, value)
    return observations


async def sample(path, previous=None, *, panel_probe=None):
    # The CPU observation is valid only across a recent contiguous interval.
    try:
        ticks=await asyncio.to_thread(cpu_ticks,Path("/proc"))
        stamp=time.monotonic()
        current=(stamp,ticks)
        cpu=cpu_percent(previous[1],ticks) if previous and 30 <= stamp-previous[0] <= MAX_GAP else None
    except (OSError,ValueError,IndexError):
        current,cpu=None,None
    local=await asyncio.to_thread(local_metrics)
    obs={key:(LABELS[key],cpu if key=="cpu" else local["percent"][key]) for key in LIMITS}
    keys=None
    unavailable_parents = set()
    try:
        result=await (panel_probe(path) if panel_probe is not None else probe_panels(path, discover_nodes=True))
        now = time.time()
        observed=set()
        metric_labels={"cpu":"CPU","memory":"Память","disk":"Диск"}
        for panel in result["panels"]:
            server_id=str(panel["id"])
            api_key="panel:"+server_id
            observed.add(api_key)
            obs[api_key]=("API 3x-ui · "+panel["name"],panel["state"])
            metrics=panel.get("metrics",{})
            for metric in ("cpu","memory","disk"):
                metric_key="node:"+server_id+":"+metric
                observed.add(metric_key)
                obs[metric_key]=(metric_labels[metric]+" · "+panel["name"],metrics.get(metric))
            if panel["linked_nodes"] is None:
                unavailable_parents.add(server_id)
            else:
                linked = linked_observations(panel, now)
                obs.update(linked)
                observed.update(linked)
        if not result["truncated"]:
            keys=observed
    except Exception as exc:
        LOG.warning("Monitor API snapshot unavailable: %s",type(exc).__name__)
    # A failed global probe must break consecutive evidence, not indicate recovery.
    with closing(read_db(path)) as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_monitor_state'").fetchone()
        if exists and (keys is None or unavailable_parents):
            for row in db.execute("SELECT key,label FROM system_monitor_state WHERE key LIKE 'panel:%' OR key LIKE 'node:%'"):
                key = row["key"]
                parts = key.split(":")
                if keys is None or (len(parts) >= 4 and parts[2] == "linked" and parts[1] in unavailable_parents):
                    obs.setdefault(key, (row["label"], "Не проверен" if key.startswith("panel:") else None))
                    if keys is not None:
                        keys.add(key)
    return current,obs,keys


async def monitor_worker(path, *, panel_probe=None, worker_probe=None):
    previous=None
    retention_day=None
    next_backup_check=0
    while True:
        started=time.monotonic()
        try:
            from retention_history import capture,MSK
            stamp=datetime.now(timezone.utc)
            day=stamp.astimezone(MSK).date()
            if day!=retention_day:
                await asyncio.to_thread(capture,path,now=stamp)
                retention_day=day
        except Exception as exc:
            LOG.warning("Retention snapshot unavailable: %s",type(exc).__name__)
        if started>=next_backup_check:
            next_backup_check=started+3600
            try:
                from backup_verification import due,verify
                if await asyncio.to_thread(due,path):
                    await asyncio.to_thread(verify,path)
            except Exception as exc:
                LOG.warning("Backup verification unavailable: %s",type(exc).__name__)
        try:
            previous,obs,keys=await sample(path,previous,panel_probe=panel_probe)
            try:
                from operations_audit import observations as queue_observations
                obs.update(await asyncio.to_thread(queue_observations,path))
            except Exception as exc:
                LOG.warning("Operational queue observations unavailable: %s",type(exc).__name__)
                for name,label in (("fulfillment","Исполнение оплаты"),("fiscal","Формирование чека"),("refund","Полный возврат")):
                    obs["opsqueue:"+name]=(label,"Нет данных")
            try:
                from backup_verification import latest_evidence
                backup=await asyncio.to_thread(latest_evidence,path)
                obs["opsbackup:archive"]=("Проверка зашифрованного архива",
                    {"ok":"Архив проверен","bad":"Архив не прошёл проверку"}.get(backup["state"],"Нет данных"))
            except Exception:
                obs["opsbackup:archive"]=("Проверка зашифрованного архива","Нет данных")
            if worker_probe is not None:
                obs.update(worker_probe())
            from route_canary import collect as collect_canaries
            from route_quality import record as record_route_quality
            canary_keys=None
            try:
                batch=await collect_canaries()
                canaries=batch["observations"]
                canary_keys=set(canaries)
                obs.update(canaries)
            except Exception as exc:
                batch=dict(configuration="invalid",routes=[],reference=None)
                LOG.warning("Canary configuration or probe unavailable: %s",type(exc).__name__)
                with closing(read_db(path)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_monitor_state'").fetchone():
                        for row in db.execute("SELECT key,label FROM system_monitor_state WHERE key LIKE 'routecanary:%'"):
                            obs[row["key"]]=(row["label"],"Не подтверждён")
            try:
                await asyncio.to_thread(record_route_quality,path,batch,now=int(time.time()))
            except Exception as exc:
                LOG.warning("Route quality history unavailable: %s",type(exc).__name__)
            await asyncio.to_thread(record_cycle,path,obs,now=time.time(),checked_keys=keys,canary_keys=canary_keys)
        except Exception as exc:
            previous=None
            LOG.error("Monitor sample failed: %s",type(exc).__name__)
        await asyncio.sleep(max(1,INTERVAL-(time.monotonic()-started)))


async def delivery_worker(path):
    while True:
        try:
            await deliver(path)
        except Exception as exc:
            LOG.error("Monitor delivery worker failed: %s",type(exc).__name__)
        await asyncio.sleep(30)


def history(path, now=None):
    now=time.time() if now is None else now
    result={"heartbeat":None,"fresh":False,"states":[],"events":[]}
    with closing(read_db(path)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_monitor_heartbeat'").fetchone():
            return result
        row=db.execute("SELECT checked_at FROM system_monitor_heartbeat WHERE id=1").fetchone()
        stamp=row[0] if row else None
        valid=type(stamp) in (int,float) and math.isfinite(stamp)
        result["heartbeat"]=stamp if valid else None
        result["fresh"]=bool(valid and 0 <= now-stamp <= MAX_GAP)
        result["states"]=[dict(row) for row in db.execute("SELECT key,label,active,value,checked_at FROM system_monitor_state ORDER BY key")]
        result["events"]=[dict(row) for row in db.execute("SELECT key,label,kind,value,occurred_at,delivery FROM system_monitor_events ORDER BY id DESC LIMIT 50")]
    return result
