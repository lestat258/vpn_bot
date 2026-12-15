"""Subscription device registry via the assigned 3x-ui 3.12.0 panel.

HWID identifies subscription fetches, not live Xray connections. Do not expose
raw HWIDs, tokens, credentials or other subscribers' device records.
"""
import asyncio
import hashlib
import hmac
import json
import re
import unicodedata
from datetime import datetime, timezone
from html import escape
from urllib.parse import quote

from subscription_traffic import target, MAX_BYTES

_LIMIT = asyncio.Semaphore(8)
STANDARD_LIMIT = 5


def new_key_limit(path, *, manual_issue=False):
    """Staged rollout: opt in only after client and lifecycle acceptance."""
    if manual_issue:
        return 0
    import sqlite3
    from pathlib import Path
    from contextlib import closing
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute("SELECT value FROM settings WHERE key='hwid_new_keys'").fetchone()
    return STANDARD_LIMIT if row and row[0] == "5" else 0


def verified_limit(reply, email, uid, subid):
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise ValueError("Panel identity unavailable")
    obj = reply.get("obj")
    client = obj.get("client") if isinstance(obj, dict) else None
    if (not isinstance(client, dict) or client.get("email") != email
            or uid not in (client.get("uuid"), client.get("id")) or client.get("subId") != subid):
        raise ValueError("Panel identity mismatch")
    limit = client.get("limitHwid")
    if type(limit) is not int or not 0 <= limit <= 10000:
        raise ValueError("HWID limit unavailable")
    return limit


def safe_label(value, size=48):
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value[:size * 2]
                   if not unicodedata.category(c).startswith("C")).strip()[:size]


def timestamp(value):
    if type(value) is not int or not 0 < value < 4102444800000:
        return None
    return value


def parse_devices(reply):
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise ValueError("Device registry unavailable")
    rows = reply.get("obj")
    if not isinstance(rows, list) or len(rows) > 10000:
        raise ValueError("Invalid device registry")
    devices = []
    ids = set()
    for r in rows:
        if not isinstance(r, dict):
            raise ValueError("Invalid device row")
        did, blocked = r.get("id"), r.get("blocked")
        if type(did) is not int or did <= 0 or did in ids or type(blocked) is not bool:
            raise ValueError("Invalid device identity")
        ids.add(did)
        # Only a short digest of stable device facts travels in callbacks.
        fingerprint = r.get("fingerprint")
        first = timestamp(r.get("firstSeen"))
        stamp = (hashlib.sha256(f"{did}:{first}:{fingerprint}".encode()).hexdigest()[:16]
                 if first and isinstance(fingerprint,str) and re.fullmatch(r"[a-fA-F0-9]{12}",fingerprint) else None)
        devices.append(dict(id=did, blocked=blocked, stamp=stamp,
                            model=safe_label(r.get("deviceModel")),
                            os=safe_label(r.get("deviceOs"),24),
                            version=safe_label(r.get("osVersion"),20),
                            app=safe_label(r.get("userAgent"),48),
                            first=timestamp(r.get("firstSeen")),
                            last=timestamp(r.get("lastSeen"))))
    devices.sort(key=lambda d: (d["blocked"], -(d["last"] or 0), d["id"]))
    return devices


async def json_reply(client, method, url, token):
    async with client.stream(method, url, headers={"Authorization":"Bearer "+token,
                                                   "Accept":"application/json"}) as response:
        if response.status_code != 200:
            raise ValueError("Panel request unavailable")
        raw = bytearray()
        async for part in response.aiter_bytes():
            raw.extend(part)
            if len(raw) > MAX_BYTES:
                raise ValueError("Oversized panel response")
    return json.loads(raw)


async def read_registry(client, data):
    email, uid, subid, url, token = data
    path = "/panel/api/clients/"
    name = quote(email, safe="")
    if name in (".", ".."):
        raise ValueError("Reserved client identity")
    limit = verified_limit(await json_reply(client, "GET", url+path+"get/"+name, token),
                           email, uid, subid)
    # POST is the read-only list route in the v3.12.0 controller.
    devices = parse_devices(await json_reply(client, "POST", url+path+"hwids/"+name, token))
    # Re-check identity and limit after the list read; don't publish stale
    # device data after a concurrent rename or client replacement.
    if verified_limit(await json_reply(client,"GET",url+path+"get/"+name,token),
                      email,uid,subid) != limit:
        raise ValueError("Device policy changed")
    return limit, devices


async def registry(path, subscription_id, owner):
    import httpx

    async def fetch():
        async with _LIMIT:
            data = await asyncio.to_thread(target, path, subscription_id, owner)
            if data is None:
                return None
            async with httpx.AsyncClient(timeout=4,verify=True,follow_redirects=False,trust_env=False) as client:
                result = await read_registry(client, data)
            if await asyncio.to_thread(target,path,subscription_id,owner) != data:
                return None
            return result
    try:
        return await asyncio.wait_for(fetch(), timeout=8)
    except Exception:
        return None


def summary(data):
    if data is None:
        return "Не удалось получить данные"
    limit, devices = data
    used = sum(not d["blocked"] for d in devices)
    return f"{used} из {limit}" if limit else f"{used} · без ограничения"


def app_label(value):
    """Keep the app name and version; discard build and platform internals."""
    raw=safe_label(value)
    match=re.match(r"^(Happ|Incy|v2rayNG|v2rayTun|Hiddify|Shadowrocket|Streisand)(?:/([0-9]+(?:\.[0-9]+){0,3}))?(?:[ /]|$)",raw,re.I)
    if match:
        name=next(x for x in ("Happ","Incy","v2rayNG","v2rayTun","Hiddify","Shadowrocket","Streisand")
                  if x.casefold()==match[1].casefold())
        return name+(" "+match[2] if match[2] else "")
    return safe_label(raw.split("/",1)[0].split(" ",1)[0],20) or "Приложение"


def device_label(device):
    return device["model"] or device["os"] or "Устройство"


def device_button(device, number):
    return f"Освободить {number}: {device_label(device)[:22]} · {app_label(device['app']).split(chr(32),1)[0][:18]}"


def date_label(value):
    if value is None:
        return "неизвестно"
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(value/1000,timezone.utc).astimezone(
        ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M")


def screen(data, page=0):
    if data is None:
        return ("📱 <b>Мои устройства</b>\n\n"
                "Не удалось загрузить список. Попробуйте ещё раз позже.",0,0)
    limit, devices = data
    pages = max(1, (len(devices)+7)//8)
    page = max(0,min(page,pages-1))
    lines = ["📱 <b>Мои устройства</b>", "",
             "Занято мест: <b>"+escape(summary(data))+"</b>"]
    if limit:
        lines.append("Свободно: "+str(max(0,limit-sum(not d["blocked"] for d in devices))))
    lines.append("")
    if not devices:
        lines.append("Пока нет устройств. Добавьте подписку в VPN-приложение.")
    for number,d in enumerate(devices[page*8:page*8+8],start=page*8+1):
        app=app_label(d["app"]).split(" ",1)[0]
        lines.append(("🚫 " if d["blocked"] else "")+f"{number}. <b>"+escape(device_label(d))+"</b>")
        lines.append("Приложение: "+escape(app))
        lines.append("Добавлено: "+date_label(d["first"])+" МСК")
        lines.append("")
    if limit:
        lines.append(f"По этому ключу доступно до {limit} устройств. Используйте одно VPN-приложение на каждом устройстве: каждое приложение занимает отдельное место.")
        lines.append("Чтобы заменить устройство, сначала удалите подписку из приложения на старом устройстве, затем освободите место здесь.")
    else:
        lines.append("По этому ключу нет ограничения на количество устройств.")
    if pages > 1:
        lines.append(f"Страница {page+1} из {pages}")
    return "\n".join(lines), page, pages


def active_target(path, sid, owner):
    """For mutations: require an active local entitlement, not just ownership."""
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        row=db.execute("SELECT is_active FROM subscriptions WHERE id=? AND telegram_id=?",(sid,owner)).fetchone()
        if not row or row[0]!=1:
            return None
        from expired_key_restore import blocks_membership_sync
        from admin_key_edit import blocked as edit_blocked
        from refund_access import blocks_removal
        if blocks_membership_sync(db,sid) or edit_blocked(db,sid) or blocks_removal(db,sid):
            return None
    return target(path,sid,owner)


def selected_device(data, did, stamp):
    if data is None or not data[0] or type(did) is not int or did<=0:
        return None
    if not isinstance(stamp,str) or not re.fullmatch(r"[0-9a-f]{16}",stamp):
        return None
    return next((d for d in data[1] if d["id"]==did and not d["blocked"]
                 and d["stamp"] and hmac.compare_digest(d["stamp"],stamp)),None)


async def remove_once(client, path, sid, owner, identity, did, stamp):
    """At most one DELETE; independent readback even after a lost response."""
    before=await read_registry(client,identity)
    if not selected_device(before,did,stamp):
        return "stale"
    if await asyncio.to_thread(active_target,path,sid,owner)!=identity:
        return "stale"
    email, uid, subid, url, token=identity
    endpoint=url+"/panel/api/clients/hwids/"+quote(email,safe="")+"/"+str(did)
    try:
        await json_reply(client,"DELETE",endpoint,token)
    except Exception:
        # A failed acknowledgement is not proof of failure. Never replay here.
        pass
    try:
        after=await read_registry(client,identity)
        if await asyncio.to_thread(active_target,path,sid,owner)!=identity:
            return "unknown"
        if after[0]!=before[0]:
            return "unknown"
        if not any(d["id"]==did for d in after[1]):
            return "removed"
    except Exception:
        pass
    return "unknown"


def _remove(path,sid,owner,did,stamp):
    """Share the existing per-subscription lock with renewal/removal/edit.

    The thread owns the lock until verification finishes, even if a Telegram
    callback is cancelled. Only the exact registered device is eligible.
    """
    import httpx
    from subscription_renewal import renewal_lock
    async def perform(identity):
        async with httpx.AsyncClient(timeout=4,verify=True,follow_redirects=False,trust_env=False) as client:
            return await remove_once(client,path,sid,owner,identity,did,stamp)
    try:
        with renewal_lock(path,sid):
            identity=active_target(path,sid,owner)
            if identity is None:
                return "stale"
            return asyncio.run(perform(identity))
    except Exception:
        return "unknown"


async def remove(path,sid,owner,did,stamp):
    if (type(sid) is not int or sid<=0 or type(owner) is not int or owner<=0
            or type(did) is not int or not 0<did<2**63 or not isinstance(stamp,str)
            or not re.fullmatch(r"[0-9a-f]{16}",stamp)):
        return "stale"
    async with _LIMIT:
        return await asyncio.to_thread(_remove,path,sid,owner,did,stamp)
