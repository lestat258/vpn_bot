"""One guarded 3X-UI subscription-visibility service for both admin interfaces.

Visibility is read from the panel, never persisted as a second configuration.
The existing inbound policy determines which routes the bot may administer.
Neither hiding nor showing a route changes the issuance policy or memberships.
"""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3

from inbound_policy import get_policy, select_matching_inbounds, select_inbounds, save_policy, InboundPolicyError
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


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _client_id(client):
    identity = tuple(client.get(k) for k in ("email", "id", "subId"))
    if not all(isinstance(v, str) and v for v in identity):
        raise VisibilityError("Личность клиента не подтверждена")
    return identity


def _clients(row):
    try:
        clients = _json(row["settings"])["clients"]
        if not isinstance(clients, list):
            raise ValueError()
        result = {}
        for client in clients:
            if not isinstance(client, dict):
                raise ValueError()
            identity = _client_id(client)
            if identity in result or type(client.get("enable")) is not bool:
                raise ValueError()
            result[identity] = client
        return result
    except (ValueError, KeyError, TypeError) as exc:
        raise VisibilityError("Состав клиентов inbound не подтверждён") from exc


def _index(rows):
    if not isinstance(rows, list) or not rows:
        raise VisibilityError("Панель не вернула список inbound")
    result = {}
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("id")) is not int
                or row["id"] <= 0 or row["id"] in result
                or type(row.get("enable")) is not bool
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


def _known(path, server_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        records = db.execute("""
            SELECT s.xui_email,s.xui_client_uid,s.xui_subid,m.inbound_id
            FROM subscriptions s JOIN subscription_inbound_memberships m
              ON m.subscription_id=s.id AND m.server_id=s.server_id
            WHERE s.server_id=? AND s.managed_by_vpn4us=1
              AND (SELECT COUNT(*) FROM subscriptions t
                   WHERE t.xui_email=s.xui_email OR t.xui_client_uid=s.xui_client_uid
                      OR t.xui_subid=s.xui_subid)=1
        """, (server_id,)).fetchall()
    return {(tuple(r[:3]), r[3]) for r in records}


def _eligible(path, server_id, rows):
    policy = get_policy(path, server_id)
    # Legacy "all" does not establish a safe administrative allowlist.
    if not policy or policy["mode"] == "all":
        return set()
    return set(select_matching_inbounds(policy, rows, include_disabled=True))


def _reason(iid, rows, eligible, known, hidden):
    target = rows[iid]
    if iid not in eligible or target.get("protocol") != "vless":
        return "Не входит в разрешённый набор подключений"
    if not target["enable"]:
        return "Inbound отключён в панели"
    try:
        clients = _clients(target)
        if any((identity, iid) not in known for identity in clients):
            return "Есть клиенты вне подтверждённого управления ботом"
        if hidden:
            alternatives = [r for other, r in rows.items()
                if other != iid and other in eligible and r["enable"]
                and not r["excludeFromSub"] and r.get("protocol") == "vless"]
            if not alternatives:
                return "Нельзя скрыть последний доступный маршрут"
            available = {identity for r in alternatives for identity, client
                         in _clients(r).items() if client["enable"]}
            if any(identity not in available for identity in clients):
                return "Не у всех клиентов есть другое видимое подключение"
    except VisibilityError as exc:
        return str(exc)
    return ""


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


def _revision(rows, eligible, known, policy, tracked):
    return _digest([
        policy, sorted(tracked), sorted(eligible),
        sorted((list(identity), iid) for identity, iid in known),
        [(iid, r["enable"], r["excludeFromSub"], r.get("protocol"), r.get("tag"),
          r.get("remark"), r.get("port"), r.get("settings")) for iid,r in sorted(rows.items())],
    ])[:24]


@contextmanager
def _lock(path):
    # Shared across Telegram and web processes; does not lock external 3X-UI editors.
    with (Path(path).resolve().parent / ".inbound-visibility.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _view(path, server_id, api):
    rows = _read(api)
    eligible = _eligible(path, server_id, list(rows.values()))
    known = _known(path, server_id)
    policy = get_policy(path, server_id)
    tracked = _tracked(path, server_id)
    revision = _revision(rows, eligible, known, policy, tracked)
    return rows, eligible, known, revision, policy, tracked


def inventory(path, server_id, *, api_factory=XUIClient):
    server = _server(path, server_id)
    api = api_factory(url=server["url"], api_token=server["api_token"])
    try:
        rows, eligible, known, revision, policy, tracked = _view(path, server_id, api)
        result = []
        for iid, row in sorted(rows.items()):
            hidden = row["excludeFromSub"]
            result.append(dict(id=iid, remark=str(row.get("remark") or ""),
                protocol=str(row.get("protocol") or ""), tag=str(row.get("tag") or ""), port=row.get("port"),
                enabled=row["enable"], hidden=hidden, eligible=iid in eligible,
                reason=_reason(iid, rows, eligible, known, not hidden),
                selection_reason=_selection_reason(iid, rows, eligible, tracked)))
        return {"server_id":server_id, "name":server["name"],
                "revision":revision, "inbounds":result,
                "policy_mode":policy["mode"] if policy else None,
                "minimum":policy["minimum_count"] if policy else 1}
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
            rows, eligible, known, revision, policy, tracked = _view(path, server_id, api)
            if iid not in rows:
                raise VisibilityError("Inbound не найден")
            if revision != expected_revision:
                raise VisibilityError("Данные изменились. Обновите список")
            reason = _reason(iid, rows, eligible, known, hidden)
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


def _tracked(path, server_id):
    """All recorded memberships, even archived; do not silently orphan them."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return {r[0] for r in db.execute(
            "SELECT DISTINCT inbound_id FROM subscription_inbound_memberships WHERE server_id=?",
            (server_id,))}


def _selection_reason(iid, rows, eligible, tracked):
    row = rows[iid]
    if iid in eligible:
        if iid in tracked:
            return "Есть сохранённые привязки ключей"
        return ""
    if (row.get("protocol") != "vless" or row["excludeFromSub"]
            or str(row.get("remark") or "").startswith("--!")):
        return "Служебное, скрытое или неподдерживаемое подключение"
    return ""


def save_selection(path, server_id, selected_ids, expected_revision, *, api_factory=XUIClient):
    """Explicit confirmation converts legacy group to IDs without panel writes."""
    if (not isinstance(selected_ids, list) or not selected_ids
            or any(type(i) is not int or i <= 0 for i in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)):
        raise VisibilityError("Выберите допустимые подключения")
    wanted = set(selected_ids)
    with _lock(path):
        server = _server(path, server_id)
        api = api_factory(url=server["url"], api_token=server["api_token"])
        try:
            rows, eligible, known, revision, policy, tracked = _view(path, server_id, api)
            if revision != expected_revision:
                raise VisibilityError("Данные изменились. Обновите список")
            if not wanted <= rows.keys():
                raise VisibilityError("Выбранный inbound не найден")
            if not tracked <= wanted:
                raise VisibilityError("Нельзя исключить inbound с сохранёнными привязками")
            for iid in wanted:
                row = rows[iid]
                if row.get("protocol") != "vless" or str(row.get("remark") or "").startswith("--!"):
                    raise VisibilityError("Служебное или неподдерживаемое подключение")
                if iid not in eligible and row["excludeFromSub"]:
                    raise VisibilityError("Нельзя добавить скрытое подключение")
            new = {"mode":"manual","inbound_ids":sorted(wanted),
                   "minimum_count":policy["minimum_count"] if policy else 1}
            try:
                select_inbounds(new, list(rows.values()))
                return save_policy(path,server_id,new)
            except InboundPolicyError as exc:
                raise VisibilityError(str(exc)) from exc
        finally:
            api.session.close()
