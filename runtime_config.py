"""Filesystem and admin network settings shared by the VPN4US processes."""

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
_data_dir = os.environ.get("VPN4US_DATA_DIR") or str(APP_DIR)
if not Path(_data_dir).is_absolute():
    raise ValueError("VPN4US_DATA_DIR must be an absolute path")
DATA_DIR = Path(_data_dir)
DB_PATH = str(DATA_DIR / "data.db")
BACKUP_DIR = str(DATA_DIR / "backups")
TEMPLATE_DIR = str(APP_DIR / "templates")


def _list_setting(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return [value.strip() for value in raw.split(",") if value.strip()]


ADMIN_ALLOWED_HOSTS = _list_setting(
    "VPN4US_ADMIN_ALLOWED_HOSTS",
    ["localhost", "127.0.0.1"],
)
ADMIN_CORS_ORIGINS = _list_setting(
    "VPN4US_ADMIN_CORS_ORIGINS",
    ["http://localhost:8000", "http://127.0.0.1:8000"],
)


def admin_public_url():
    """Optional independent web-admin address, never the payment webhook URL."""
    from urllib.parse import urlsplit
    value=os.environ.get("VPN4US_ADMIN_PUBLIC_URL","").strip()
    if not value or any(ch.isspace() or ord(ch)<32 for ch in value):
        return None
    try:
        url=urlsplit(value)
        if (url.scheme!="https" or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment or url.path not in ("","/")
                or url.port is not None and not 1<=url.port<=65535):
            return None
    except ValueError:
        return None
    return value
