"""Explicit per-server issuance membership policy. Native panel visibility is separate."""
import json
import os
import re
import sqlite3
from pathlib import Path
from contextlib import closing

GROUP_MARKER = re.compile(r'--([0-9]+)(?=--|$)')
VALID_MODES = ('group', 'manual', 'all')


class InboundPolicyError(ValueError):
    pass


class NoVisibleRoutes(InboundPolicyError):
    """A complete, valid catalog contains no public active routes."""


class RenewalDeferred(ValueError):
    """No VPN write has been attempted; safe to defer paid fulfillment."""


def ensure_schema(db_path):
    with closing(sqlite3.connect(str(db_path), timeout=15)) as con, con:
        con.execute('''
            CREATE TABLE IF NOT EXISTS server_inbound_policies (
                server_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL CHECK(mode IN ('group','manual','all')),
                group_number INTEGER,
                inbound_ids TEXT NOT NULL DEFAULT '[]',
                minimum_count INTEGER NOT NULL DEFAULT 1
                    CHECK(minimum_count BETWEEN 1 AND 50),
                allow_all INTEGER NOT NULL DEFAULT 0 CHECK(allow_all IN (0,1)),
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(server_id) REFERENCES servers(id) ON DELETE CASCADE
            )''')


def get_policy(db_path, server_id):
    with closing(sqlite3.connect(f'file:{Path(db_path).resolve()}?mode=ro', uri=True)) as con:
        try:
            record = con.execute('''
                SELECT mode, group_number, inbound_ids, minimum_count, allow_all
                FROM server_inbound_policies WHERE server_id=?''', (int(server_id),)
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc).lower():
                return None
            raise
    if not record:
        return None
    mode, group_number, serialized, minimum_count, allow_all = record
    try:
        ids = json.loads(serialized)
    except (ValueError, TypeError) as exc:
        raise InboundPolicyError('Некорректная конфигурация inbound') from exc
    return {
        'mode': mode, 'group_number': group_number,
        'inbound_ids': ids, 'minimum_count': minimum_count,
        'allow_all': bool(allow_all),
    }


def _id(value):
    if isinstance(value, bool):
        raise InboundPolicyError('Некорректный ID inbound')
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise InboundPolicyError('Некорректный ID inbound') from exc
    if result <= 0 or str(result) != str(value):
        raise InboundPolicyError('Некорректный ID inbound')
    return result


def validate_policy(policy):
    if not isinstance(policy, dict) or policy.get('mode') not in VALID_MODES:
        raise InboundPolicyError('Режим выбора inbound не задан')
    mode = policy['mode']
    try:
        minimum = int(policy.get('minimum_count', 1))
    except (ValueError, TypeError) as exc:
        raise InboundPolicyError('Некорректное минимальное количество inbound') from exc
    if minimum < 1 or minimum > 50:
        raise InboundPolicyError('Минимальное количество должно быть от 1 до 50')
    group = policy.get('group_number')
    ids = policy.get('inbound_ids', [])
    if not isinstance(ids, list):
        raise InboundPolicyError('Неверный список выбранных inbound')
    ids = [_id(i) for i in ids]
    if len(ids) != len(set(ids)):
        raise InboundPolicyError('Повторяющиеся inbound ID')
    if mode == 'group':
        try:
            group = int(group)
        except (ValueError, TypeError) as exc:
            raise InboundPolicyError('Номер группы не задан') from exc
        if group < 1 or group > 9999:
            raise InboundPolicyError('Номер группы: 1–9999')
    if mode == 'manual' and (not ids or len(ids) < minimum):
        raise InboundPolicyError('Выберите необходимое количество inbound')
    if mode == 'all' and policy.get('allow_all') is not True:
        raise InboundPolicyError('Режим «все» требует явного подтверждения')
    return {
        'mode': mode,
        'group_number': group if mode == 'group' else None,
        'inbound_ids': ids if mode == 'manual' else [],
        'minimum_count': minimum,
        'allow_all': mode == 'all' and policy.get('allow_all') is True,
    }


def select_matching_inbounds(policy, inbounds, *, include_disabled=False):
    """Policy-matching inbound IDs, independent of new-sales minimum.

    --! at the START of the inbound's 3x-ui remark excludes it from every
    mode (including explicit manual/all). When include_disabled=True this
    returns administratively eligible IDs even if temporarily disabled.
    Neither mode changes memberships; only VLESS is presently provisionable.
    """
    p = validate_policy(policy)
    if not isinstance(inbounds, list):
        raise InboundPolicyError('Панель не вернула список inbound')
    seen = set()
    selected = []
    for inbound in inbounds:
        if not isinstance(inbound, dict):
            raise InboundPolicyError('Некорректный inbound в ответе панели')
        iid = _id(inbound.get('id'))
        if iid in seen:
            raise InboundPolicyError('Повторяющиеся ID в ответе 3x-ui')
        seen.add(iid)
        enabled = inbound.get('enable')
        if enabled is not True and enabled is not False:
            raise InboundPolicyError('Некорректное состояние inbound')
        remark = inbound.get('remark')
        if remark is None:
            remark = ''
        if not isinstance(remark, str):
            raise InboundPolicyError('Некорректный Remark inbound')
        if remark.startswith('--!'):
            continue
        if not include_disabled and enabled is not True:
            continue
        if p['mode'] == 'manual':
            eligible = iid in set(p['inbound_ids'])
        elif p['mode'] == 'all':
            eligible = True
        else:
            tag = inbound.get('tag') or ''
            eligible = (isinstance(tag, str) and
                        str(p['group_number']) in GROUP_MARKER.findall(tag))
        if eligible:
            selected.append(iid)
    return selected


def select_inbounds(policy, inbounds):
    """Strict ACTIVE selection for new subscriptions; enforce sales minimum."""
    p = validate_policy(policy)
    selected = select_matching_inbounds(p, inbounds, include_disabled=False)
    if p['mode'] == 'manual':
        eligible = select_matching_inbounds(p, inbounds, include_disabled=True)
        if set(eligible) != set(p['inbound_ids']):
            raise InboundPolicyError('Часть выбранных inbound отсутствует или исключена')
    if len(selected) < p['minimum_count']:
        raise InboundPolicyError('Недостаточно доступных inbound по выбранному правилу')
    rows = [r for r in inbounds if _id(r['id']) in selected]
    if any(r.get('protocol', 'vless') != 'vless' for r in rows):
        raise InboundPolicyError('Выдача поддерживает только VLESS')
    # Older panels have no visibility field. If present, require complete
    # boolean evidence and at least one visible active route for a new key.
    if any('excludeFromSub' in r for r in rows):
        if any(type(r.get('excludeFromSub')) is not bool for r in rows):
            raise InboundPolicyError('Видимость подключений не подтверждена')
        if all(r['excludeFromSub'] for r in rows):
            raise InboundPolicyError('Нет видимых подключений для новой подписки')
    return selected


def save_policy(db_path, server_id, policy):
    p = validate_policy(policy)
    ensure_schema(db_path)
    with closing(sqlite3.connect(str(db_path), timeout=15)) as con, con:
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('BEGIN IMMEDIATE')
        found = con.execute('SELECT 1 FROM servers WHERE id=?', (int(server_id),)).fetchone()
        if not found:
            raise InboundPolicyError('Сервер не найден')
        con.execute('''
            INSERT INTO server_inbound_policies
              (server_id, mode, group_number, inbound_ids, minimum_count, allow_all)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(server_id) DO UPDATE SET
              mode=excluded.mode, group_number=excluded.group_number,
              inbound_ids=excluded.inbound_ids, minimum_count=excluded.minimum_count,
              allow_all=excluded.allow_all, updated_at=CURRENT_TIMESTAMP''',
            (int(server_id), p['mode'], p['group_number'],
             json.dumps(p['inbound_ids']), p['minimum_count'], int(p['allow_all'])))
    return p


def dynamic_enabled():
    # V27 TEST uses the isolated deployment automatically. An explicit override
    # remains available for rollback; production requires separate acceptance.
    flag=os.environ.get("VPN4US_DYNAMIC_INBOUNDS_ACTIVATED")
    if flag is not None:
        return flag=="1"
    from runtime_config import DATA_DIR
    return (DATA_DIR.resolve()==Path("/var/lib/vpn4us-test/data")
            and os.environ.get("VPN4US_PAYMENT_MODE")=="test")


def dynamic_routes(inbounds):
    """Full native panel inventory; no dependence on tags or saved ID lists."""
    if not isinstance(inbounds, list):
        raise InboundPolicyError("Список inbound не подтверждён")
    seen=set()
    selected=[]
    for row in inbounds:
        if not isinstance(row, dict):
            raise InboundPolicyError("Некорректный inbound")
        iid=_id(row.get("id"))
        if iid in seen or type(row.get("enable")) is not bool:
            raise InboundPolicyError("Состояние inbound не подтверждено")
        seen.add(iid)
        if not isinstance(row.get("protocol"),str):
            raise InboundPolicyError("Протокол inbound не подтверждён")
        if row["protocol"] != "vless":
            continue
        if type(row.get("excludeFromSub")) is not bool:
            raise InboundPolicyError("Видимость inbound не подтверждена")
        if row["enable"] and not row["excludeFromSub"]:
            selected.append(iid)
    return sorted(selected)


def select_for_server(db_path, server_id, current_inbounds):
    if dynamic_enabled():
        selected=dynamic_routes(current_inbounds)
        if not selected:
            raise NoVisibleRoutes("Нет активных видимых VLESS подключений")
        return selected
    policy = get_policy(db_path, server_id)
    return select_inbounds(policy, current_inbounds)


def select_for_restore(db_path, server_id, current_inbounds, historical_ids):
    """Retain the original membership, not the current set for new purchases.

    For legacy rules preserve the previous strict behavior. For explicit IDs,
    adding a new route to sales must not silently add it to an archived key.
    Disabled/missing originals still require manual review until the panel's
    disabled-inbound reattachment behavior has been verified.
    """
    if dynamic_enabled():
        # Snapshot validation concerns the original identity, not visibility.
        dynamic_routes(current_inbounds)
        wanted=[_id(i) for i in historical_ids]
        if not wanted or len(wanted)!=len(set(wanted)):
            raise InboundPolicyError("Исходные привязки не подтверждены")
        rows={_id(r["id"]):r for r in current_inbounds}
        if any(i not in rows or rows[i]["protocol"]!="vless" for i in wanted):
            raise InboundPolicyError("Исходная привязка отсутствует или изменилась")
        return sorted(wanted)
    policy = get_policy(db_path, server_id)
    if not policy or policy["mode"] != "manual":
        return select_inbounds(policy, current_inbounds)
    wanted = [_id(i) for i in historical_ids]
    if not wanted or len(wanted) != len(set(wanted)):
        raise InboundPolicyError("Исходные привязки не подтверждены")
    eligible = set(select_matching_inbounds(policy, current_inbounds, include_disabled=False))
    if not set(wanted) <= eligible:
        raise InboundPolicyError("Исходное подключение отключено или не разрешено")
    # Use the original IDs and minimum=1, not the sales minimum or newly
    # authorized routes. This only validates; it does not change policy.
    return select_inbounds({"mode":"manual","inbound_ids":wanted,"minimum_count":1},
                           current_inbounds)
