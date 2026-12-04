"""Read-only panel/node telemetry for administrator screens, separate from routing.

Verified HTTPS or literal loopback HTTP, bounded responses, no redirects and no API secrets in
snapshots. Inbound counters are cumulative since their last reset, not billing
period usage or a count of physical network bytes across a cascade.
"""
import asyncio
import hashlib
import json
import logging
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime,timezone,timedelta
from pathlib import Path
from urllib.parse import urlsplit
from dashboard_metrics import server_targets,token_clear,probe_panel_metrics,probe_linked_nodes,read_db,panel_url_allowed

LOG=logging.getLogger(__name__)
MAX_AGE=150
INTERVAL=60
LOCK=asyncio.Lock()


def fingerprint(row):
    return hashlib.sha256(json.dumps([row["url"],row["api_token"]],ensure_ascii=False).encode()).hexdigest()


def number(value):
    return value if type(value) is int and 0<=value<2**63 else None


def percent(value):
    return round(value,1) if type(value) in (float,int) and math.isfinite(value) and 0<=value<=100 else None


def emails(value):
    if not isinstance(value,list) or any(not isinstance(v,str) or not v for v in value):
        return None
    return set(value)


async def fetch(client,row,key,method,endpoint,*,diagnostics=None):
    def fail(reason):
        if diagnostics is not None:
            diagnostics[endpoint]=reason
        return None
    if not panel_url_allowed(row["url"]):
        return fail("Недопустимый адрес API")
    try:
        token=token_clear(row["api_token"],key)
    except Exception:
        return fail("Не удалось прочитать токен API")
    try:
        async def request():
            async with client.stream(method,row["url"].rstrip("/")+"/panel/api/"+endpoint,
                headers={"Authorization":"Bearer "+token,"Accept":"application/json"}) as response:
                if response.status_code!=200:
                    return fail(f"HTTP {response.status_code}")
                data=bytearray()
                async for part in response.aiter_bytes():
                    if len(data)+len(part)>8*1024*1024:
                        return fail("Ответ API слишком большой")
                    data.extend(part)
                try:
                    result=json.loads(data)
                except (ValueError,UnicodeError):
                    return fail("Некорректный ответ API")
            if not isinstance(result,dict) or result.get("success") is not True:
                return fail("API не подтвердил запрос")
            return result.get("obj")
        return await asyncio.wait_for(request(),8)
    except TimeoutError:
        return fail("Истекло время ожидания API")
    except Exception:
        return fail("Ошибка подключения к API (сеть или TLS)")


def inbound_scope(inbounds,node_id):
    """Deduplicate emails within a node; sum each inbound counter once."""
    unknown={"registered":None,"up":None,"down":None}
    if not isinstance(inbounds,list):
        return unknown
    seen=set()
    clients=set()
    complete=True
    up=down=0
    traffic_complete=True
    for inbound in inbounds:
        if not isinstance(inbound,dict):
            return unknown
        ident=number(inbound.get("id"))
        if not ident or ident in seen:
            return unknown
        seen.add(ident)
        host=inbound.get("nodeId")
        if host is None:
            host=0
        if type(host) is not int or host<0:
            return unknown
        # Older standalone responses can omit nodeId; a central panel with
        # linked nodes also uses null for its own local inbounds.
        if host!=node_id:
            continue
        try:
            settings=inbound.get("settings")
            if isinstance(settings,str):
                settings=json.loads(settings)
            records=settings.get("clients") if isinstance(settings,dict) else None
            if not isinstance(records,list):
                complete=False
            else:
                for record in records:
                    email=record.get("email") if isinstance(record,dict) else None
                    if not isinstance(email,str) or not email:
                        complete=False
                    else:
                        clients.add(email)
        except (ValueError,TypeError):
            complete=False
        u,d=number(inbound.get("up")),number(inbound.get("down"))
        if u is None or d is None:
            traffic_complete=False
        else:
            up+=u
            down+=d
    return {"registered":len(clients) if complete else None,
            "up":up if traffic_complete else None,"down":down if traffic_complete else None}


def make_cards(row,inbounds,metrics,nodes,online_by_node,online_union,now):
    available=isinstance(inbounds,list)
    cards=[]
    by_node=online_by_node if isinstance(online_by_node,dict) else {}
    linked_known=isinstance(nodes,list)
    # The union may only describe the local host if discovery positively
    # confirms there are no attached nodes. Never attribute a union to a node.
    local_online=emails(by_node.get("0"))
    if local_online is None and linked_known and not nodes:
        local_online=emails(online_union)
    local={"id":0,"name":str(row["name"])[:120],"state":"API доступен" if available else "Не подтверждён",
           "role":"Панель / локальные inbound","cpu":None,"memory":None,"disk":None,
           "online":len(local_online) if available and local_online is not None else None,
           **inbound_scope(inbounds,0)}
    if available:
        local.update({k:percent(metrics.get(k)) for k in ("cpu","memory","disk")})
    cards.append(local)
    if linked_known:
        seen=set()
        for node in nodes:
            nid=node.get("id")
            if type(nid) is not int or nid<=0 or nid in seen:
                continue
            seen.add(nid)
            heartbeat=node.get("lastHeartbeat")
            fresh=type(heartbeat) is int and 0<=now-heartbeat<=MAX_AGE
            enabled=node.get("enable") is True
            online=enabled and fresh and node.get("status")=="online"
            state=("Отключена" if not enabled else "Нода доступна" if online else
                   "Не подтверждена" if node.get("status")=="offline" else "Нет свежего heartbeat")
            unavailable=node.get("unavailableMetrics")
            unavailable=unavailable if isinstance(unavailable,list) else []
            connected=emails(by_node.get(str(nid))) if online else None
            card={"id":nid,"name":str(node.get("name") or nid)[:120],"role":"Подключённая VPN-нода","state":state,
                  "cpu":percent(node.get("cpuPct")) if online and "cpu" not in unavailable else None,
                  "memory":percent(node.get("memPct")) if online and "mem" not in unavailable else None,
                  # No verified disk field in linked-node heartbeat contract.
                  "disk":None,"online":len(connected) if connected is not None else None,
                  **inbound_scope(inbounds,nid)}
            if not online:
                card["up"]=card["down"]=None
            cards.append(card)
    return {"cards":cards,"nodes_known":linked_known}


async def collect(client,row,key,*,monitor=False):
    diagnostics={}
    inbound,metrics,nodes,by_node,union=await asyncio.gather(
        fetch(client,row,key,"GET","inbounds/list",diagnostics=diagnostics),
        probe_panel_metrics(client,row,key),
        probe_linked_nodes(client,row,key),
        fetch(client,row,key,"POST","clients/onlinesByNode"),
        fetch(client,row,key,"POST","clients/onlines"))
    result=make_cards(row,inbound,metrics,nodes,by_node,union,int(time.time()))
    if not isinstance(inbound,list):
        result["cards"][0]["reason"]=diagnostics.get("inbounds/list","Не подтверждён формат ответа API")
    if not monitor:
        return result
    state=("Не проверен" if not panel_url_allowed(row["url"]) else
           "API доступен" if isinstance(inbound,list) else "Не подтверждён")
    # Only the existing telemetry projection is persisted. Monitor receives
    # raw linked-node observations in memory, never API tokens in the snapshot.
    return result,{"id":row["id"],"name":row["name"],"state":state,
                   "metrics":metrics,"linked_nodes":nodes}


def save(path,row,result,now):
    with closing(sqlite3.connect(path,timeout=10)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        current=db.execute("SELECT url,api_token,is_active FROM servers WHERE id=?",(row["id"],)).fetchone()
        if not current or not current[2] or fingerprint({"url":current[0],"api_token":current[1]})!=fingerprint(row):
            return False
        db.execute("""CREATE TABLE IF NOT EXISTS server_telemetry_v23(
            server_id INTEGER PRIMARY KEY,identity TEXT NOT NULL,checked_at INTEGER NOT NULL,payload TEXT NOT NULL)""")
        changed=db.execute("""INSERT INTO server_telemetry_v23 VALUES(?,?,?,?) ON CONFLICT(server_id)
            DO UPDATE SET identity=excluded.identity,checked_at=excluded.checked_at,payload=excluded.payload
            WHERE excluded.checked_at>=server_telemetry_v23.checked_at""",
            (row["id"],fingerprint(row),now,json.dumps(result,ensure_ascii=False))).rowcount
        return changed==1


async def refresh(path,server_id=None):
    import httpx
    async with LOCK:
        rows,key=await asyncio.to_thread(server_targets,path)
        rows=[r for r in rows if server_id is None or r["id"]==server_id]
        async with httpx.AsyncClient(timeout=5,verify=True,follow_redirects=False,trust_env=False) as client:
            limit=asyncio.Semaphore(8)
            async def one(row):
                async with limit:
                    result,observation=await collect(client,row,key,monitor=True)
                    saved=await asyncio.to_thread(save,path,row,result,int(time.time()))
                    return observation if saved else None
            observations=await asyncio.gather(*(one(row) for row in rows))
        return {"panels":[item for item in observations if item is not None],
                "truncated":any(item is None for item in observations)}


def snapshot(path,server_id=None,*,now=None):
    now=int(time.time()) if now is None else now
    with closing(read_db(path)) as db:
        db.execute("BEGIN")
        has=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='server_telemetry_v23'").fetchone()
        rows=db.execute("SELECT id,name,url,api_token,is_active FROM servers ORDER BY id").fetchall()
        output=[]
        for row in rows:
            if server_id is not None and row["id"]!=server_id:
                continue
            entry=db.execute("SELECT identity,checked_at,payload FROM server_telemetry_v23 WHERE server_id=?",(row["id"],)).fetchone() if has else None
            valid=bool(entry and entry[0]==fingerprint(row) and row["is_active"])
            fresh=valid and 0<=now-entry[1]<=MAX_AGE
            payload=json.loads(entry[2]) if valid else {"cards":[],"nodes_known":False}
            cards=payload["cards"] or [{"id":0,"name":row["name"],"role":"Панель / локальные inbound","state":"Нет данных",
                                       **dict.fromkeys(("cpu","memory","disk","online","registered","up","down"))}]
            if not fresh:
                cards=[{**card,"reason":None,"state":"Устаревшие данные" if valid else "Отключён" if not row["is_active"] else "Нет данных",
                        **dict.fromkeys(("cpu","memory","disk","online","registered","up","down"))} for card in cards]
            output.append({"id":row["id"],"name":row["name"],"cards":cards,
                "fresh":bool(fresh),"nodes_known":bool(fresh and payload["nodes_known"]),
                "checked_at":entry[1] if valid else None})
        return output


def time_label(ts):
    return datetime.fromtimestamp(ts,timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S МСК") if ts is not None else "Нет данных"


def metric_label(v,suffix=""):
    return "Нет данных" if v is None else f"{v:g}{suffix}"


def meter(v):
    if v is None:
        return "—"
    filled=round(v/10)
    return "■"*filled+"□"*(10-filled)+"  "+metric_label(v,"%")

def traffic_label(v):
    return "Нет данных" if v is None else f"{v/1024**3:.2f} ГиБ"


async def worker(path):
    while True:
        try:
            await refresh(path)
        except Exception as exc:
            LOG.warning("Server telemetry unavailable: %s",type(exc).__name__)
        await asyncio.sleep(INTERVAL)
