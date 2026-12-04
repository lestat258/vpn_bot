"""Shared HTTP rules for synchronous 3x-ui clients."""
import logging
import time
import requests

LOG = logging.getLogger(__name__)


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


def inbound_list(response):
    if isinstance(response, dict) and response.get("success") is not False:
        items = response.get("inbounds", response.get("obj"))
        if isinstance(items, dict):
            items = items.get("inbounds")
    else:
        items = response
    return items if isinstance(items, list) else []
