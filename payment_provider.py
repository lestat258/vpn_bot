"""Shared YooKassa client for checkout, webhooks and admin reconciliation."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import re
import sqlite3

import httpx


class ProviderConfigurationError(RuntimeError):
    pass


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
            "('yookassa_shop_id','yookassa_secret_key','encryption_key')"
        ))


def _decrypt_secret(settings):
    secret = settings.get("yookassa_secret_key")
    if not secret:
        return None
    try:
        from encryption import cipher_from_stored_key, unwrap_token
        token = unwrap_token(secret)
        if token is None:
            return secret
        return cipher_from_stored_key(settings["encryption_key"]).decrypt(token).decode("utf-8")
    except Exception as exc:
        raise ProviderConfigurationError("Payment credentials cannot be decrypted") from exc


class YooKassaClient:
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
        return SimpleNamespace(
            items=[self._payment(item) for item in data["items"]],
            next_cursor=data.get("next_cursor"),
        )

    def find_refund(self, refund_id):
        if not isinstance(refund_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", refund_id):
            raise ValueError("Invalid refund id")
        return _namespace(self._request("GET", "/refunds/" + refund_id))


def get_yookassa_client(path, *, optional=False):
    """Read shop credentials from the application database."""
    settings = _settings(path)
    shop_id = settings.get("yookassa_shop_id")
    secret = _decrypt_secret(settings)
    if optional and not shop_id and not secret:
        return None
    if not shop_id or not secret:
        raise ProviderConfigurationError("Incomplete YooKassa credentials")
    return YooKassaClient(shop_id, secret)


def yookassa_configured(path):
    return get_yookassa_client(path, optional=True) is not None
