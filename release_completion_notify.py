"""Unprivileged delivery of durable release completion events."""
import asyncio
import json
import logging
import os
import sqlite3
import stat
import sys
import time
from datetime import datetime
from contextlib import closing
from pathlib import Path

from release_completion import validate, EVENT_ID

OUTBOX = Path("/var/lib/vpn4us-updater/notice-outbox")
APP = "/opt/vpn4us-test"
DATA = Path("/var/lib/vpn4us-test/data")


def text(event):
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


def defer_to_active_screen(navigation,bot_id,admin,event,*,now=None):
    """Bounded grace for an exact, still-current V24 request; never suppress fallback indefinitely."""
    now=time.time() if now is None else now
    at=datetime.fromisoformat(event["at"]).timestamp()
    if not 0<=now-at<45:
        return False
    try:
        with closing(sqlite3.connect(Path(navigation).resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
            row=db.execute("""SELECT r.action,r.revision,r.requested_at
                FROM release_screen_requests r
                JOIN active_screens a ON a.bot_id=r.bot_id AND a.chat_id=r.chat_id
                JOIN callback_screens c ON c.bot_id=r.bot_id AND c.chat_id=r.chat_id
                WHERE r.bot_id=? AND r.chat_id=? AND a.kind='text'
                AND a.message_id=r.message_id AND c.message_id=r.message_id AND c.buttons=r.buttons""",
                (bot_id,admin)).fetchone()
        return bool(row and row[:2]==(event["action"],event["revision"]) and 0<=at-row[2]<=1800)
    except (sqlite3.Error,OSError,ValueError):
        return False


async def deliver(directory, journal, sender, *, reader=read_event, defer=None):
    counts={"sent":0,"unconfirmed":0}
    with closing(sqlite3.connect(journal,timeout=10)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY,state TEXT NOT NULL)")
        for path in sorted(Path(directory).glob("*.json"), key=lambda p:p.stat().st_mtime_ns):
            event=reader(path)
            if event is None:
                continue
            if defer is not None and defer(event):
                continue
            with db:
                claimed=db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,'attempted')",(event["id"],)).rowcount
            if not claimed:
                continue
            try:
                await asyncio.wait_for(sender(text(event)),timeout=30)
            except Exception:
                logging.warning("Completion delivery not confirmed; inspect delivery journal")
                state="unconfirmed"
            else:
                state="sent"
            with db:
                db.execute("UPDATE deliveries SET state=? WHERE id=?",(state,event["id"]))
            counts[state]+=1
    return counts


def completion_keyboard(app=APP):
    # The independent sender survives an app rollback. Older app versions
    # must not receive a button they cannot handle.
    if not (Path(app)/"update_notice_ui.py").is_file():
        return None
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="ОК",callback_data="upd_dismiss")]])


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
        from html import escape
        try:
            from bot_icons import attach_icon_skin
        except ImportError:
            pass  # Older rolled-back app; independent fallback remains available.
        else:
            bot=attach_icon_skin(bot)
        async def send(message):
            await bot.send_message(admin,escape(message),parse_mode="HTML",reply_markup=completion_keyboard())
        counts=await deliver(OUTBOX,DATA/"updater-notices.db",send,
            defer=lambda event:defer_to_active_screen(DATA/"navigation.db",bot.id,admin,event))
        print("Updater notifications:",counts)
        if counts["unconfirmed"]:
            raise RuntimeError("Unconfirmed delivery")
    finally:
        await bot.session.close()


if __name__=="__main__":
    asyncio.run(main())
