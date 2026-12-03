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
from utils import generate_short_email, find_subid_by_email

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
                                end, expiry_ms, inbound_ids, issue_id, issued_terms):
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
        finalize_issue(cursor,issue_id,server_id,owner,email,sid,uid,subid)
        record(db,sid,end_text,expiry_ms,"issue")
        return sid


def _renew(subscription_id, days, tariff_id):
    from subscription_renewal import renew_subscription
    return renew_subscription(DB_PATH, subscription_id, days, tariff_id, XUIClient)


class VPNService:
    """Сервис для управления VPN подписками"""

    @staticmethod
    async def create_subscription(
        telegram_id: int,
        tariff_id: int,
        days: int,
        traffic_gb: float = 0,
        ip_limit: int = 3,
        server_id: Optional[int] = None, *, allow_additional_key: bool = False, manual_issue: bool = False
    ) -> Dict[str, Any]:
        """Создает новую VPN подписку на ВСЕХ активных инбаундах сервера"""
        xui = None
        try:
            if manual_issue:
                from manual_key_terms import validate_terms, require_schema, admin_tariff
                days, traffic_gb, ip_limit = validate_terms(days, traffic_gb, ip_limit)
                with closing(sqlite3.connect(DB_PATH)) as check:
                    require_schema(check)
                    if not admin_tariff(check, tariff_id) or not check.execute(
                        "SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0", (telegram_id,)
                    ).fetchone():
                        raise ValueError("Manual tariff or recipient unavailable")
            elif type(days) is not int or days <= 0:
                raise ValueError("Paid/trial duration must be positive")
            conn = sqlite3.connect(DB_PATH)
            c = conn.cursor()
            c.execute('SELECT username FROM users WHERE telegram_id = ?', (telegram_id,))
            user_row = c.fetchone()
            username = user_row[0] if user_row else None
            conn.close()

            email = generate_short_email(telegram_id, username)

            # Получаем сервер
            if server_id:
                conn = sqlite3.connect(DB_PATH)
                c = conn.cursor()
                c.execute('SELECT id, url, api_token FROM servers WHERE id = ? AND is_active = 1', (server_id,))
                server = c.fetchone()
                conn.close()
                if not server:
                    return {'success': False, 'error': 'Сервер не найден или неактивен'}
                best_server = {'id': server[0], 'url': server[1], 'api_token': server[2]}
            else:
                best_server = await asyncio.to_thread(server_manager.get_best_server)
                if not best_server:
                    return {'success': False, 'error': 'Нет доступных серверов'}

            # vpn4us stage5: explicit subscription base (or legacy auto)
            from subscription_links import validate_subscription_base, build_subscription_link
            with sqlite3.connect(DB_PATH) as _stage5_db:
                _stage5_row = _stage5_db.execute(
                    "SELECT sub_url FROM servers WHERE id = ?", (best_server['id'],)
                ).fetchone()
            _stage5_base = (_stage5_row[0] or '').strip() if _stage5_row else ''
            if _stage5_base:
                validate_subscription_base(_stage5_base)  # before writing to 3x-ui
            xui = XUIClient(url=best_server['url'], api_token=best_server['api_token'])

            # Получаем все инбаунды
            inbounds = await asyncio.to_thread(xui.get_inbounds)
            if not inbounds:
                return {'success': False, 'error': 'Нет инбаундов на сервере'}

            end_date = None if manual_issue and days == 0 else datetime.now() + timedelta(days=days)
            expiry_timestamp = 0 if end_date is None else int(end_date.timestamp() * 1000)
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

            if not _stage5_base:
                automatic_base = await asyncio.to_thread(_automatic_subscription_base, xui, best_server['url'])

            # ============ СОЗДАЕМ КЛИЕНТА ============
            from vpn_creation_guard import gb_to_bytes, assert_absent_on_all_inbounds
            client_data = {
                "client": {
                    "email": email,
                    "totalGB": gb_to_bytes(traffic_gb),
                    "expiryTime": expiry_timestamp,
                    "limitIp": int(ip_limit if manual_issue else (ip_limit or 3)),
                    "enable": True
                },
                "inboundIds": inbound_ids
            }

            exact_terms = ({k: client_data["client"][k] for k in ("expiryTime","totalGB","limitIp")}
                           if manual_issue else None)
            verification_terms = {"expected_terms": exact_terms} if manual_issue else {}
            logger.info(f"📤 Отправляем запрос в /panel/api/clients/add")
            # vpn4us stage7c: single create attempt, fail closed
            _stage7c_snapshot = await asyncio.to_thread(xui.get_inbounds, use_cache=False)
            assert_absent_on_all_inbounds(_stage7c_snapshot, email)
            # vpn4us stage7d: persist issue BEFORE first network write
            from vpn_issue_journal import start_issue
            _vpn4us_issue_id = start_issue(DB_PATH, telegram_id, int(best_server['id']), email, tariff_id,
                                            allow_additional_key=allow_additional_key)
            await asyncio.to_thread(xui._request, 'POST', '/panel/api/clients/add', client_data,
                                             retries=1)

            # stage7c: no fallback, no whole-inbound writes, never auto-retry
            from vpn_client_verify import confirm_vless_client
            try:
                _stage7c_verified = await asyncio.to_thread(
                    confirm_vless_client, xui, DB_PATH, best_server['id'], inbound_ids, email,
                    minimum_expiry_ms=expiry_timestamp, **verification_terms,
                )
            except Exception as _stage7c_exc:
                raise RuntimeError(
                    '3x-ui не подтвердила выдачу; повторно НЕ создавать, требуется сверка'
                ) from _stage7c_exc
            real_uuid = _stage7c_verified['uuid']
            subid = _stage7c_verified['subid']

            if not subid:
                raise RuntimeError("3x-ui не подтвердила SubID клиента")

            logger.info(f"✅ Клиент {email} создан на {len(inbound_ids)} инбаундах")

            if _stage5_base:
                sub_url = build_subscription_link(_stage5_base, subid)
            else:
                sub_url = automatic_base + subid
            logger.info("📌 Сформирована HTTPS-ссылка подписки")

            # Сохраняем подписку в БД
            # vpn4us stage4c: verify actual client on every selected inbound
            from vpn_client_verify import confirm_vless_client
            confirmed = await asyncio.to_thread(
                confirm_vless_client, xui, DB_PATH, best_server['id'], inbound_ids, email,
                expected_uuid=real_uuid, expected_subid=subid,
                minimum_expiry_ms=expiry_timestamp, **verification_terms,
            )
            real_uuid, subid = confirmed['uuid'], confirmed['subid']
            subscription_id = await asyncio.to_thread(
                _save_verified_subscription, telegram_id, tariff_id, best_server['id'], email,
                real_uuid, subid, sub_url, end_date, expiry_timestamp, inbound_ids, _vpn4us_issue_id,
                (days, traffic_gb, client_data['client']['limitIp']))

            return {
                'success': True,
                'subscription_id': subscription_id,
                'link': sub_url,
                'email': email,
                'end_date': end_date,
                'client_id': real_uuid or subid,
                'subid': subid,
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
        tariff_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Продлевает существующую подписку"""
        try:
            new_end = await asyncio.to_thread(_renew, subscription_id, days_to_add, tariff_id)
            return {'success': True, 'new_end_date': new_end}
        except Exception as exc:
            logger.error("Продление подписки %s требует сверки: %s", subscription_id, type(exc).__name__)
            return {'success': False, 'error': 'Требуется сверка продления'}

    @staticmethod
    async def restore_expired_subscription(subscription_id: int, telegram_id: int,
                                           payment_id: str, days_to_add: int, tariff_id: int):
        from expired_key_restore import restore
        try:
            new_end = await asyncio.to_thread(restore, DB_PATH, subscription_id, telegram_id,
                                              payment_id, tariff_id, days_to_add, XUIClient)
            return {"success":True,"new_end_date":new_end}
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
