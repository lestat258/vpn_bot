"""Standalone database backup job; exits nonzero on failure."""
import asyncio
import fcntl
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from aiogram import Bot
from aiogram.types import FSInputFile
from runtime_config import DB_PATH, BACKUP_DIR
from database import get_setting
from encryption import decrypt
from db_snapshot import create_snapshot
from backup_crypto import encrypt_snapshot

async def run():
    directory = Path(BACKUP_DIR) / "secure"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    key = os.environ["VPN4US_BACKUP_KEY_FILE"]
    keep = int(os.environ.get("VPN4US_BACKUP_KEEP", "14"))
    if keep < 1:
        raise ValueError("Retention must be positive")
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        bot = Bot(token=decrypt(get_setting("bot_token")))
        try:
            admin = int(get_setting("admin_id"))
            if admin <= 0:
                raise ValueError("Private administrator chat required")
            name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                snapshot = create_snapshot(DB_PATH, Path(tmp) / "data.db")
                encrypted = encrypt_snapshot(snapshot, Path(tmp) / "data.enc", key)
                archive = directory / ("db-" + name + ".enc")
                os.link(encrypted, archive)
            try:
                await bot.send_document(admin, FSInputFile(archive), caption="VPN4US: encrypted SQLite backup, integrity check OK")
                marker = archive.with_suffix(".sent")
                marker.touch(mode=0o600, exist_ok=False)
            except Exception:
                logging.error("Backup saved locally; Telegram delivery failed")
                try:
                    await bot.send_message(admin, "VPN4US: ошибка доставки резервной копии. Проверьте журнал службы.")
                except Exception:
                    logging.error("Backup failure notification could not be delivered")
                raise
            finally:
                for old in sorted(directory.glob("db-*.enc"), reverse=True)[keep:]:
                    old.unlink()
                    old.with_suffix(".sent").unlink(missing_ok=True)
        finally:
            await bot.session.close()

if __name__ == "__main__":
    try:
        asyncio.run(run())
    except Exception as exc:
        logging.error("Backup job failed: %s", type(exc).__name__)
        raise SystemExit(1)
