"""Read-only, owner-bound key diagnostic; no provisioning, repairs or credentials in output."""
import asyncio
import sqlite3
import time
from pathlib import Path
from contextlib import closing
from urllib.parse import quote
from admin_key_removal import target,verify_memberships,visible_clause
from dashboard_metrics import fetch_panel_object
from subscription_expiry_evidence import reference,compatible
from refund_access import access_refund_hold

LOCK=asyncio.Lock()


def facts(path,owner,sid):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        row=db.execute("SELECT s.id,s.server_id,s.is_active,s.end_date,u.is_blocked FROM subscriptions s JOIN users u ON u.telegram_id=s.telegram_id WHERE s.id=? AND s.telegram_id=? AND "+visible_clause(db),(sid,owner)).fetchone()
        if row is None:
            raise LookupError("Key not found")
        base=dict(row)
        try:
            key,ids=target(db,sid,owner)
            ref=reference(db,sid,key["end_date"])
            setting=db.execute("SELECT value FROM settings WHERE key='encryption_key'").fetchone()
            hold=access_refund_hold(db,sid)
            return base,(key,ids,ref,setting[0] if setting else None,hold)
        except (ValueError,TypeError,sqlite3.Error):
            return base,None


def evaluate(key,ids,ref,payload,inbounds,now):
    if not isinstance(payload,dict) or not isinstance(inbounds,list):
        return dict(state="unavailable",checks=[],routes=[])
    try:
        c=payload["client"]
        actual=payload["inboundIds"]
        if (not isinstance(c,dict) or c.get("email")!=key["xui_email"]
                or key["xui_client_uid"] not in (c.get("id"),c.get("uuid"))
                or any(c.get(k) not in (None,"",key["xui_client_uid"]) for k in ("id","uuid"))
                or c.get("subId")!=key["xui_subid"]
                or not isinstance(actual,list) or any(type(i) is not int or i<=0 for i in actual)
                or len(set(actual))!=len(actual)):
            raise ValueError("Identity")
        verify_memberships(inbounds,key,tuple(sorted(actual)))
        expiry,limit,used=c.get("expiryTime"),c.get("totalGB"),payload.get("usedTraffic")
        if type(expiry) is not int or expiry<0 or type(limit) is not int or limit<0 or type(c.get("enable")) is not bool:
            raise ValueError("Terms")
        checks=[("Идентификация на назначенной панели","ok"),
                ("Привязки совпадают с БД","ok" if tuple(sorted(actual))==ids else "review"),
                ("Клиент включён","ok" if c["enable"] else "review"),
                ("Срок на панели не истёк","ok" if expiry==0 or expiry>now else "review"),
                ("Срок совпадает с БД","ok" if ref is not None and abs(expiry-ref)<=1 else
                    "unknown" if ref is None and compatible(key["end_date"],expiry) else "review"),
                ("Лимит трафика не исчерпан","unknown" if type(used) is not int or used<0 else
                    "ok" if limit==0 or used<limit else "review")]
        routes=[]
        for r in inbounds:
            if r["id"] not in actual:
                continue
            enabled=r.get("enable")
            hidden=r.get("excludeFromSub")
            routes.append(dict(id=r["id"],node=r.get("nodeId") if type(r.get("nodeId")) is int else None,
                state="visible" if enabled is True and hidden is False else
                    "disabled" if enabled is False else "hidden" if hidden is True else "unknown"))
        checks.append(("Есть включённый видимый inbound","ok" if any(r["state"]=="visible" for r in routes)
                       else "unknown" if any(r["state"]=="unknown" for r in routes) else "review"))
        return dict(state="observed",checks=checks,routes=routes)
    except (ValueError,TypeError,KeyError,AttributeError):
        return dict(state="review",checks=[],routes=[])


async def diagnose(path,owner,sid,*,fetch=fetch_panel_object,client_factory=None):
    base,verified=await asyncio.to_thread(facts,path,owner,sid)
    out=dict(id=sid,owner=owner,server=base["server_id"],local_active=base["is_active"]==1,
             blocked=base["is_blocked"]==1,refund_hold=None,state="unknown",checks=[],routes=[])
    if not verified:
        return out
    key,ids,ref,secret,hold=verified
    out["refund_hold"]=hold
    if client_factory is None:
        import httpx
        client_factory=lambda:httpx.AsyncClient(timeout=5,verify=True,follow_redirects=False,trust_env=False)
    row={"url":key["url"],"api_token":key["api_token"]}
    async with client_factory() as client:
        payload,inbounds=await asyncio.gather(
            fetch(client,row,secret,"GET","clients/get/"+quote(key["xui_email"],safe="")),
            fetch(client,row,secret,"GET","inbounds/list"))
    current=await asyncio.to_thread(facts,path,owner,sid)
    if current!=(base,verified):
        out["state"]="changed"
        return out
    out.update(evaluate(key,ids,ref,payload,inbounds,time.time_ns()//1000000))
    return out
