"""Encrypted SQLite snapshots delivered only to the configured private admin chat."""
import asyncio
import fcntl
import gzip
import logging
import os
import sqlite3
import stat
import tempfile
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet

LOG = logging.getLogger(__name__)
MAX_DB = 128 * 1024 * 1024
MAX_DOCUMENT = 45 * 1024 * 1024
PREFIX = "telegram_backup_"


def _connect(path, mode="ro"):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode="+mode,
                           uri=True, timeout=15)


def _settings(path):
    with closing(_connect(path)) as db:
        return dict(db.execute("SELECT key,value FROM settings"))


def key_path(path):
    return Path(path).resolve().parent / "telegram-backup.key"


def cipher(path):
    # Separate recovery key, never exported inside the database or Telegram file.
    fd = os.open(key_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                or stat.S_IMODE(meta.st_mode) != 0o600 or meta.st_size > 128):
            raise ValueError("Unsafe backup key permissions")
        return Fernet(stream.read().strip())


def status(path):
    cfg = _settings(path)
    try:
        cipher(path)
        ready = True
    except (OSError, ValueError):
        ready = False
    return dict(enabled=cfg.get(PREFIX+"enabled")=="true",
                hour=cfg.get(PREFIX+"hour","0"),
                ready=ready,
                last_status=cfg.get(PREFIX+"status","not_started"),
                last_success=cfg.get(PREFIX+"last_success",""),
                last_attempt=cfg.get(PREFIX+"last_attempt",""))


def configure(path, enabled, hour):
    if type(hour) is not int or not 0 <= hour <= 23:
        raise ValueError("Invalid UTC hour")
    if enabled:
        cipher(path)
    with closing(_connect(path,"rw")) as db,db:
        db.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                       [(PREFIX+"enabled","true" if enabled else "false"),
                        (PREFIX+"hour",str(hour))])


def sqlite_snapshot(source, destination):
    """A consistent snapshot, including committed WAL transactions."""
    with closing(_connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Backup integrity check failed")


def encrypted_snapshot(path):
    key = cipher(path)
    with tempfile.TemporaryDirectory(prefix=".telegram-snapshot-",
                                     dir=Path(path).resolve().parent) as tmp:
        snap = Path(tmp)/"data.db"
        sqlite_snapshot(path,snap)
        if snap.stat().st_size > MAX_DB:
            raise ValueError("Database exceeds configured backup limit")
        payload = key.encrypt(gzip.compress(snap.read_bytes(), compresslevel=6))
    if len(payload)>MAX_DOCUMENT:
        raise ValueError("Encrypted backup exceeds Telegram upload limit")
    return payload


def _save_local(path, name, payload):
    directory = Path(path).resolve().parent/"backups"/"telegram"
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if directory.is_symlink() or stat.S_IMODE(directory.stat().st_mode)&0o077:
        raise ValueError("Unsafe backup directory")
    destination = directory/name
    fd=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    files=sorted(directory.glob("vpn4us-db-*.db.gz.fernet"),reverse=True)
    for old in files[10:]:
        try:
            old.unlink()
        except OSError:
            LOG.warning("Encrypted backup retention cleanup failed")


def _record(path, **values):
    with closing(_connect(path,"rw")) as db,db:
        db.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                       [(PREFIX+k,str(v)) for k,v in values.items()])


def _claim(path, now, manual):
    with closing(_connect(path,"rw")) as db,db:
        db.execute("BEGIN IMMEDIATE")
        cfg=dict(db.execute("SELECT key,value FROM settings"))
        if not manual:
            if cfg.get(PREFIX+"enabled")!="true":
                return None
            hour=int(cfg.get(PREFIX+"hour","0"))
            if not 0<=hour<=23 or now.hour<hour or cfg.get(PREFIX+"scheduled_day")==now.date().isoformat():
                return None
        owner=int(cfg.get("admin_id") or 0)
        token=cfg.get("bot_token")
        if owner<=0 or not token:
            raise ValueError("Administrator or bot not configured")
        rows=[(PREFIX+"last_attempt",now.isoformat()),(PREFIX+"status","sending")]
        if not manual:
            rows.append((PREFIX+"scheduled_day",now.date().isoformat()))
        db.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",rows)
        return owner,token


async def deliver(path, *, manual=False, now=None, bot_factory=None):
    """Serialize across admin/webhook; never automatically repeat ambiguous sends."""
    now=now or datetime.now(timezone.utc)
    now=now.astimezone(timezone.utc)
    if not manual and _settings(path).get(PREFIX+"enabled")!="true":
        return "not_due"
    lockpath=Path(path).resolve().parent/".telegram-backup.lock"
    fd=os.open(lockpath,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"rb+") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        try:
            claim=_claim(path,now,manual)
        except Exception:
            LOG.warning("Telegram backup configuration unavailable")
            return "failed"
        if claim is None:
            return "not_due"
        owner,token=claim
        bot=None
        try:
            from encryption import EncryptionManager
            from aiogram import Bot
            from aiogram.types import BufferedInputFile
            payload=await asyncio.to_thread(encrypted_snapshot,path)
            name="vpn4us-db-"+now.strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8]+".db.gz.fernet"
            await asyncio.to_thread(_save_local,path,name,payload)
            cfg=_settings(path)
            if (cfg.get("admin_id")!=str(owner) or cfg.get("bot_token")!=token
                    or (not manual and cfg.get(PREFIX+"enabled")!="true")):
                raise ValueError("Backup destination changed")
            bot=(bot_factory or Bot)(token=EncryptionManager(path).decrypt(token))
            chat=await bot.get_chat(owner)
            if chat.id!=owner or chat.type!="private":
                raise ValueError("Backup requires private administrator chat")
            cfg=_settings(path)
            if (cfg.get("admin_id")!=str(owner) or cfg.get("bot_token")!=token
                    or (not manual and cfg.get(PREFIX+"enabled")!="true")):
                raise ValueError("Backup destination changed")
            await bot.send_document(chat_id=owner,
                document=BufferedInputFile(payload,filename=name),
                caption="🔐 Зашифрованная резервная копия базы VPN4US. UTC: "+now.strftime("%Y-%m-%d %H:%M")+
                ". Ключ восстановления хранится отдельно.")
            _record(path,status="sent",last_success=datetime.now(timezone.utc).isoformat())
            return "sent"
        except Exception as exc:
            LOG.warning("Telegram backup unsuccessful: %s",type(exc).__name__)
            _record(path,status="failed_or_unconfirmed")
            return "failed"
        finally:
            if bot is not None:
                try:
                    await bot.session.close()
                except Exception:
                    LOG.warning("Telegram backup session close failed")


async def backup_worker(path, *, interval=60):
    while True:
        try:
            await deliver(path)
        except Exception as exc:
            LOG.warning("Telegram backup cycle unavailable: %s",type(exc).__name__)
        await asyncio.sleep(interval)


def decrypt_to(keyfile, archive, output):
    """Offline recovery only: never overwrite an existing database."""
    key=Fernet(Path(keyfile).read_bytes().strip())
    archive=Path(archive)
    if archive.stat().st_size>MAX_DOCUMENT:
        raise ValueError("Archive too large")
    import io
    with gzip.GzipFile(fileobj=io.BytesIO(key.decrypt(archive.read_bytes()))) as gz:
        plain=gz.read(MAX_DB+1)
    if len(plain)>MAX_DB:
        raise ValueError("Database too large")
    output=Path(output)
    fd=os.open(output,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,"wb") as file:
            file.write(plain)
        with closing(_connect(output)) as db:
            if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
                raise ValueError("Recovered database failed integrity check")
    except BaseException:
        output.unlink(missing_ok=True)
        raise


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser(description="Offline encrypted database recovery")
    parser.add_argument("keyfile")
    parser.add_argument("archive")
    parser.add_argument("output",help="New file only; do not use the active database path")
    args=parser.parse_args()
    decrypt_to(args.keyfile,args.archive,args.output)
    print("Recovered database: integrity OK")
