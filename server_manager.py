"""
Модуль управления серверами и балансировки
"""

from runtime_config import DB_PATH
import sqlite3
from contextlib import closing
import logging
import json
from datetime import datetime, timedelta
from typing import List, Dict, Optional
import re

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger('ServerManager')


class ServerManager:
    def __init__(self):
        self.db_path = DB_PATH

    def get_active_servers(self) -> List[Dict]:
        """Получает список активных серверов"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            c = conn.cursor()
            c.execute('''
                SELECT id, name, url, api_token, status, online_count, load_cpu, load_memory, total_traffic_gb, sub_url
                FROM servers
                WHERE is_active = 1
            ''')
            rows = c.fetchall()


        servers = []
        for row in rows:
            from panel_transport import normalize_api_token
            try:
                api_token=normalize_api_token(row[3])
            except ValueError:
                logger.warning("Skipping server with unavailable credentials (id=%s)",row[0])
                continue
            servers.append({
                'id': row[0],
                'name': row[1],
                'url': row[2],
                'api_token': api_token,
                'status': row[4] or 'unknown',
                'online_count': row[5] or 0,
                'load_cpu': row[6] or 0,
                'load_memory': row[7] or 0,
                'total_traffic_gb': row[8] or 0,
                'sub_url': row[9] or ''
            })
        return servers

    def get_best_server(self) -> Optional[Dict]:
        """Выбирает лучший сервер для нового клиента (балансировка)"""
        servers = self.get_active_servers()

        if not servers:
            return None

        online_servers = [s for s in servers if s['status'] == 'online']
        if not online_servers:
            online_servers = servers

        best_server = min(online_servers, key=lambda s: s['load_cpu'])

        logger.info(f"✅ Выбран сервер {best_server['name']} (CPU: {best_server['load_cpu']}%)")
        return best_server

    def get_server_sub_url(self, server_id):
        """Возвращает URL для подписки сервера из БД"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            c = conn.cursor()
            c.execute('SELECT sub_url FROM servers WHERE id = ?', (server_id,))
            row = c.fetchone()

        return row[0] if row and row[0] else None

    def get_sub_url_for_server(self, server_id):
        """Автоматически формирует URL для подписки на основе данных сервера"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            c = conn.cursor()
            c.execute('SELECT url FROM servers WHERE id = ?', (server_id,))
            row = c.fetchone()


        if not row:
            return None

        url = row[0]
        match = re.search(r'(https?://[^:/]+)(?::\d+)?', url)
        if match:
            base = match.group(1)
            return f"{base}:2096/sub/"

        return None

    def get_sub_url_for_email(self, email):
        """Возвращает URL для подписки по email клиента"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            c = conn.cursor()
            c.execute('''
                SELECT s.sub_url
                FROM servers s
                JOIN subscriptions sub ON sub.xui_email = ?
                WHERE s.id = (
                    SELECT sa.server_id
                    FROM server_assignments sa
                    WHERE sa.subscription_id = sub.id
                    LIMIT 1
                )
            ''', (email,))
            row = c.fetchone()

        return row[0] if row and row[0] else None

    def check_server_health(self, server_id: int) -> Dict:
        """Legacy health entry point using the shared verified read boundary."""
        from dashboard_metrics import panel_url_allowed
        from panel_transport import inbound_snapshot
        from xui_client import XUIClient
        with closing(sqlite3.connect(self.db_path)) as db:
            server=db.execute("SELECT url,api_token,name FROM servers WHERE id=?",(server_id,)).fetchone()
        if not server:
            return {"status":"error","message":"Сервер не найден"}
        url,token,_=server
        status="error"
        count=None
        api=None
        try:
            if not panel_url_allowed(url) or not token:
                raise ValueError("Invalid panel settings")
            api=XUIClient(url,token,timeout=3,max_retries=1)
            api.session.trust_env=False
            rows=inbound_snapshot(api._request("GET","/panel/api/inbounds/list"),require_success=True)
            if rows is None:
                status="offline"
            else:
                # The historical count is registered clients, NOT live sessions.
                emails=set()
                for inbound in rows:
                    settings=inbound.get("settings")
                    settings=json.loads(settings) if isinstance(settings,str) else settings
                    clients=settings.get("clients") if isinstance(settings,dict) else None
                    if not isinstance(clients,list):
                        raise ValueError("Invalid client inventory")
                    for client in clients:
                        email=client.get("email") if isinstance(client,dict) else None
                        if not isinstance(email,str) or not email:
                            raise ValueError("Invalid client identity")
                        emails.add(email)
                count=len(emails)
                status="online"
        except Exception as exc:
            logger.warning("Legacy server health check failed: %s",type(exc).__name__)
        finally:
            if api is not None:
                api.session.close()
        # Do not publish a result for a server edited during the network call.
        # Status and history are committed together; no network under write lock.
        with closing(sqlite3.connect(self.db_path,timeout=15)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            current=db.execute("SELECT url,api_token FROM servers WHERE id=?",(server_id,)).fetchone()
            if current!=(url,token):
                return {"status":"error","message":"Настройки сервера изменились"}
            db.execute("""UPDATE servers SET status=?,last_check=CURRENT_TIMESTAMP,
                          online_count=COALESCE(?,online_count) WHERE id=?""",(status,count,server_id))
            db.execute("""INSERT INTO server_status_history(server_id,status,online_count,load_cpu,load_memory)
                          VALUES(?,?,?,?,?)""",(server_id,status,count or 0,0,0))
        result={"status":status,"message":"API доступен" if status=="online" else "Доступность не подтверждена"}
        if count is not None:
            result["online_count"]=count  # compatibility only
            result["registered_count"]=count
        return result

    def save_status_history(self, server_id: int, status: str, online_count: int, load_cpu: float, load_memory: float):
        """Сохраняет историю статусов сервера"""
        try:
            conn = sqlite3.connect(self.db_path)
            c = conn.cursor()
            c.execute('''
                INSERT INTO server_status_history (server_id, status, online_count, load_cpu, load_memory)
                VALUES (?, ?, ?, ?, ?)
            ''', (server_id, status, online_count, load_cpu, load_memory))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Ошибка сохранения истории: {e}")

    def check_all_servers(self):
        """Проверяет все серверы"""
        servers = self.get_active_servers()
        results = []

        for server in servers:
            result = self.check_server_health(server['id'])
            results.append({
                'id': server['id'],
                'name': server['name'],
                'status': result['status'],
                'online_count': result.get('online_count', 0),
                'message': result.get('message', '')
            })

        return results

    def get_server_stats(self, server_id: int) -> Dict:
        """Получает статистику сервера"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            c = conn.cursor()

            c.execute('''
                SELECT status, online_count, load_cpu, load_memory, total_traffic_gb, last_check
                FROM servers WHERE id = ?
            ''', (server_id,))
            server = c.fetchone()

            c.execute('''
                SELECT status, online_count, load_cpu, load_memory, checked_at
                FROM server_status_history
                WHERE server_id = ? AND checked_at > datetime('now', '-24 hours')
                ORDER BY checked_at DESC
                LIMIT 24
            ''', (server_id,))
            history = c.fetchall()



        return {
            'current': {
                'status': server[0] if server else 'unknown',
                'online_count': server[1] if server else 0,
                'load_cpu': server[2] if server else 0,
                'load_memory': server[3] if server else 0,
                'total_traffic_gb': server[4] if server else 0,
                'last_check': server[5] if server else None
            },
            'history': history
        }

    def assign_user_to_server(self, subscription_id: int, server_id: int) -> bool:
        """Привязывает пользователя к серверу"""
        try:
            conn = sqlite3.connect(self.db_path)
            c = conn.cursor()
            c.execute('''
                INSERT INTO server_assignments (subscription_id, server_id)
                VALUES (?, ?)
            ''', (subscription_id, server_id))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Ошибка привязки пользователя: {e}")
            return False

server_manager = ServerManager()

if __name__ == '__main__':
    print("🔄 Проверка серверов...")
    results = server_manager.check_all_servers()
    for r in results:
        print(f"{r['name']}: {r['status']} ({r.get('online_count', 0)} клиентов)")

    print("\n📊 Лучший сервер:")
    best = server_manager.get_best_server()
    if best:
        print(f"{best['name']} (CPU: {best['load_cpu']}%)")
