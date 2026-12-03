"""Authenticated, confirmed broadcasts; no automatic replay after interruptions."""
import asyncio
import logging
import sqlite3
from contextlib import closing
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from runtime_config import DB_PATH, TEMPLATE_DIR
from .auth import check_auth, log_admin_action
from admin_broadcast import AUDIENCES, Previews, select_audience, validate_message
from admin_number_format import register_number_filters
from date_display import display_date

broadcast_router = APIRouter(tags=["broadcast"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
register_number_filters(templates.env)
templates.env.filters["display_date"] = display_date
previews = Previews()
LOG = logging.getLogger(__name__)
tasks=set()

def history():
    with closing(sqlite3.connect(DB_PATH)) as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_delivery_stats'").fetchone()
        stats="s.total,s.failed" if exists else "NULL,NULL"
        join="LEFT JOIN broadcast_delivery_stats s ON s.broadcast_id=b.id" if exists else ""
        return db.execute(f"""SELECT b.id,b.message,b.filter,b.status,b.total_sent,b.created_at,{stats}
             FROM broadcasts b {join} ORDER BY b.created_at DESC,b.id DESC LIMIT 50""").fetchall()

def page(request, *, message="", kind="active", ids="", preview=None, error=None, status=200):
    return templates.TemplateResponse("broadcast.html",{
        "request":request,"broadcasts":history(),"audiences":AUDIENCES,
        "message":message,"kind":kind,"ids":ids,"preview":preview,"error":error,
        "csrf":previews.csrf(request.cookies["session_id"])
    },status_code=status,headers={"Cache-Control":"no-store"})

def recipients(kind,ids):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return select_audience(db,kind,ids)

def create_broadcast(message,kind,targets):
    with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS broadcast_delivery_stats(
            broadcast_id INTEGER PRIMARY KEY,total INTEGER NOT NULL,failed INTEGER NOT NULL DEFAULT 0)""")
        bid=db.execute("INSERT INTO broadcasts(message,filter,status) VALUES(?,?,'pending')",(message,kind)).lastrowid
        db.execute("INSERT INTO broadcast_delivery_stats(broadcast_id,total) VALUES(?,?)",(bid,len(targets)))
        return bid

def record_delivery(bid,ok):
    with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
        if ok:
            db.execute("UPDATE broadcasts SET total_sent=COALESCE(total_sent,0)+1 WHERE id=?",(bid,))
        else:
            db.execute("UPDATE broadcast_delivery_stats SET failed=failed+1 WHERE broadcast_id=?",(bid,))

async def process_broadcast(broadcast_id,message,targets):
    from aiogram import Bot
    from aiogram.exceptions import TelegramRetryAfter
    from database import get_setting
    from encryption import decrypt
    bot=None
    with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
        claimed=db.execute("UPDATE broadcasts SET status='sending' WHERE id=? AND status='pending'",(broadcast_id,)).rowcount
    if claimed!=1:
        return
    try:
        token=get_setting("bot_token")
        if not token:
            raise ValueError("Missing token")
        try:
            token=decrypt(token)
        except Exception:
            pass
        from bot_icons import attach_icon_skin
        bot=attach_icon_skin(Bot(token=token))
    except Exception as exc:
        LOG.warning("Broadcast %s initialization failed: %s",broadcast_id,type(exc).__name__)
        with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
            db.execute("UPDATE broadcasts SET status='failed' WHERE id=?",(broadcast_id,))
            db.execute("UPDATE broadcast_delivery_stats SET failed=total WHERE broadcast_id=?",(broadcast_id,))
        return
    try:
        for uid in targets:
            with closing(sqlite3.connect(DB_PATH)) as db:
                eligible=db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(uid,)).fetchone()
            ok=False
            if eligible:
                try:
                    try:
                        await bot.send_message(chat_id=uid,text=message,parse_mode="HTML")
                    except TelegramRetryAfter as exc:
                        if not 0<=exc.retry_after<=30:
                            raise
                        await asyncio.sleep(exc.retry_after+0.2)
                        await bot.send_message(chat_id=uid,text=message,parse_mode="HTML")
                    ok=True
                except Exception as exc:
                    LOG.warning("Broadcast %s delivery not confirmed: %s",broadcast_id,type(exc).__name__)
            record_delivery(broadcast_id,ok)
            await asyncio.sleep(0.1)
        with closing(sqlite3.connect(DB_PATH,timeout=15)) as db,db:
            sent,total,failed=db.execute("""SELECT COALESCE(b.total_sent,0),s.total,s.failed
                FROM broadcasts b JOIN broadcast_delivery_stats s ON s.broadcast_id=b.id WHERE b.id=?""",(broadcast_id,)).fetchone()
            if sent+failed != total:
                raise RuntimeError("Delivery accounting mismatch")
            status="sent" if sent==total else "partial" if sent else "failed"
            db.execute("UPDATE broadcasts SET status=?,sent_at=CURRENT_TIMESTAMP WHERE id=?",(status,broadcast_id))
    finally:
        await bot.session.close()

def task_done(task):
    tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        LOG.error("Broadcast stopped; check persisted progress: %s",type(task.exception()).__name__)

@broadcast_router.get("/broadcast",response_class=HTMLResponse)
async def broadcast_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    return page(request)

@broadcast_router.post("/broadcast/preview")
async def preview_broadcast(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    message=str(form.get("message",""))
    kind=str(form.get("filter",""))
    ids=str(form.get("ids",""))
    try:
        plain=validate_message(message)
        targets=recipients(kind,ids)
        if not targets:
            raise ValueError("Нет получателей по выбранному фильтру")
        token=previews.create(session,message,kind,ids,targets)
    except ValueError as exc:
        return page(request,message=message,kind=kind,ids=ids,error=str(exc),status=400)
    return page(request,message=message,kind=kind,ids=ids,
                preview={"token":token,"text":plain,"count":len(targets),"label":AUDIENCES[kind]})

@broadcast_router.post("/broadcast/send")
async def send_broadcast(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    try:
        message,kind,ids,targets=previews.take(session,form.get("preview_token",""))
        if targets!=recipients(kind,ids):
            raise ValueError("Список получателей изменился. Повторите предпросмотр.")
    except ValueError as exc:
        return page(request,error=str(exc),status=400)
    bid=create_broadcast(message,kind,targets)
    task=asyncio.create_task(process_broadcast(bid,message,targets))
    tasks.add(task)
    task.add_done_callback(task_done)
    log_admin_action(None,"send_broadcast",f"Рассылка #{bid}; фильтр {kind}; получателей {len(targets)}")
    return RedirectResponse("/broadcast?queued=1",status_code=303)
