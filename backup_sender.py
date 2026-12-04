"""Run the same encrypted backup job as the web administration."""
import asyncio
import logging
import os
import sys
from pathlib import Path
from runtime_config import APP_DIR, DATA_DIR, BACKUP_DIR


async def run_backup_job(*, deliver=True):
    env = dict(os.environ)
    env.setdefault("VPN4US_BACKUP_KEY_FILE", str(Path(DATA_DIR) / "backup.key"))
    env.setdefault("VPN4US_BACKUP_KEEP", "14")
    command = [sys.executable, str(Path(APP_DIR) / "secure_backup_job.py")]
    if not deliver:
        command.append("--local-only")
    process = await asyncio.create_subprocess_exec(*command, cwd=str(APP_DIR), env=env,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        return await asyncio.wait_for(process.wait(), timeout=300) == 0
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise


def secure_archives():
    return sorted((Path(BACKUP_DIR) / "secure").glob("db-*.enc"), reverse=True)


async def send_backup_to_admin():
    return await run_backup_job(deliver=True)


if __name__ == "__main__":
    try:
        if not asyncio.run(send_backup_to_admin()):
            raise SystemExit(1)
    except Exception as exc:
        logging.error("Backup job failed: %s", type(exc).__name__)
        raise SystemExit(1)
