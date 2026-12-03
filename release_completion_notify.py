"""Unprivileged delivery of durable release completion events."""
import asyncio
import json
import logging
import os
import sqlite3
import stat
import re
import unicodedata
import sys
from contextlib import closing
from pathlib import Path

from release_completion import validate, EVENT_ID

OUTBOX = Path("/var/lib/vpn4us-updater/notice-outbox")
APP = "/opt/vpn4us-test"
DATA = Path("/var/lib/vpn4us-test/data")
STATE = Path("/var/lib/vpn4us-updater")


def trusted_read(path,limit):
    path=Path(path)
    for parent in path.parents:
        info=parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:
            raise ValueError("Untrusted release notes directory")
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        info=os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022
                or info.st_nlink!=1 or info.st_size>limit):
            raise ValueError("Untrusted release notes file")
        data=stream.read(limit+1)
        if len(data)>limit:
            raise ValueError("Oversized release notes")
        return data


def installed_notes(event,app=APP,state=STATE,*,reader=trusted_read):
    """Use installed notes only for the exact successfully installed revision.

    Do not substitute current notes for delayed historical events. No network,
    execution of notes, changes to signed payloads, or replay of old notices.
    """
    if (event["action"]!="install" or event["outcome"]!="succeeded"
            or event["revision"]!=event["installed"]):
        return None
    try:
        marker=Path(state)/"installed-revision"
        if reader(marker,64).decode().strip()!=event["installed"]:
            return None
        raw=reader(Path(app)/"release_notes_data.py",8192)
        data=json.loads(raw)
        if not isinstance(data,dict) or set(data)!={"base","version","changes"}:
            return None
        if not isinstance(data["base"],str) or not re.fullmatch(r"[a-f0-9]{40}",data["base"]):
            return None
        if not isinstance(data["version"],str) or not re.fullmatch(r"V[1-9][0-9]{0,5}",data["version"]):
            return None
        changes=data["changes"]
        if not isinstance(changes,list) or not 1<=len(changes)<=12:
            return None
        if any(not isinstance(item,str) or not 1<=len(item)<=180 or item!=item.strip()
               or any(unicodedata.category(c).startswith("C") or c in "<>\u2028\u2029" for c in item)
               for item in changes):
            return None
        if reader(marker,64).decode().strip()!=event["installed"]:
            return None
        return data
    except (OSError,ValueError,TypeError):
        return None


def text(event,notes=None):
    if event["action"]=="install" and event["outcome"]=="succeeded":
        if notes:
            return ("Обновление VPN4US завершено\n\n"
                    "Канал: TEST\nУстановлена версия "+notes["version"]+".\n\n"
                    "Что нового:\n"+"\n".join("• "+item for item in notes["changes"]))
        return ("Обновление VPN4US завершено\n\nКанал: TEST\n"
                "Установленная ревизия: "+event["installed"][:12]+"\n\n"
                "Описание изменений для этой ревизии недоступно.")
    action = "Обновление" if event["action"]=="install" else "Откат"
    head = {"succeeded":("✅ Обновление успешно завершено" if event["action"]=="install" else "✅ Откат успешно завершён"),
            "failed":f"⚠️ {action}: операция не выполнена",
            "recovery_required":f"❌ {action}: требуется восстановление"}[event["outcome"]]
    return (f"{head}\n\nVPN4US · TEST\n"
            f"Запрошенная версия: {event['revision'][:12]}\n"
            f"Установленная версия: {event['installed'][:12]}\n"
            "Подробности: Админ-панель → Проверить обновления.")


def read_event(path):
    if path.suffix!=".json" or not EVENT_ID.fullmatch(path.stem):
        return None
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022 or info.st_size>2048:
        raise ValueError("Untrusted completion event")
    event=validate(json.loads(path.read_bytes()))
    if event["id"]!=path.stem:
        raise ValueError("Event id mismatch")
    return event


async def deliver(directory, journal, sender, *, reader=read_event, formatter=text):
    counts={"sent":0,"unconfirmed":0}
    with closing(sqlite3.connect(journal,timeout=10)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY,state TEXT NOT NULL)")
        for path in sorted(Path(directory).glob("*.json"), key=lambda p:p.stat().st_mtime_ns):
            event=reader(path)
            if event is None:
                continue
            with db:
                claimed=db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,'attempted')",(event["id"],)).rowcount
            if not claimed:
                continue
            try:
                await asyncio.wait_for(sender(formatter(event)),timeout=30)
            except Exception:
                logging.warning("Completion delivery not confirmed; inspect delivery journal")
                state="unconfirmed"
            else:
                state="sent"
            with db:
                db.execute("UPDATE deliveries SET state=? WHERE id=?",(state,event["id"]))
            counts[state]+=1
    return counts


async def main():
    import pwd
    if os.getuid()!=pwd.getpwnam("vpn4us-test").pw_uid or os.environ.get("VPN4US_DATA_DIR")!=str(DATA):
        raise RuntimeError("Incorrect notification service identity")
    sys.path.insert(0,APP)
    from aiogram import Bot
    from database import get_setting
    from encryption import decrypt
    admin=int(get_setting("admin_id"))
    if admin<=0:
        raise RuntimeError("Invalid administrator")
    bot=Bot(token=decrypt(get_setting("bot_token")))
    try:
        async def send(message):
            await bot.send_message(admin,message)
        counts=await deliver(OUTBOX,DATA/"updater-notices.db",send,
                             formatter=lambda event:text(event,installed_notes(event)))
        print("Updater notifications:",counts)
        if counts["unconfirmed"]:
            raise RuntimeError("Unconfirmed delivery")
    finally:
        await bot.session.close()


if __name__=="__main__":
    asyncio.run(main())
