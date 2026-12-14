"""Private-chat checkout. Test accounts only, provider polling, no inbound webhook."""
from base64 import b64encode
from copy import deepcopy
from uuid import uuid4
import re
import secrets
import time

from vpn4us_next.panels import https
from vpn4us_next.registry import grant, rotate, rights
from vpn4us_next.setup_profile import preview_new_setup, identifier
from vpn4us_next.vault import require, now


def telegram(d, method, **body):
    token = d["credentials"]["telegram.bot_token"]
    require(re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token))
    prefix = "/test/"
    if d.get("local_telegram") == "standard":
        require(d["backend"] == "xui-local" and d.get("local_bot") and
                d["profile"]["payments"]["provider"] == "disabled", "LOCAL_ONLY")
        prefix = "/"
    response = https("https://api.telegram.org", "/bot" + token + prefix + method, "", body)
    require(response["ok"] is True)
    return response["result"]


def provider(d, path, body=None, key=None):
    raw = d["profile"]["payments"]["shop_id"] + ":" + d["credentials"]["payments.yookassa_secret_key"]
    return https("https://api.yookassa.ru", "/v3/" + path,
                 "Basic " + b64encode(raw.encode()).decode(), body,
                 {"Idempotence-Key": key} if key else None)


def bot_enabled(d):
    return d["backend"] == "xui" or (d["backend"] == "xui-local" and "local_bot" in d)


def _candidate(data, username, token, network):
    d = deepcopy(data)
    require(d["backend"] == "xui-local" and d["phase"] == "active" and "local_bot" not in d)
    require(network in ("test", "standard"))
    require(re.fullmatch(r"[a-zA-Z0-9_]{2,29}bot", username, re.I))
    require(username.lower() not in ("vpn258_bot", "lestat258_bot"), "DEDICATED_TEST_BOT_REQUIRED")
    d["local_bot"] = username.lower()
    d["local_telegram"] = network
    d["credentials"]["telegram.bot_token"] = token
    return d


def _save_pair(v, d, admin_id, offset):
    require(type(admin_id) is int and 0 < admin_id < 2**52)
    d["profile"]["telegram"]["admin_id"] = admin_id
    check_accounts(d)
    d["revision"] += 1
    d["last_backup"] = 0
    d["offset"] = offset
    v.data = d
    v.commit()


def pair_local(v, admin_id, username, token):
    _save_pair(v, _candidate(v.data, username, token, "test"), admin_id, 0)


def _identity(d):
    bot = telegram(d, "getMe")
    require(bot["is_bot"] is True and str(bot["id"]) == d["credentials"]["telegram.bot_token"].split(":")[0])
    if d["backend"] == "xui-local":
        require(bot["username"].lower() == d["local_bot"], "WRONG_TEST_BOT")
    require(telegram(d, "getWebhookInfo")["url"] == "", "WEBHOOK_IN_USE")


def pair_private(vault, username, token, network, display=print):
    """Keep the vault unlocked while waiting. Acknowledge nothing before a match."""
    with vault.locked(False) as v:
        candidate = _candidate(v.data, username, token, network)
        instance = v.data["instance"]
    _identity(candidate)
    code = secrets.token_hex(16)
    deadline = time.monotonic() + 180
    display(f"Отправьте боту @{username} в личном чате в течение 3 минут:\n/start {code}")
    while time.monotonic() < deadline:
        updates = telegram(candidate, "getUpdates", limit=100, timeout=3)
        require(len(updates) < 100, "DEDICATED_BOT_QUEUE_FULL")
        for update in updates:
            msg = update.get("message", {})
            user = msg.get("from", {})
            chat = msg.get("chat", {})
            if (chat.get("type") != "private" or user.get("is_bot") is not False
                    or chat.get("id") != user.get("id") or "forward_origin" in msg
                    or msg.get("text") != "/start " + code):
                continue
            require(time.monotonic() < deadline, "PAIR_EXPIRED")
            with vault.locked() as v:
                require(v.data["instance"] == instance, "INSTANCE_CHANGED")
                d = _candidate(v.data, username, token, network)
                _save_pair(v, d, user["id"], update["update_id"] + 1)
            return
        if updates:
            time.sleep(2)
    raise ValueError("PAIR_EXPIRED")


def check_accounts(d):
    p = preview_new_setup(d["profile"])
    require(p.environment == "test" and p.tax_provider == "disabled")
    if not bot_enabled(d):
        return
    _identity(d)
    admin = telegram(d, "getChat", chat_id=p.admin_id)
    require(admin["type"] == "private" and admin["id"] == p.admin_id, "ADMIN_CHAT_UNVERIFIED")
    if p.payment_provider == "yookassa":
        info = provider(d, "me")
        require(str(info["account_id"]) == p.shop_id and info["test"] is True)


def amount(value):
    return {"currency": "RUB", "value": f"{value // 100}.{value % 100:02d}"}


def verify(d, ref, obj):
    order = d["orders"][ref]
    require(obj["test"] is True and obj["id"] == order["payment"]
            and obj["amount"] == amount(order["amount"])
            and str(obj["recipient"]["account_id"]) == d["profile"]["payments"]["shop_id"]
            and obj["metadata"] == {"order": ref, "instance": d["instance"]}
            and obj.get("refunded_amount", amount(0)) == amount(0), "PAYMENT_CONFLICT")
    return obj["status"] == "succeeded" and obj["paid"] is True


def settle(v, ref, obj, *, recovery=False):
    d = v.data
    order = d["orders"][ref]
    require(verify(d, ref, obj))
    sid, url = grant(v, "pay-" + identifier(order["payment"]), order["owner"],
                     order["tariff"], order["amount"], recovery=recovery)
    order.update(state="paid", sid=sid)
    v.commit()
    return url


def command(v, owner, text, update):
    d = v.data
    require(d["phase"] == "active" and bot_enabled(d))
    profile = preview_new_setup(d["profile"])
    if d["backend"] == "xui-local":
        require(owner == profile.admin_id, "ADMIN_ONLY")
    parts = text.split()
    if parts == ["/status"] and owner == profile.admin_id:
        pending = sum(op["state"] != "verified" for op in d["operations"].values())
        return (f"{profile.service_name} · TEST\nПодписок: {len(d['rows'])}\n"
                f"Операций на проверке: {pending}\nКопия (UTC, мс): {d['last_backup']}")
    if len(parts) == 2 and parts[0] == "/rotate":
        return rotate(v, parts[1], owner)
    if len(parts) == 2 and parts[0] == "/buy":
        t = next(t for t in profile.tariffs if t.tariff_id == parts[1])
        if not t.price_kopecks:
            return grant(v, f"free-{owner}-{t.tariff_id}", owner, t.tariff_id, 0)[1] or "Уже выдано"
        require(not any(o["owner"] == owner and o["state"] in ("creating", "waiting")
                        for o in d["orders"].values()))
        check_accounts(d)
        ref = uuid4().hex
        order = dict(owner=owner, tariff=t.tariff_id, amount=t.price_kopecks,
                     at=now(), state="creating", update=update)
        d["orders"][ref] = order
        v.commit()
        obj = provider(d, "payments", dict(amount=amount(t.price_kopecks), capture=True,
                       confirmation={"type": "redirect", "return_url": profile.admin_origin},
                       metadata={"order": ref, "instance": d["instance"]}), ref)
        order["payment"] = identifier(obj["id"])
        verify(d, ref, obj)
        url = obj["confirmation"]["confirmation_url"]
        require(url.startswith("https://yoomoney.ru/") or url.startswith("https://yookassa.ru/"))
        order["state"] = "waiting"
        v.commit()
        return url
    lines = [profile.service_name, "Тестовая среда"]
    if d["backend"] == "xui-local":
        lines.append("Локальная проверка. Ссылка доступна только на тестовом сервере.")
    lines.extend(f"/buy {t.tariff_id} — {t.name}, {amount(t.price_kopecks)['value']} ₽"
                 for t in profile.tariffs)
    lines.extend(f"Заменить ссылку: /rotate {sid}" for sid, row in d["rows"].items()
                 if row["owner"] == owner and rights(sid, row).effective(now()))
    return "\n".join(lines)


def next_updates(d, timeout=0):
    require(d["phase"] == "active" and bot_enabled(d))
    return telegram(d, "getUpdates", offset=d["offset"], limit=5, timeout=timeout)


def local_response(v, item):
    from vpn4us_next.local_menu import render
    d = v.data
    admin = d["profile"]["telegram"]["admin_id"]
    query = item.get("callback_query")
    if query:
        msg = query.get("message", {})
        sender = query.get("from", {})
        action = query.get("data", "")
    else:
        msg = item.get("message", {})
        sender = msg.get("from", {})
        text = msg.get("text", "").strip()
        action = {"/start": "home", "/status": "health", "/menu": "home", "/my": "mine"}.get(text)
        if action is None:
            return False
    if (sender.get("id") != admin or msg.get("chat", {}).get("type") != "private"
            or msg["chat"].get("id") != admin or sender.get("is_bot") is not False):
        return True
    if query:
        if str(msg.get("from", {}).get("id")) != d["credentials"]["telegram.bot_token"].split(":")[0]:
            return True
        try:
            telegram(d, "answerCallbackQuery", callback_query_id=query["id"])
        except (ValueError, OSError):
            pass
    try:
        body = render(v, admin, action)
    except (ValueError, KeyError, StopIteration):
        body = render(v, admin, "home")
    if query:
        if msg.get("text") == body["text"] and msg.get("reply_markup") == body["reply_markup"]:
            return True
        telegram(d, "editMessageText", chat_id=admin, message_id=msg["message_id"], **body)
    else:
        telegram(d, "sendMessage", chat_id=admin, **body)
    return True


def poll(v, updates=None):
    d = v.data
    require(d["phase"] == "active" and bot_enabled(d))
    for ref, order in d["orders"].items():
        if order["state"] != "waiting":
            continue
        obj = provider(d, "payments/" + identifier(order["payment"]))
        if verify(d, ref, obj):
            url = settle(v, ref, obj)
            if url:
                telegram(d, "sendMessage", chat_id=order["owner"], text=url,
                         link_preview_options={"is_disabled": True})
        elif obj["status"] == "canceled":
            order["state"] = "canceled"
            v.commit()
    for item in next_updates(d) if updates is None else updates:
        uid = item["update_id"]
        if uid < d["offset"]:
            continue
        d["offset"] = uid + 1
        v.commit()
        if d["backend"] == "xui-local" and local_response(v, item):
            continue
        msg = item.get("message", {})
        owner = msg.get("from", {}).get("id")
        if (type(owner) is not int or msg.get("chat", {}).get("type") != "private"
                or msg["chat"]["id"] != owner or not msg.get("text")):
            continue
        if d["backend"] == "xui-local" and owner != d["profile"]["telegram"]["admin_id"]:
            continue
        try:
            response = command(v, owner, msg["text"], uid)
        except (ValueError, KeyError, StopIteration):
            response = "Операция недоступна. /start"
        telegram(d, "sendMessage", chat_id=owner, text=response,
                 link_preview_options={"is_disabled": True})


def reconcile_order(v, ref, payment):
    """Recover a known checkout after a lost response. Never initiate another charge."""
    d = v.data
    require(d["backend"] == "xui" and d["phase"] in ("active", "recovery"))
    order = d["orders"][ref]
    require(order["state"] in ("creating", "waiting") and order.get("payment", payment) == payment)
    require(not any(k != ref and o.get("payment") == payment for k, o in d["orders"].items()))
    check_accounts(d)
    obj = provider(d, "payments/" + identifier(payment))
    candidate = dict(order, payment=payment)
    paid = verify(dict(d, orders={ref: candidate}), ref, obj)
    require(paid or obj["status"] in ("canceled", "pending", "waiting_for_capture"))
    order.update(payment=payment, state="canceled" if obj["status"] == "canceled" else "waiting")
    v.commit()
    if paid:
        # Keep recovery locked. Owner can explicitly rotate the undelivered URL.
        settle(v, ref, obj, recovery=d["phase"] == "recovery")
