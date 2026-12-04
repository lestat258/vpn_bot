#!/usr/bin/env python3
"""
Клиент для работы с 3X-UI API
С поддержкой retry, SSL, кэширования и улучшенной обработкой ошибок
"""
from panel_transport import request_json, inbound_snapshot, normalize_api_token, configure_session
from copy import deepcopy
import requests
import json
import logging
import time
from typing import Optional, Dict, List, Any

# Настройка логирования
logger = logging.getLogger(__name__)


class XUIClient:
    """Клиент для взаимодействия с 3X-UI API"""
    
    def __init__(self, url: str, api_token: Optional[str] = None, 
                 timeout: int = 30, max_retries: int = 3, 
                 retry_delay: int = 2, verify_ssl: bool = True):
        """
        Инициализация клиента 3X-UI
        
        Args:
            url: URL панели 3X-UI
            api_token: API токен (будет расшифрован)
            timeout: Таймаут запросов в секундах
            max_retries: Максимальное количество повторов при ошибке
            retry_delay: Задержка между повторами в секундах
            verify_ssl: Проверять SSL сертификаты
        """
        self.url = url.rstrip('/')
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.verify_ssl = verify_ssl
        
        self.api_token = normalize_api_token(api_token, required=False)
        self.session = configure_session(requests.Session(), self.api_token, verify_ssl=verify_ssl)

        # Кэш для инбаундов
        self._inbounds_cache = None
        self._cache_time = 0
        self._cache_ttl = 60
    
    def _request(self, method: str, path: str, data: Optional[Dict] = None,
                 retries: Optional[int] = None) -> Optional[Dict]:
        # A lost write response may still mean the panel changed. Never reuse
        # a pre-write snapshot, even after an unsuccessful acknowledgment.
        if method.upper() == "POST":
            self._clear_cache()
        return request_json(self.session, method, self.url + "/" + path.lstrip("/"), data,
                            timeout=self.timeout, attempts=self.max_retries if retries is None else retries,
                            retry_delay=self.retry_delay)

    def _clear_cache(self):
        """Очищает кэш инбаундов"""
        self._inbounds_cache = None
        self._cache_time = 0
    
    def get_inbounds(self, use_cache: bool = True) -> List[Dict]:
        """Get a detached snapshot; explicit fresh reads never fall back to cache."""
        if use_cache and self._inbounds_cache is not None:
            if time.monotonic() - self._cache_time < self._cache_ttl:
                return deepcopy(self._inbounds_cache)

        self._clear_cache()
        result = self._request('GET', '/panel/api/inbounds/list')
        inbounds = inbound_snapshot(result, require_success=True)
        if inbounds is None:
            logger.warning("3x-ui inbound snapshot unavailable")
            return []
        self._inbounds_cache = deepcopy(inbounds)
        self._cache_time = time.monotonic()
        return inbounds

    def get_inbound(self, inbound_id: int) -> Optional[Dict]:
        """Получает информацию об инбаунде по ID"""
        result = self._request('GET', f'/panel/api/inbounds/get/{inbound_id}')
        
        if result and result.get('success'):
            return result.get('obj')
        
        logger.error(f"❌ Не удалось получить инбаунд {inbound_id}")
        return None
    
    def get_client_by_email(self, email: str) -> Optional[Dict]:
        """Получает клиента по email"""
        try:
            inbounds = self.get_inbounds()
            if not inbounds:
                logger.warning(f"⚠️ Нет инбаундов для поиска клиента {email}")
                return None
            
            for inbound in inbounds:
                settings = inbound.get('settings')
                if isinstance(settings, str):
                    try:
                        settings = json.loads(settings)
                    except json.JSONDecodeError:
                        continue
                
                clients = settings.get('clients', [])
                for client in clients:
                    if client.get('email') == email:
                        client = deepcopy(client)
                        client['inbound_id'] = inbound.get('id')
                        client['subUrl'] = inbound.get('subUrl')
                        logger.info(f"✅ Найден клиент {email} в инбаунде {inbound.get('id')}")
                        return client
            
            logger.warning(f"⚠️ Клиент {email} не найден ни в одном инбаунде")
            return None
        except Exception as e:
            logger.error(f"❌ Ошибка получения клиента {email}: {e}")
            return None
    
    def test_connection(self) -> bool:
        """Проверяет соединение с API"""
        result = self._request('GET', '/panel/api/inbounds/list', retries=1)
        success = result is not None and result.get('success', False)
        if success:
            logger.info(f"✅ Соединение с {self.url} успешно")
        else:
            logger.error(f"❌ Не удалось подключиться к {self.url}")
        return success


if __name__ == "__main__":
    raise SystemExit("Configure a server through the admin panel and use its connection check.")
