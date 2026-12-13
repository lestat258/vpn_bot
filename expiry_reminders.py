"""Calendar-day subscription reminders; no payment or panel mutations."""
import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from html import escape

MSK = ZoneInfo("Europe/Moscow")
LOG = logging.getLogger(__name__)
KINDS = {2:"expiring_2days", 1:"expiring_1day", 0:"expiring_today"}
TITLES = {2:"До окончания подписки 2 дня",
          1:"Подписка заканчивается завтра", 0:"Сегодня заканчивается подписка"}
SQL = """SELECT s.id,s.telegram_id,s.end_date,t.name FROM subscriptions s
 JOIN users u ON u.telegram_id=s.telegram_id JOIN tariffs t ON t.id=s.tariff_id
 WHERE s.is_active=1 AND COALESCE(u.is_blocked,0)=0
 AND s.end_date IS NOT NULL AND s.end_date<>''"""


def day_of(value):
    # For legacy naive dates use the displayed calendar date, not a guessed UTC offset.
    end = datetime.fromisoformat(value)
    return end.astimezone(MSK).date() if end.tzinfo else end.date()


def stage(value, now):
    return (day_of(value)-now.astimezone(MSK).date()).days


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS expiry_reminder_delivery(
        subscription_id INTEGER NOT NULL, end_date TEXT NOT NULL, kind TEXT NOT NULL,
        state TEXT NOT NULL, attempted_at TEXT NOT NULL, finished_at TEXT,
        PRIMARY KEY(subscription_id,end_date,kind))""")
    db.execute("""CREATE TABLE IF NOT EXISTS expiry_reminder_heartbeat(
        id INTEGER PRIMARY KEY CHECK(id=1), checked_at TEXT NOT NULL)""")


def claim(path, row, now):
    sid, owner, end, tariff = row
    try:
        days = stage(end, now)
    except (ValueError, TypeError):
        return None
    if days not in KINDS:
        return None
    kind = KINDS[days]
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        initialize(db)
        fresh = db.execute(SQL+" AND s.id=?", (sid,)).fetchone()
        if fresh != row:
            return None
        result = db.execute("""INSERT OR IGNORE INTO expiry_reminder_delivery
          (subscription_id,end_date,kind,state,attempted_at) VALUES (?,?,?,'attempted',?)""",
          (sid,end,kind,now.isoformat()))
        return kind if result.rowcount == 1 else None


def finish(path, row, kind, state, now):
    sid, owner, end, tariff = row
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""UPDATE expiry_reminder_delivery SET state=?,finished_at=?
          WHERE subscription_id=? AND end_date=? AND kind=? AND state='attempted'""",
          (state,now.isoformat(),sid,end,kind)).rowcount
        if changed and state=="sent":
            db.execute("INSERT INTO notifications(subscription_id,type) VALUES(?,?)",(sid,kind))


def message(row, days, path=None):
    from customer_texts import render
    sid, owner, end, tariff = row
    from subscription_renewal import owned_key_names, display_key_name
    key_name=display_key_name(owned_key_names(path,owner).get(sid)) if path else "Без имени"
    # Keep the existing template field for compatibility with saved texts.
    return f"🔔 <b>{TITLES[days]}</b>\n\n"+render(
        path,"text_expiry_"+str(days),key_id=key_name,tariff=tariff,end_date=day_of(end).strftime("%d.%m.%Y"))


async def run_cycle(path, sender, *, clock=lambda: datetime.now(timezone.utc)):
    with closing(sqlite3.connect(path,timeout=10)) as db, db:
        initialize(db)
        rows=db.execute(SQL).fetchall()
    counts={"sent":0,"unconfirmed":0}
    for row in rows:
        now=clock()
        kind=claim(path,row,now)
        if kind is None:
            continue
        days=next(d for d,k in KINDS.items() if k==kind)
        try:
            await asyncio.wait_for(sender(row[1],message(row,days,path),row[0]),timeout=20)
        except Exception as exc:
            LOG.warning("Expiry reminder delivery not confirmed: %s",type(exc).__name__)
            state="unconfirmed"
        else:
            state="sent"
        finish(path,row,kind,state,clock())
        counts[state]+=1
    with closing(sqlite3.connect(path,timeout=10)) as db, db:
        db.execute("""INSERT INTO expiry_reminder_heartbeat(id,checked_at) VALUES(1,?)
          ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at""",(clock().isoformat(),))
    return counts


def status(path):
    with closing(sqlite3.connect(path,timeout=10)) as db:
        exists=lambda name: db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone()
        if not exists("expiry_reminder_delivery"):
            return {},None
        counts=dict(db.execute("SELECT kind,COUNT(*) FROM expiry_reminder_delivery WHERE state='sent' GROUP BY kind"))
        row=db.execute("SELECT checked_at FROM expiry_reminder_heartbeat WHERE id=1").fetchone()
        counts["unconfirmed"]=db.execute("SELECT COUNT(*) FROM expiry_reminder_delivery WHERE state!='sent'").fetchone()[0]
        return counts,row[0] if row else None


def renewal_keyboard(subscription_id=None):
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    if subscription_id is not None and (type(subscription_id) is not int or not 1 <= subscription_id <= 9223372036854775807):
        raise ValueError("Invalid subscription ID")
    action = "expiry_renew_select" if subscription_id is None else f"expiry_renew_key_{subscription_id}"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Продлить", callback_data=action)]])


async def main():
    from aiogram import Bot
    from database import get_setting
    from encryption import decrypt
    from runtime_config import DB_PATH
    from bot_icons import attach_icon_skin
    bot=attach_icon_skin(Bot(token=decrypt(get_setting("bot_token"))))
    try:
        async def send(owner,text,subscription_id):
            await bot.send_message(owner,text,parse_mode="HTML",reply_markup=renewal_keyboard(subscription_id))
        result=await run_cycle(DB_PATH,send)
        print("Expiry reminders:",result)
    finally:
        await bot.session.close()


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
