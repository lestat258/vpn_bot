"""Unprivileged release UI handoff; root completion history is authoritative.

The independent notifier and this worker share its existing delivery journal.
A completion is never inferred from startup, a candidate, or an acknowledgement.
"""
import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from runtime_config import DATA_DIR
from release_control_client import revision
from release_history import load, MSK
import screen_navigation as nav

LOG=logging.getLogger(__name__)
MAX_AGE=1800
LABELS={"upd_history_0":"История обновлений","admin_check_updates":"Проверить обновления",
        "admin_section_service":"Назад"}


def register(screen, action, target):
    """Persist the exact rendered generation before sending any control request."""
    key=nav._key(screen)
    if key is None or action not in ("install","rollback"):
        return None
    target=revision(target)
    mid=screen.message_id
    with closing(nav._screen_db()) as db,db:
        db.execute("BEGIN IMMEDIATE")
        active=db.execute("SELECT message_id,kind FROM active_screens WHERE bot_id=? AND chat_id=?",key).fetchone()
        row=db.execute("SELECT message_id,buttons FROM callback_screens WHERE bot_id=? AND chat_id=?",key).fetchone()
        if active!=(mid,"text") or not row or row[0]!=mid:
            return None
        buttons=json.loads(row[1])
        if len(buttons)!=len(LABELS) or set(buttons.values())!=set(LABELS):
            return None
        stamp=time.time()
        db.execute("""INSERT OR REPLACE INTO release_screen_requests
            VALUES(?,?,?,?,?,?,?)""",(*key,mid,action,target,stamp,row[1]))
        return (*key,stamp)


def forget(handle):
    if handle is None:
        return
    with closing(nav._screen_db()) as db,db:
        db.execute("DELETE FROM release_screen_requests WHERE bot_id=? AND chat_id=? AND requested_at=?",handle)


def pending(bot_id,chat_id,*,now=None):
    now=time.time() if now is None else now
    with closing(nav._screen_db()) as db:
        row=db.execute("""SELECT message_id,action,revision,requested_at,buttons FROM release_screen_requests
            WHERE bot_id=? AND chat_id=?""",(bot_id,chat_id)).fetchone()
    return row if row and 0<=now-row[3]<=MAX_AGE else None


def matching(row,event,*,now=None):
    if not row:
        return False
    now=time.time() if now is None else now
    at=datetime.fromisoformat(event["at"]).timestamp()
    return (event["action"],event["revision"])==(row[1],row[2]) and row[3]<=at<=now+5 and at-row[3]<=MAX_AGE


def completion_text(event):
    action="Обновление" if event["action"]=="install" else "Откат"
    label={"succeeded":f"{action} успешно завершён" if action=="Откат" else "Обновление успешно завершено",
           "failed":f"{action}: операция не выполнена",
           "recovery_required":f"{action}: требуется восстановление"}[event["outcome"]]
    when=datetime.fromisoformat(event["at"]).astimezone(MSK)
    return (f"Обновления VPN4US\n\n{label}\n\nЗапрошенная версия: {event['revision'][:12]}\n"
            f"Установленная версия: {event['installed'][:12]}\n"
            f"Завершено: {when:%d.%m.%Y %H:%M:%S} МСК")


def _claim(journal,event_id):
    with closing(sqlite3.connect(journal,timeout=10)) as db,db:
        db.execute("CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY,state TEXT NOT NULL)")
        return bool(db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,'attempted')",(event_id,)).rowcount)


def _finish(journal,event_id,state):
    with closing(sqlite3.connect(journal,timeout=10)) as db,db:
        if state=="fallback":
            db.execute("DELETE FROM deliveries WHERE id=? AND state='attempted'",(event_id,))
        else:
            db.execute("UPDATE deliveries SET state=? WHERE id=?",(state,event_id))


async def reconcile(bot,admin,*,history=load,journal=None):
    from aiogram.types import InlineKeyboardMarkup,InlineKeyboardButton
    from aiogram.exceptions import TelegramBadRequest
    key=(bot.id,admin)
    row=pending(*key)
    if not row:
        return False
    events=await asyncio.to_thread(history)
    candidates=[e for e in events if matching(row,e)]
    # More than one matching event cannot be correlated by the legacy protocol.
    if len(candidates)!=1:
        return False
    event=candidates[0]
    journal=DATA_DIR/"updater-notices.db" if journal is None else journal
    async with nav._lock(key):
        if pending(*key)!=row:
            return False
        with closing(nav._screen_db()) as db:
            active=db.execute("SELECT message_id,kind FROM active_screens WHERE bot_id=? AND chat_id=?",key).fetchone()
            buttons=db.execute("SELECT message_id,buttons FROM callback_screens WHERE bot_id=? AND chat_id=?",key).fetchone()
        if active!=(row[0],"text") or buttons!=(row[0],row[4]):
            # Menu navigation or a consumed button superseded the progress screen.
            forget((*key,row[3]))
            return False
        mapping=json.loads(row[4])
        if len(mapping)!=len(LABELS) or set(mapping.values())!=set(LABELS):
            forget((*key,row[3]))
            return False
        if not _claim(journal,event["id"]):
            forget((*key,row[3]))
            return False
        by_value={value:token for token,value in mapping.items()}
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label,callback_data=by_value[value])]
                                                  for value,label in LABELS.items()])
        state="sent"
        try:
            await asyncio.wait_for(bot.edit_message_text(chat_id=admin,message_id=row[0],
                text=completion_text(event),reply_markup=kb),timeout=15)
        except TelegramBadRequest as exc:
            reason=str(exc).lower()
            if "message is not modified" in reason:
                state="sent"
            elif any(x in reason for x in ("message to edit not found","message can't be edited","there is no text in the message to edit")):
                state="fallback"
            else:
                state="fallback"  # explicit rejection, no edit took place
        except Exception:
            state="unconfirmed"  # do not automatically duplicate an ambiguous edit
            LOG.warning("Release screen delivery not confirmed; inspect updater history")
        _finish(journal,event["id"],state)
        forget((*key,row[3]))
        return state=="sent"


async def worker(bot,admin):
    while True:
        try:
            await reconcile(bot,admin)
        except Exception as exc:
            LOG.warning("Release screen reconciliation unavailable: %s",type(exc).__name__)
        await asyncio.sleep(5)


def planned_restart(bot_id,admin):
    """A recent local operation request suppresses routine lifecycle chatter only."""
    try:
        return pending(bot_id,admin) is not None
    except (OSError,sqlite3.Error,ValueError):
        return False
