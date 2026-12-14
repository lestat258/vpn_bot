"""Read-only subscription device registry via the assigned 3x-ui 3.12.0 panel.

HWID identifies subscription fetches, not live Xray connections. Do not expose
raw HWIDs, tokens, credentials or other subscribers' device records.
"""
import asyncio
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
        devices.append(dict(id=did, blocked=blocked,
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
    return f"{used} из {limit}" if limit else f"{used} · без HWID-лимита"


def date_label(value):
    if value is None:
        return "неизвестно"
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(value/1000,timezone.utc).astimezone(
        ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M")


def screen(data, page=0):
    if data is None:
        return ("📱 <b>Мои устройства</b>\n\n"
                "Не удалось получить данные из панели. Попробуйте обновить список позже.",0,0)
    limit, devices = data
    pages = max(1, (len(devices)+7)//8)
    page = max(0,min(page,pages-1))
    lines = ["📱 <b>Мои устройства</b>", "",
             "Зарегистрировано: <b>"+escape(summary(data))+"</b>"]
    if limit:
        lines.append("Свободно: "+str(max(0,limit-sum(not d["blocked"] for d in devices))))
    lines.append("")
    if not devices:
        lines.append("Пока нет зарегистрированных устройств. Обновите подписку в приложении с включённым HWID.")
    for d in devices[page*8:page*8+8]:
        model = d["model"] or d["os"] or "Неизвестное устройство"
        details = " ".join(v for v in (d["os"],d["version"]) if v)
        lines.append(("🚫 " if d["blocked"] else "• ")+"<b>"+escape(model)+"</b>")
        if details:
            lines.append("  "+escape(details))
        if d["app"]:
            lines.append("  "+escape(d["app"]))
        lines.append("  Обновление подписки: "+date_label(d["last"])+" МСК")
        lines.append("")
    lines.append("В списке — устройства, передавшие HWID при обновлении подписки; это не список подключений онлайн.")
    if pages > 1:
        lines.append(f"Страница {page+1} из {pages}")
    return "\n".join(lines), page, pages
