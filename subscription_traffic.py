"""Read the current quota counter for a verified client on its assigned 3x-ui panel.

No panel writes, database updates, network-node fanout, or fallback to another
client. Unknown and zero are different states.
"""
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlsplit

from dashboard_metrics import token_clear

MAX_BYTES = 1024 * 1024
MAX_COUNTER = (1 << 63) - 1
_LIMIT = asyncio.Semaphore(8)


def lab_http_allowed(path, url):
    return (os.environ.get("VPN4US_PAYMENT_MODE") == "test"
            and Path(path).resolve() == Path("/var/lib/vpn4us-test/data/data.db")
            and url.rstrip("/") == "http://127.0.0.1:18253/vpn4us-lab")


def identity_row(db, subscription_id, owner):
    """Read-only authority: a unique managed DB subscription."""
    from admin_key_removal import blocked
    if blocked(db, subscription_id):
        return None
    row = db.execute("""
        SELECT s.xui_email,s.xui_client_uid,s.xui_subid,v.url,v.api_token
        FROM subscriptions s JOIN servers v ON v.id=s.server_id
        JOIN users u ON u.telegram_id=s.telegram_id
        WHERE s.id=? AND s.telegram_id=? AND s.managed_by_vpn4us=1
          AND v.is_active=1 AND COALESCE(u.is_blocked,0)=0
    """, (subscription_id, owner)).fetchone()
    if not row or not all(isinstance(v,str) and v for v in row):
        return None
    if db.execute("""SELECT 1 FROM subscriptions WHERE id<>? AND
        (lower(xui_email)=lower(?) OR lower(xui_client_uid)=lower(?) OR xui_subid=?)
        LIMIT 1""",(subscription_id,*row[:3])).fetchone():
        return None
    return tuple(row)


def target(path, subscription_id, owner):
    if type(subscription_id) is not int or subscription_id <= 0 or type(owner) is not int or owner <= 0:
        return None
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = identity_row(db, subscription_id, owner)
        if not row:
            return None
        key = db.execute("SELECT value FROM settings WHERE key='encryption_key'").fetchone()
    email, uid, subid, url, token = row
    if not all(isinstance(v, str) and v for v in (email, uid, subid, url, token)):
        return None
    parsed = urlsplit(url)
    lab = lab_http_allowed(path, url)
    if ((parsed.scheme != "https" and not lab) or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        return None
    return (email, uid, subid, url.rstrip("/"), token_clear(token, key[0] if key else None))


def verified_usage(reply, email, uid, subid):
    if not isinstance(reply, dict) or reply.get("success") is not True:
        return None
    payload = reply.get("obj")
    if not isinstance(payload, dict):
        return None
    client = payload.get("client")
    if (not isinstance(client, dict) or client.get("email") != email
            or uid not in (client.get("uuid"), client.get("id")) or client.get("subId") != subid):
        return None
    used = payload.get("usedTraffic")
    if type(used) is not int or not 0 <= used <= MAX_COUNTER:
        return None
    return used


async def read_usage(client, data):
    email, uid, subid, url, token = data
    async with client.stream("GET", url + "/panel/api/clients/get/" + quote(email, safe=""),
                             headers={"Authorization": "Bearer " + token, "Accept": "application/json"}) as response:
        if response.status_code != 200:
            return None
        raw = bytearray()
        async for part in response.aiter_bytes():
            raw.extend(part)
            if len(raw) > MAX_BYTES:
                return None
    return verified_usage(json.loads(raw), email, uid, subid)


async def usage(path, subscription_id, owner):
    import httpx

    async def fetch():
        async with _LIMIT:
            data = await asyncio.to_thread(target, path, subscription_id, owner)
            if data is None:
                return None
            async with httpx.AsyncClient(timeout=4, verify=True, follow_redirects=False, trust_env=False) as client:
                return await read_usage(client, data)
    try:
        return await asyncio.wait_for(fetch(), timeout=6)
    except Exception:
        # Never log client names, subscription credentials, response bodies or tokens.
        return None


def usage_label(value):
    from admin_number_format import display_number
    if value is None:
        return "Не удалось получить данные"
    if 0 < value < 1024**3 / 100:
        return "менее 0,01 ГБ"
    from decimal import Decimal
    return display_number(Decimal(value) / Decimal(1024**3), 2) + " ГБ"
