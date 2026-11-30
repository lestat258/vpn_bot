"""Provider-neutral payment operations with YooKassa as the first adapter.

Business modules use this small synchronous contract from worker threads:
``create`` (idempotent checkout), ``find_one``, ``list`` and ``find_refund``.
The adapter returns the same normalized attribute shape regardless of provider.
No operation in this module retries a request whose outcome may be uncertain.
"""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import base64
import re
import sqlite3
from typing import Protocol

import httpx


class ProviderConfigurationError(RuntimeError):
    pass


class PaymentProvider(Protocol):
    """Provider contract consumed by checkout, webhook and reconciliation code."""
    key: str
    display_name: str

    def create(self, payload, idempotence_key): ...
    def find_one(self, payment_id): ...
    def list(self, params): ...
    def find_refund(self, refund_id): ...


def _namespace(value):
    if isinstance(value, dict):
        return SimpleNamespace(**{key: _namespace(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_namespace(item) for item in value]
    return value


def _settings(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return dict(db.execute(
            "SELECT key,value FROM settings WHERE key IN "
            "('payment_provider','yookassa_shop_id','yookassa_secret_key','encryption_key')"
        ))


def _decrypt_secret(settings):
    secret = settings.get("yookassa_secret_key")
    if not secret:
        return None
    if re.fullmatch(r"(?:live|test)_[A-Za-z0-9_-]+", str(secret)):
        return str(secret)
    try:
        from cryptography.fernet import Fernet
        key = base64.urlsafe_b64decode(settings["encryption_key"])
        return Fernet(key).decrypt(base64.urlsafe_b64decode(secret)).decode("utf-8")
    except Exception as exc:
        raise ProviderConfigurationError("Payment credentials cannot be decrypted") from exc


class YooKassaAdapter:
    key = "yookassa"
    display_name = "ЮKassa"
    api_url = "https://api.yookassa.ru/v3"

    def __init__(self, shop_id, secret_key):
        from payment_mode import require_key
        if not str(shop_id).isdigit():
            raise ProviderConfigurationError("Invalid YooKassa shop ID")
        try:
            require_key(secret_key)
        except ValueError as exc:
            raise ProviderConfigurationError("Payment key does not match deployment mode") from exc
        self.shop_id = str(shop_id)
        self.secret_key = secret_key

    def _request(self, method, path, *, body=None, idempotence_key=None, params=None):
        headers = {"Idempotence-Key": idempotence_key} if idempotence_key else None
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            response = client.request(
                method, self.api_url + path, auth=(self.shop_id, self.secret_key),
                headers=headers, json=body, params=params,
            )
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _payment(data):
        if not isinstance(data, dict):
            raise ValueError("Invalid payment response")
        payment = _namespace(data)
        if isinstance(data.get("metadata"), dict):
            payment.metadata = dict(data["metadata"])
        return payment

    def create(self, payload, idempotence_key):
        return self._payment(self._request(
            "POST", "/payments", body=payload, idempotence_key=idempotence_key
        ))

    def find_one(self, payment_id):
        if not isinstance(payment_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", payment_id):
            raise ValueError("Invalid payment id")
        return self._payment(self._request("GET", "/payments/" + payment_id))

    def list(self, params):
        data = self._request("GET", "/payments", params=params)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("Invalid payment list response")
        page = _namespace({key: value for key, value in data.items() if key != "items"})
        page.items = [self._payment(item) for item in data["items"]]
        return page

    def find_refund(self, refund_id):
        if not isinstance(refund_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", refund_id):
            raise ValueError("Invalid refund id")
        return _namespace(self._request("GET", "/refunds/" + refund_id))


def get_payment_provider(path):
    """Build the configured provider. Missing provider name keeps old installs working."""
    settings = _settings(path)
    provider = settings.get("payment_provider") or "yookassa"
    if provider != "yookassa":
        raise ProviderConfigurationError("Unsupported payment provider")
    shop_id = settings.get("yookassa_shop_id")
    secret = _decrypt_secret(settings)
    if not shop_id or not secret:
        raise ProviderConfigurationError("Payment provider is not configured")
    return YooKassaAdapter(shop_id, secret)


def payment_provider_configured(path):
    """Validate startup configuration without requiring payments to be enabled."""
    settings = _settings(path)
    provider = settings.get("payment_provider") or "yookassa"
    if provider != "yookassa":
        raise ProviderConfigurationError("Unsupported payment provider")
    shop_id = settings.get("yookassa_shop_id")
    secret = _decrypt_secret(settings)
    if not shop_id and not secret:
        return False
    if not shop_id or not secret:
        raise ProviderConfigurationError("Incomplete payment provider configuration")
    YooKassaAdapter(shop_id, secret)
    return True
