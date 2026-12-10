#!/usr/bin/env python3
"""
Unit-тесты для VPN сервиса
"""
import unittest
import asyncio
import sqlite3
import os
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timedelta, timezone
from inbound_policy import save_policy
from vpn_issue_journal import ensure_schema
from test_subscription_renewal import FakePanel
from unittest.mock import Mock, patch, AsyncMock



from test_helpers import create_test_db, create_test_user, create_test_tariff
from services.vpn_service import VPNService, vpn_service
from manual_key_terms import ensure_schema as ensure_manual_terms

# The suite must never import an installed copy instead of the checkout.
ROOT=Path(__file__).resolve().parents[1]
if Path(sys.modules["services.vpn_service"].__file__).resolve()!=ROOT/"services/vpn_service.py":
    raise RuntimeError("VPN service imported outside test checkout")


class TestVPNService(unittest.TestCase):
    """Тесты для VPN сервиса"""

    def setUp(self):
        """Подготовка перед каждым тестом"""
        folder=tempfile.TemporaryDirectory(prefix="vpn-service-test-")
        self.addCleanup(folder.cleanup)
        source=create_test_db()
        self.temp_db=str(Path(folder.name)/"test.db")
        os.replace(source,self.temp_db)

        # Both DB and operation locks are private to this test.
        self.db_patch = patch('services.vpn_service.DB_PATH', self.temp_db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)

        # Создаем тестового пользователя
        self.user_id = create_test_user(self.temp_db)

        # Создаем тестовый тариф
        self.tariff_id = create_test_tariff(self.temp_db)
        with sqlite3.connect(self.temp_db) as db:
            db.executescript("""
                ALTER TABLE subscriptions ADD COLUMN server_id INTEGER;
                ALTER TABLE subscriptions ADD COLUMN managed_by_vpn4us INTEGER DEFAULT 0;
                ALTER TABLE subscriptions ADD COLUMN xui_subid TEXT;
                CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER, server_id INTEGER, inbound_id INTEGER);
                INSERT INTO servers(id,name,url,api_token,sub_url) VALUES(1,'Test','https://example.invalid','synthetic','https://example.invalid/sub/');
            """)
            ensure_schema(db)
            ensure_manual_terms(db)
        save_policy(self.temp_db, 1, {'mode':'manual','inbound_ids':[1]})

    def tearDown(self):
        """Очистка после каждого теста"""
        # Cleanup is registered before setup can fail.
        pass

    def test_generate_short_email(self):
        """Тест генерации email"""
        from utils import generate_short_email

        email1 = generate_short_email(12345, 'test_user')
        email2 = generate_short_email(12345, 'test_user')

        self.assertTrue(email1.startswith('user_test_user_'))
        self.assertNotEqual(email1, email2)

    @patch('services.vpn_service.server_manager')
    @patch('services.vpn_service.XUIClient')
    def test_create_subscription_success(self, mock_xui, mock_server_manager):
        """Тест успешного создания подписки"""
        # Настраиваем мок сервера
        mock_server_manager.get_best_server.return_value = {
            'id': 1,
            'name': 'Test Server',
            'url': 'https://test.server',
            'api_token': 'test_token'
        }
        
        # Мокаем get_server_sub_url
        mock_server_manager.get_server_sub_url.return_value = 'https://test.server/sub/'
        mock_server_manager.get_sub_url_for_server.return_value = 'https://test.server/sub/'
        
        # Настраиваем мок XUI
        mock_xui_instance = Mock()
        clients = []
        mock_xui_instance.get_inbounds.side_effect = lambda **kw: [
            {'id': 1, 'enable': True, 'protocol': 'vless', 'excludeFromSub': False,
             'disableFlow': False, 'streamSettings': {'network':'tcp','security':'reality'},
             'settings': {'clients': list(clients)}}
        ]
        def request(method, path, data=None, retries=None):
            if (method,path)==("GET","/panel/api/server/status"):
                return {"success":True,"obj":{"panelVersion":"3.12.0"}}
            if path == '/panel/api/clients/add':
                self.assertEqual(retries,1)
                clients.append(dict(data['client'], id='12345678-1234-4234-8234-123456789abc', subId='test_subid'))
            return {'success': True, 'obj': {}}
        mock_xui_instance._request.side_effect = request
        mock_xui.return_value = mock_xui_instance

        result = asyncio.run(
            vpn_service.create_subscription(
                telegram_id=self.user_id,
                tariff_id=self.tariff_id,
                days=30,
                traffic_gb=10,
                ip_limit=3
            )
        )

        self.assertTrue(result['success'])
        self.assertIn('test_subid', result['link'])
        self.assertEqual(sum(call.args[1] == '/panel/api/clients/add' for call in mock_xui_instance._request.call_args_list), 1)
        with sqlite3.connect(self.temp_db) as db:
            self.assertEqual(db.execute('SELECT state FROM vpn4us_issue_journal').fetchone(), ('verified',))
            self.assertEqual(db.execute('SELECT server_id,inbound_id FROM subscription_inbound_memberships').fetchall(), [(1,1)])

    @patch('services.vpn_service.server_manager')
    @patch('services.vpn_service.XUIClient')
    def test_create_subscription_no_server(self, mock_xui, mock_server_manager):
        """Тест ошибки при отсутствии серверов"""
        mock_server_manager.get_best_server.return_value = None

        result = asyncio.run(
            vpn_service.create_subscription(
                telegram_id=self.user_id,
                tariff_id=self.tariff_id,
                days=30
            )
        )

        self.assertFalse(result['success'])
        self.assertEqual(result['error'], 'Нет доступных серверов')

    @patch('services.vpn_service.server_manager')
    @patch('services.vpn_service.XUIClient')
    def test_create_subscription_no_inbounds(self, mock_xui, mock_server_manager):
        """Тест ошибки при отсутствии инбаундов"""
        mock_server_manager.get_best_server.return_value = {
            'id': 1,
            'url': 'https://test.server',
            'api_token': 'test_token'
        }

        mock_xui_instance = Mock()
        mock_xui_instance.get_inbounds.return_value = []
        mock_xui.return_value = mock_xui_instance

        result = asyncio.run(
            vpn_service.create_subscription(
                telegram_id=self.user_id,
                tariff_id=self.tariff_id,
                days=30
            )
        )

        self.assertFalse(result['success'])
        self.assertEqual(result['error'], 'Нет инбаундов на сервере')

    @patch('services.vpn_service.server_manager')
    @patch('services.vpn_service.XUIClient')
    def test_extend_subscription(self, mock_xui, mock_server_manager):
        """Тест продления подписки"""
        # Создаем подписку напрямую в БД
        conn = sqlite3.connect(self.temp_db)
        c = conn.cursor()
        end_date = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        c.execute('''
            INSERT INTO subscriptions
            (telegram_id, tariff_id, xui_client_uid, xui_email, end_date, is_active)
            VALUES (?, ?, ?, ?, ?, 1)
        ''', (self.user_id, self.tariff_id, 'test_uuid', 'test@email.com', end_date))
        subscription_id = c.lastrowid
        c.execute("UPDATE subscriptions SET server_id=1,managed_by_vpn4us=1,xui_subid='sid',xui_client_uid='uid' WHERE id=?", (subscription_id,))
        c.executemany('INSERT INTO subscription_inbound_memberships VALUES(?,1,?)', [(subscription_id,5),(subscription_id,8)])
        conn.commit()
        conn.close()

        mock_server_manager.get_best_server.return_value = {
            'id': 1,
            'url': 'https://test.server',
            'api_token': 'test_token'
        }

        mock_xui_instance = FakePanel(int(datetime.fromisoformat(end_date).timestamp()*1000))
        mock_xui_instance.client['email'] = 'test@email.com'
        mock_xui.return_value = mock_xui_instance

        result = asyncio.run(
            vpn_service.extend_subscription(
                subscription_id=subscription_id,
                days_to_add=30,
                tariff_id=self.tariff_id
            )
        )

        self.assertTrue(result['success'])

        # Проверяем, что дата изменилась
        conn = sqlite3.connect(self.temp_db)
        c = conn.cursor()
        c.execute('SELECT end_date FROM subscriptions WHERE id = ?', (subscription_id,))
        new_end_date = c.fetchone()[0]
        conn.close()

        self.assertTrue(
            datetime.fromisoformat(new_end_date) >
            datetime.fromisoformat(end_date) + timedelta(days=29)
        )


class TestVPNServiceIntegration(unittest.TestCase):
    """SQLite integration tests with an isolated temporary database."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="vpn-lookup-test-")
        self.addCleanup(folder.cleanup)
        source = create_test_db()
        self.addCleanup(lambda: os.path.exists(source) and os.unlink(source))
        self.temp_db = str(Path(folder.name) / "lookup.db")
        os.replace(source, self.temp_db)
        self.user_id = create_test_user(self.temp_db)
        self.tariff_id = create_test_tariff(self.temp_db)

        # The helpers import DB_PATH directly from runtime_config.
        # Patch their actual lookup namespace; never reload shared modules.
        lookup = patch("utils.helpers.DB_PATH", self.temp_db)
        lookup.start()
        self.addCleanup(lookup.stop)

    def test_get_tariff_by_id(self):
        """Тест получения тарифа по ID"""
        from utils import get_tariff_by_id

        tariff = get_tariff_by_id(self.tariff_id)
        self.assertIsNotNone(tariff)
        self.assertEqual(tariff[0], self.tariff_id)
        self.assertEqual(tariff[1], 'Тестовый тариф')
        self.assertEqual(tariff[2:], (100.0, 30, 10.0, 3))
        self.assertIsNone(get_tariff_by_id(self.tariff_id + 1))

    def test_get_user_by_telegram_id(self):
        """Тест получения пользователя по telegram_id"""
        from utils import get_user_by_telegram_id

        user = get_user_by_telegram_id(self.user_id)
        self.assertIsNotNone(user)
        self.assertEqual(user[1], self.user_id)
        self.assertEqual(user[2:4], ('test_user', 'Test User'))
        self.assertEqual(user[5:], (0, 0.0))
        self.assertIsNone(get_user_by_telegram_id(self.user_id + 1))


if __name__ == '__main__':
    unittest.main()
