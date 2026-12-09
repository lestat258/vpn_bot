"""One guarded 3X-UI subscription-visibility service for both admin interfaces.

Visibility is read from the panel, never persisted as a second configuration.
Visibility is independent of ownership and issuance policy. The latter is
read only to protect the last route for new keys. No membership writes.
"""
from contextlib import closing, contextmanager
import fcntl
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sqlite3

from inbound_policy import dynamic_enabled, get_policy, select_matching_inbounds
from services.xui_client import XUIClient
from panel_transport import inbound_snapshot


class VisibilityError(ValueError):
    pass


FIELDS = (
    "up", "down", "total", "remark", "enable", "expiryTime",
    "trafficReset", "trafficResetDay", "preserveClientTraffic",
    "lastTrafficResetTime", "listen", "port", "protocol", "settings",
    "streamSettings", "sniffing", "tag", "nodeId", "shareAddrStrategy",
    "shareAddr", "subSortIndex", "excludeFromSub", "disableFlow",
)
REQUIRED = set(FIELDS) - {
    "nodeId", "preserveClientTraffic",
}
VOLATILE = {"up", "down", "lastTrafficResetTime"}
# Protocols used by VPN4US; other protocols require separate API validation.
SUPPORTED = {"vless", "trojan", "hysteria", "hysteria2"}


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _subscription_ids(row):
    """Native subscription identifiers, not bot ownership or protocol credentials."""
    try:
        clients = _json(row["settings"])["clients"]
        if not isinstance(clients, list):
            raise ValueError()
        result = set()
        for client in clients:
            if not isinstance(client, dict) or type(client.get("enable")) is not bool:
                raise ValueError()
            if not client["enable"]:
                continue
            subid = client.get("subId")
            if not isinstance(subid, str):
                raise ValueError()
            if subid:  # A client without a subscription has no link to lose.
                result.add(subid)
        return result
    except (ValueError, KeyError, TypeError) as exc:
        raise VisibilityError("Состав подписок inbound не подтверждён") from exc


def _index(rows):
    if not isinstance(rows, list) or not rows:
        raise VisibilityError("Панель не вернула список inbound")
    result = {}
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("id")) is not int
                or row["id"] <= 0 or row["id"] in result
                or type(row.get("enable")) is not bool
                or not isinstance(row.get("protocol"), str)
                or type(row.get("excludeFromSub")) is not bool):
            raise VisibilityError("Состояние inbound не подтверждено")
        result[row["id"]] = row
    return result


def _server(path, server_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT id,name,url,api_token FROM servers WHERE id=?",
                         (server_id,)).fetchone()
    if not row:
        raise VisibilityError("Сервер не найден")
    return dict(zip(("id", "name", "url", "api_token"), row))


def _eligible(policy, rows, dynamic):
    if dynamic:
        return {r["id"] for r in rows if r["protocol"] == "vless"}
    if not policy:
        return set()
    selected = set(select_matching_inbounds(policy, rows, include_disabled=True))
    return {r["id"] for r in rows if r["id"] in selected and r["protocol"] == "vless"}


def _reason(iid, rows, eligible, hidden, subids):
    target = rows[iid]
    if target["protocol"] not in SUPPORTED:
        return "Изменение видимости этого протокола не проверено"
    # Showing a route or changing an already disabled listener cannot remove
    # a currently available subscription link. Ownership is irrelevant here.
    if not hidden or not target["enable"]:
        return ""
    alternatives = [r for other, r in rows.items()
        if other != iid and r["enable"] and not r["excludeFromSub"]
        and r["protocol"] in SUPPORTED]
    if not alternatives:
        return "Нельзя скрыть последний доступный маршрут"
    if iid in eligible and not any(r["id"] in eligible for r in alternatives):
        return "Нельзя скрыть последний маршрут для выдачи ключей"
    try:
        required = subids(iid)
        if required:
            # Require the same protocol as a conservative compatibility guard.
            # An alternative using a different protocol may not work in a client's app.
            available = {subid for r in alternatives
                if r["protocol"] == target["protocol"] for subid in subids(r["id"])}
            if not required <= available:
                return "Не у всех клиентов есть другое видимое подключение того же протокола"
    except VisibilityError as exc:
        return str(exc)
    return ""


def _subid_lookup(rows):
    # One parse per inbound per fresh panel snapshot (never cache across requests).
    return lru_cache(maxsize=None)(lambda iid: _subscription_ids(rows[iid]))


def _confirmation(row, dynamic):
    note = "Изменение применяется ко всем клиентам inbound. Ключи не удаляются, inbound не отключается."
    if dynamic and row["protocol"] == "vless":
        note += (" Показанный активный VLESS участвует в выдаче. Подтверждённые действующие ключи добавляются при очередной автоматической синхронизации, если она включена."
                 if row["excludeFromSub"] else
                 " Скрытый VLESS исключается из динамической выдачи; существующие привязки не удаляются.")
    return note


def _read(api):
    response = api._request("GET", "/panel/api/inbounds/list", retries=1)
    return _index(inbound_snapshot(response, require_success=True))


def _detail(api, iid):
    response = api._request("GET", f"/panel/api/inbounds/get/{iid}", retries=1)
    if not isinstance(response, dict) or response.get("success") is not True:
        raise VisibilityError("Конфигурация inbound недоступна")
    row = response.get("obj")
    if not isinstance(row, dict) or row.get("id") != iid or not REQUIRED <= row.keys():
        raise VisibilityError("API не вернул полную конфигурацию inbound")
    _index([row])
    # Never send a partial update to the general inbound endpoint.
    return row


def _config(row, *, ignore_visibility=False):
    data = {}
    for k in FIELDS:
        if k in VOLATILE or (ignore_visibility and k == "excludeFromSub"):
            continue
        if k in row:
            data[k] = _json(row[k]) if k in ("settings", "streamSettings", "sniffing") and row[k] else row[k]
    return data


def _revision(rows, eligible, policy, dynamic):
    return _digest([
        policy, dynamic, sorted(eligible),
        [(iid, {k: r[k] for k in FIELDS if k in r and k not in VOLATILE})
         for iid, r in sorted(rows.items())],
    ])[:24]


@contextmanager
def _lock(path):
    # Shared across Telegram and web processes; does not lock external 3X-UI editors.
    with (Path(path).resolve().parent / ".inbound-visibility.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _view(path, server_id, api):
    rows = _read(api)
    dynamic = dynamic_enabled()
    policy = None if dynamic else get_policy(path, server_id)
    eligible = _eligible(policy, list(rows.values()), dynamic)
    return rows, eligible, _revision(rows, eligible, policy, dynamic), dynamic


def client_count(row):
    """Only an aggregate; malformed inventories never look like empty ones."""
    try:
        clients=_json(row["settings"])["clients"]
        if not isinstance(clients,list) or any(not isinstance(c,dict) for c in clients):
            return None
        return len(clients)
    except (KeyError,TypeError,ValueError):
        return None


def inventory(path, server_id, *, api_factory=XUIClient):
    server = _server(path, server_id)
    api = api_factory(url=server["url"], api_token=server["api_token"])
    try:
        rows, eligible, revision, dynamic = _view(path, server_id, api)
        subids = _subid_lookup(rows)
        result = []
        for iid, row in sorted(rows.items()):
            hidden = row["excludeFromSub"]
            result.append(dict(id=iid, remark=str(row.get("remark") or ""),
                protocol=str(row.get("protocol") or ""), tag=str(row.get("tag") or ""), port=row.get("port"),
                enabled=row["enable"], hidden=hidden, clients_total=client_count(row), eligible=iid in eligible and row["enable"] and not hidden,
                reason=_reason(iid, rows, eligible, not hidden, subids),
                confirmation=_confirmation(row, dynamic),
                selectable=row["protocol"] == "vless"))
        return {"server_id":server_id, "name":server["name"],
                "revision":revision, "inbounds":result,
                "dynamic":dynamic}
    finally:
        api.session.close()


def change_visibility(path, server_id, iid, hidden, expected_revision, *, api_factory=XUIClient):
    """Single write, fresh verification, no automatic retry or rollback."""
    if type(hidden) is not bool or type(iid) is not int or not isinstance(expected_revision, str):
        raise VisibilityError("Некорректное действие")
    with _lock(path):
        server = _server(path, server_id)
        api = api_factory(url=server["url"], api_token=server["api_token"])
        try:
            rows, eligible, revision, dynamic = _view(path, server_id, api)
            if iid not in rows:
                raise VisibilityError("Inbound не найден")
            if revision != expected_revision:
                raise VisibilityError("Данные изменились. Обновите список")
            reason = _reason(iid, rows, eligible, hidden, _subid_lookup(rows))
            if reason:
                raise VisibilityError(reason)
            if rows[iid]["excludeFromSub"] is hidden:
                return
            current = _detail(api, iid)
            list_config = _config(rows[iid])
            detail_config = _config(current)
            if any(detail_config.get(k) != v for k,v in list_config.items()):
                raise VisibilityError("Конфигурация изменилась. Обновите список")
            payload = {k:current[k] for k in FIELDS if k in current}
            for field in ("settings", "streamSettings", "sniffing"):
                if isinstance(payload.get(field), (dict,list)):
                    payload[field] = json.dumps(payload[field])
            payload["excludeFromSub"] = hidden
            before = _config(current, ignore_visibility=True)
            try:
                api._request("POST", f"/panel/api/inbounds/update/{iid}", payload, retries=1)
            except Exception:
                # A transport exception is not evidence that the write failed.
                pass
            # Even a lost HTTP acknowledgment may mean the write succeeded.
            try:
                after = _detail(api, iid)
                if (after["excludeFromSub"] is not hidden
                        or _config(after, ignore_visibility=True) != before):
                    raise VisibilityError("Изменение не подтверждено. Нужна проверка панели")
            except Exception as exc:
                raise VisibilityError("Результат не подтверждён. Не повторяйте автоматически") from exc
        finally:
            api.session.close()
