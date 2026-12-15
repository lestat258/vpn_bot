"""
Сервис для работы с VPN (создание, продление, управление подписками)
"""
from runtime_config import DB_PATH
import fcntl
import logging
from contextlib import closing
from pathlib import Path
from urllib.parse import quote
import sqlite3
import asyncio
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, Tuple
import uuid

from xui_client import XUIClient
from server_manager import server_manager
from utils import generate_short_email

logger = logging.getLogger(__name__)

def _automatic_subscription_base(xui, panel_url):
    from urllib.parse import urlsplit, urlunsplit
    result = xui._request('POST', '/panel/api/setting/all')
    settings = (result.get('obj') or {}) if result and result.get('success') else {}
    parsed = urlsplit(panel_url)
    host = parsed.hostname
    if not host or parsed.scheme not in ('http', 'https'):
        raise ValueError("Некорректный адрес панели")
    if ':' in host:
        host = f'[{host}]'
    port = int(settings.get('subPort', 2096))
    if not 1 <= port <= 65535:
        raise ValueError("Некорректный порт подписки")
    # Panels configured without an explicit port can sit behind a reverse proxy.
    authority = f'{host}:{port}' if parsed.port is not None else host
    path = '/' + str(settings.get('subPath', '/pod/')).strip('/')
    return urlunsplit((parsed.scheme, authority, path.rstrip('/') + '/', '', ''))


def _save_verified_subscription(owner, tariff_id, server_id, email, uid, subid, link,
                                end, expiry_ms, inbound_ids, issue_id, issued_terms, *, issued_device_limit=None):
    from vpn_issue_journal import finalize_issue
    from subscription_expiry_evidence import record
    from manual_key_terms import record_terms
    end_text = end.isoformat() if end is not None else ""
    memberships = sorted(set(map(int, inbound_ids)))
    if not memberships or memberships[0] <= 0:
        raise ValueError("Invalid verified inbound IDs")
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        cursor = db.execute("""INSERT INTO subscriptions
            (telegram_id,tariff_id,server_id,xui_client_uid,xui_subid,xui_email,end_date,
             is_active,managed_by_vpn4us,sub_url) VALUES(?,?,?,?,?,?,?,1,1,?)""",
            (owner,tariff_id,server_id,uid,subid,email,end_text,link))
        sid = cursor.lastrowid
        db.executemany("""INSERT INTO subscription_inbound_memberships
            (subscription_id,server_id,inbound_id) VALUES(?,?,?)""",
            [(sid,server_id,inbound_id) for inbound_id in memberships])
        record_terms(db,sid,*issued_terms)
        if issued_device_limit is not None:
            from tariff_device_limits import validate
            db.execute("""CREATE TABLE IF NOT EXISTS issued_device_limits(
                subscription_id INTEGER PRIMARY KEY REFERENCES subscriptions(id) ON DELETE CASCADE,
                device_limit INTEGER NOT NULL CHECK(device_limit BETWEEN 0 AND 100))""")
            db.execute("INSERT INTO issued_device_limits VALUES(?,?)",(sid,validate(issued_device_limit)))
        finalize_issue(cursor,issue_id,server_id,owner,email,sid,uid,subid)
        record(db,sid,end_text,expiry_ms,"issue")
        return sid


def _create_verified_client(xui, owner, server_id, email, tariff_id, payload, allow_additional_key):
    from vpn_creation_guard import assert_absent_on_all_inbounds
    from vpn_issue_journal import start_issue
    from vpn_client_verify import confirm_vless_client, issuance_flows, VISION_FLOW
    from inbound_policy import select_for_server
    from admin_key_edit import assert_supported

    inbound_ids = payload["inboundIds"]
    client = payload["client"]
    verification = {"expected_terms": {key: client[key] for key in ("expiryTime", "totalGB", "limitIp")}}
    assert_supported(xui)
    fresh=xui.get_inbounds(use_cache=False)
    if set(select_for_server(DB_PATH,server_id,fresh))!=set(inbound_ids):
        raise ValueError('Inbound selection changed before issuance')
    flows=issuance_flows(fresh,inbound_ids)
    client['flow']=VISION_FLOW if VISION_FLOW in flows.values() else ''
    verification['expected_flows']=flows
    assert_absent_on_all_inbounds(fresh, email)
    issue_id = start_issue(DB_PATH, owner, server_id, email, tariff_id, allow_additional_key=allow_additional_key)
    xui._request("POST", "/panel/api/clients/add", payload, retries=1)
    # A missing acknowledgement can still mean the panel committed the write.
    evidence = confirm_vless_client(xui, DB_PATH, server_id, inbound_ids, email,
                                    minimum_expiry_ms=client["expiryTime"], **verification)
    if not evidence["subid"]:
        raise RuntimeError("3x-ui не подтвердила SubID клиента")
    confirmed = confirm_vless_client(xui, DB_PATH, server_id, inbound_ids, email,
                                     expected_uuid=evidence["uuid"], expected_subid=evidence["subid"],
                                     minimum_expiry_ms=client["expiryTime"], **verification)
    if "limitHwid" in client:
        from subscription_devices import verified_limit
        reply = xui._request("GET", "/panel/api/clients/get/" + quote(email,safe=""),retries=1)
        if verified_limit(reply,email,confirmed["uuid"],confirmed["subid"]) != client["limitHwid"]:
            raise RuntimeError("3x-ui не подтвердила лимит устройств")
    return issue_id, confirmed["uuid"], confirmed["subid"]


def _issuance_target(owner, server_id):
    from subscription_links import validate_subscription_base
    with closing(sqlite3.connect(DB_PATH)) as db:
        row = db.execute("SELECT username FROM users WHERE telegram_id=?", (owner,)).fetchone()
        email = generate_short_email(owner, row[0] if row else None)
        if server_id:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT id,url,api_token FROM servers WHERE id=? AND is_active=1",
                             (server_id,)).fetchone()
            if row is None:
                raise ValueError("Сервер не найден или неактивен")
            server = dict(row)
        else:
            server = server_manager.get_best_server()
            if not server:
                raise ValueError("Нет доступных серверов")
        row = db.execute("SELECT sub_url FROM servers WHERE id=?", (server["id"],)).fetchone()
        base = (row[0] or "").strip() if row else ""
        return email, server, validate_subscription_base(base) if base else ""


def _renew(subscription_id, days, tariff_id, payment_id=None):
    from subscription_renewal import renew_subscription
    return renew_subscription(DB_PATH, subscription_id, days, tariff_id, XUIClient,payment_id=payment_id)


class VPNService:
    """Сервис для управления VPN подписками"""

    @staticmethod
    async def create_subscription(
        telegram_id: int,
        tariff_id: int,
        days: int,
        traffic_gb: float = 0,
        ip_limit: int = 3,
        server_id: Optional[int] = None, *, allow_additional_key: bool = False, manual_issue: bool = False, device_limit: Optional[int] = None
    ) -> Dict[str, Any]:
        """Создает новую VPN подписку на ВСЕХ активных инбаундах сервера"""
        xui = None
        try:
            from manual_key_terms import validate_terms, require_schema, admin_tariff
            days, traffic_gb, ip_limit = validate_terms(days, traffic_gb, ip_limit)
            with closing(sqlite3.connect(DB_PATH)) as check:
                require_schema(check)
                if manual_issue:
                    if not admin_tariff(check, tariff_id) or not check.execute(
                        "SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0", (telegram_id,)
                    ).fetchone():
                        raise ValueError("Manual tariff or recipient unavailable")
            if not manual_issue and days <= 0:
                raise ValueError("Paid/trial duration must be positive")
            email, best_server, subscription_base = await asyncio.to_thread(
                _issuance_target, telegram_id, server_id)
            xui = XUIClient(url=best_server['url'], api_token=best_server['api_token'])

            # Получаем все инбаунды
            inbounds = await asyncio.to_thread(xui.get_inbounds)
            if not inbounds:
                return {'success': False, 'error': 'Нет инбаундов на сервере'}

            end_date = None if manual_issue and days == 0 else datetime.now() + timedelta(days=days)
            expiry_timestamp = 0 if end_date is None else int(end_date.timestamp() * 1000)
            from subscription_links import build_subscription_link
            from subscription_expiry_evidence import compatible
            if not compatible(end_date.isoformat() if end_date is not None else "",expiry_timestamp):
                raise ValueError("Unsupported expiry timezone")

            # Получаем ВСЕ активные инбаунды
            # vpn4us stage4b: configured inbound policy (fail closed)
            from inbound_policy import select_for_server
            inbound_ids = select_for_server(DB_PATH, best_server["id"], inbounds)

            if not inbound_ids:
                return {'success': False, 'error': 'Нет активных инбаундов'}

            logger.info(f"📋 Найдено активных инбаундов: {len(inbound_ids)}")
            logger.info(f"📋 ID инбаундов: {inbound_ids}")

            if not subscription_base:
                automatic_base = await asyncio.to_thread(_automatic_subscription_base, xui, best_server['url'])

            # ============ СОЗДАЕМ КЛИЕНТА ============
            from vpn_creation_guard import gb_to_bytes
            client_data = {
                "client": {
                    "email": email,
                    "totalGB": gb_to_bytes(traffic_gb),
                    "expiryTime": expiry_timestamp,
                    "limitIp": ip_limit,
                    "enable": True
                },
                "inboundIds": inbound_ids
            }

            from subscription_devices import new_key_limit
            from tariff_device_limits import validate as validate_device_limit
            hwid_limit = (await asyncio.to_thread(new_key_limit, DB_PATH, manual_issue=manual_issue)
                          if device_limit is None else validate_device_limit(device_limit))
            if hwid_limit or device_limit is not None:
                client_data["client"]["limitHwid"] = hwid_limit

            issue_id, real_uuid, subid = await asyncio.to_thread(
                _create_verified_client, xui, telegram_id, best_server["id"], email, tariff_id,
                client_data, allow_additional_key)
            sub_url = (build_subscription_link(subscription_base, subid) if subscription_base
                       else automatic_base + subid)
            subscription_id = await asyncio.to_thread(
                _save_verified_subscription, telegram_id, tariff_id, best_server['id'], email,
                real_uuid, subid, sub_url, end_date, expiry_timestamp, inbound_ids, issue_id,
                (days, traffic_gb, client_data['client']['limitIp']),issued_device_limit=hwid_limit)

            return {
                'success': True,
                'subscription_id': subscription_id,
                'link': sub_url,
                'email': email,
                'end_date': end_date,
                'client_id': real_uuid or subid,
                'subid': subid,
                'device_limit': hwid_limit,
                'inbound_count': len(inbound_ids),
                'inbound_ids': inbound_ids
            }

        except Exception as e:
            logger.error(f"❌ Ошибка создания подписки: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return {'success': False, 'error': str(e)}
        finally:
            if xui is not None:
                xui.session.close()

    @staticmethod
    async def extend_subscription(
        subscription_id: int,
        days_to_add: int,
        tariff_id: Optional[int] = None, *, payment_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Продлевает существующую подписку"""
        from inbound_policy import RenewalDeferred
        try:
            new_end = await asyncio.to_thread(_renew, subscription_id, days_to_add, tariff_id, payment_id)
            return {'success': True, 'new_end_date': new_end}
        except RenewalDeferred:
            return {'success': False, 'deferred': 'no_visible_routes'}
        except Exception as exc:
            logger.error("Продление подписки %s требует сверки: %s", subscription_id, type(exc).__name__)
            return {'success': False, 'error': 'Требуется сверка продления'}

    @staticmethod
    async def restore_expired_subscription(subscription_id: int, telegram_id: int,
                                           payment_id: str, days_to_add: int, tariff_id: int):
        from expired_key_restore import restore
        from inbound_policy import RenewalDeferred
        try:
            new_end = await asyncio.to_thread(restore, DB_PATH, subscription_id, telegram_id,
                                              payment_id, tariff_id, days_to_add, XUIClient)
            return {"success":True,"new_end_date":new_end}
        except RenewalDeferred:
            return {"success":False,"deferred":"no_visible_routes"}
        except Exception as exc:
            logger.warning("Expired key restore requires review: %s",type(exc).__name__)
            return {"success":False,"error":"Восстановление требует сверки"}

    @staticmethod
    async def get_subscription_link(subscription_id: int) -> Optional[str]:
        """Получает ссылку для подключения по ID подписки"""
        try:
            conn = sqlite3.connect(DB_PATH)
            c = conn.cursor()
            c.execute('''
                SELECT s.xui_email, s.xui_client_uid, s.sub_url, t.name
                FROM subscriptions s
                JOIN tariffs t ON t.id = s.tariff_id
                WHERE s.id = ?
            ''', (subscription_id,))
            sub = c.fetchone()
            conn.close()

            if not sub:
                return None

            _, _, sub_url, _ = sub
            return sub_url

        except Exception as e:
            logger.error(f"❌ Ошибка получения ссылки: {e}")
            return None


# Глобальный экземпляр
vpn_service = VPNService()
