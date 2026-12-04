"""Shared HTTP rules for synchronous 3x-ui clients."""
import logging
import time
import requests

LOG = logging.getLogger(__name__)


def normalize_api_token(value, *, required=True):
    """Use one credential boundary for both historical panel client APIs."""
    if value is None or value == "":
        if required:
            raise ValueError("Empty 3x-ui API token")
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid 3x-ui API token type")
    from encryption import decrypt, unwrap_token
    value = value.strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    if not value or value.lower() == "bearer":
        raise ValueError("Empty 3x-ui API token")
    try:
        # Legacy plaintext is intentionally supported by decrypt itself.
        # A damaged or un-decryptable credential must never reach the panel.
        if value.lower().startswith("enc:"):
            raise ValueError("Unsupported encrypted credential")
        token = decrypt(value)
        if not isinstance(token, str):
            raise ValueError("Invalid decrypted credential")
        token = token.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token or token.lower() == "bearer" or any(ord(char) < 33 or ord(char) > 126 for char in token):
            raise ValueError("Invalid credential characters")
        if token.lower().startswith("enc:") or unwrap_token(token) is not None:
            raise ValueError("Unresolved encrypted credential")
    except Exception:
        raise ValueError("Unable to resolve stored 3x-ui API token") from None
    return token


def configure_session(session, token, *, verify_ssl=True):
    """Apply identical headers and TLS rules to both compatibility clients."""
    session.verify = verify_ssl
    session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
    if token is not None:
        session.headers["Authorization"] = "Bearer " + token
    else:
        session.headers.pop("Authorization", None)
    if not verify_ssl:
        LOG.warning("3x-ui TLS certificate verification explicitly disabled")
    return session


def request_json(session, method, url, data, *, timeout, attempts=1, retry_delay=0):
    method = method.upper()
    if method not in ("GET", "POST"):
        raise ValueError("Unsupported panel method")
    # Reads may be retried. After a lost write response callers must re-read the panel.
    attempts = max(1, attempts) if method == "GET" else 1
    for attempt in range(attempts):
        try:
            options = {"json": data} if method == "POST" else {}
            response = session.request(method, url, timeout=timeout, allow_redirects=False, **options)
            if response.status_code in (200, 201):
                payload = response.json()
                return payload if isinstance(payload, dict) else None
            if response.status_code < 500:
                return None
        except requests.exceptions.SSLError:
            return None
        except (requests.Timeout, requests.ConnectionError):
            pass
        except (ValueError, requests.RequestException):
            return None
        if attempt + 1 < attempts:
            time.sleep(retry_delay * (attempt + 1))
    LOG.warning("Panel request outcome unconfirmed (%s)", method)
    return None


def inbound_snapshot(response, *, require_success=False):
    """Normalize documented list/envelope shapes without treating errors as empty lists.

    None means unverified; [] means a verified empty list. Keep the public
    compatibility wrappers' historical [] fallback at their own boundaries.
    Never silently discard malformed members from a panel snapshot.
    """
    if require_success and (not isinstance(response, dict) or response.get("success") is not True):
        return None
    if isinstance(response, dict):
        if "success" in response and response["success"] is not True:
            return None
        items = response.get("inbounds", response.get("obj"))
        if isinstance(items, dict):
            items = items.get("inbounds")
    else:
        items = response
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return None
    return items


def inbound_list(response):
    """Historical list-only API for compatibility callers."""
    snapshot = inbound_snapshot(response)
    return snapshot if snapshot is not None else []
