"""Authenticated, confirmed broadcasts; no automatic replay after interruptions."""
import asyncio
import base64
import logging
import sqlite3
import time
from contextlib import closing
from fastapi import APIRouter, Request, HTTPException
from starlette.datastructures import UploadFile
from broadcast_media import normalize_photo, MAX_PHOTO_BYTES
from broadcast_content import validate_button, configured_admin_id, deliver_content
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
previews = Previews(max_entries=8)
preview_lock = asyncio.Lock()
LOG = logging.getLogger(__name__)
tasks=set()
test_send_lock=asyncio.Lock()
last_test_send=None

def history():
    with closing(sqlite3.connect(DB_PATH)) as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_delivery_stats'").fetchone()
        stats="s.total,s.failed" if exists else "NULL,NULL"
        join="LEFT JOIN broadcast_delivery_stats s ON s.broadcast_id=b.id" if exists else ""
        return db.execute(f"""SELECT b.id,b.message,b.filter,b.status,b.total_sent,b.created_at,{stats}
             FROM broadcasts b {join} ORDER BY b.created_at DESC,b.id DESC LIMIT 50""").fetchall()

def page(request, *, message="", kind="active", ids="", preview=None, error=None, status=200, button=None, notice=None):
    return templates.TemplateResponse("broadcast.html",{
        "request":request,"broadcasts":history(),"audiences":AUDIENCES,
        "message":message,"kind":kind,"ids":ids,"preview":preview,"error":error,
        "button":button,"notice":notice,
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

async def process_broadcast(broadcast_id,message,targets,photo=None,button=None):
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
    async def deliver(uid):
        await deliver_content(bot,uid,message,photo,button)

    try:
        for uid in targets:
            with closing(sqlite3.connect(DB_PATH)) as db:
                eligible=db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(uid,)).fetchone()
            ok=False
            if eligible:
                try:
                    try:
                        await deliver(uid)
                    except TelegramRetryAfter as exc:
                        if not 0<=exc.retry_after<=30:
                            raise
                        await asyncio.sleep(exc.retry_after+0.2)
                        await deliver(uid)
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

async def bounded_form_request(request,limit=None):
    """Bound even chunked uploads before handing bytes to the multipart parser."""
    if limit is None:
        limit=MAX_PHOTO_BYTES+65536
    length=request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit() or len(length)>10:
            raise HTTPException(400,"Некорректный размер запроса")
        if int(length)>limit:
            raise HTTPException(413,"Изображение должно быть не больше 5 МБ")
    data=bytearray()
    async for chunk in request.stream():
        if len(chunk)>limit-len(data):
            raise HTTPException(413,"Изображение должно быть не больше 5 МБ")
        data.extend(chunk)
    body=bytes(data)
    del data
    consumed=False
    async def receive():
        nonlocal consumed
        if consumed:
            return {"type":"http.disconnect"}
        consumed=True
        return {"type":"http.request","body":body,"more_body":False}
    return Request(request.scope,receive=receive)


@broadcast_router.post("/broadcast/preview")
async def preview_broadcast(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    if preview_lock.locked():
        return page(request,error="Другая загрузка обрабатывается. Повторите попытку.",status=429)
    async with preview_lock:
        bounded=await bounded_form_request(request)
        session=request.cookies["session_id"]
        message,kind,ids="","active",""
        try:
            async with bounded.form(max_files=1,max_fields=6) as form:
                if not previews.check(session,form.get("csrf","")):
                    return PlainTextResponse("Invalid CSRF token",status_code=403)
                message=str(form.get("message",""))
                kind=str(form.get("filter",""))
                ids=str(form.get("ids",""))
                if len(message)>12000 or len(ids)>2000 or len(kind)>40:
                    raise ValueError("Слишком длинные поля")
                upload=form.get("photo")
                photo=None
                if isinstance(upload,UploadFile) and upload.filename:
                    data=await upload.read(MAX_PHOTO_BYTES+1)
                    photo=await asyncio.to_thread(normalize_photo,data)
                elif upload and not isinstance(upload,UploadFile):
                    raise ValueError("Загрузите JPG или PNG")
                if photo is not None and not message.strip():
                    message=""
                plain=validate_message(message,photo=photo is not None)
                targets=recipients(kind,ids)
                if not targets:
                    raise ValueError("Нет получателей по выбранному фильтру")
                button=validate_button(str(form.get("button_label","")),str(form.get("button_url","")))
                token=previews.create(session,(message,photo,button),kind,ids,targets)
        except ValueError as exc:
            return page(request,message=message[:12000],kind=kind[:40],ids=ids[:2000],error=str(exc),status=400)
        return preview_page(request,token,message,photo,button,kind,ids,targets,plain=plain)


def preview_page(request,token,message,photo,button,kind,ids,targets,*,plain=None,notice=None,error=None,status=200):
    return page(request,message=message,kind=kind,ids=ids,button=button,notice=notice,error=error,status=status,
                preview={"token":token,"text":validate_message(message,photo=photo is not None) if plain is None else plain,
                         "count":len(targets),"label":AUDIENCES[kind],"button":button,
                         "photo":base64.b64encode(photo).decode("ascii") if photo else None})


async def send_admin_preview(message,photo,button):
    from aiogram import Bot
    from database import get_setting
    from encryption import decrypt
    from bot_icons import attach_icon_skin
    uid=configured_admin_id(get_setting("admin_id"))
    token=get_setting("bot_token")
    if not token:
        raise ValueError("Токен бота не настроен")
    try:
        token=decrypt(token)
    except Exception:
        pass
    bot=attach_icon_skin(Bot(token=token))
    try:
        await deliver_content(bot,uid,message,photo,button)
    finally:
        await bot.session.close()


@broadcast_router.post("/broadcast/test")
async def test_broadcast(request: Request):
    global last_test_send
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    bounded=await bounded_form_request(request,limit=8192)
    session=request.cookies["session_id"]
    async with bounded.form(max_files=0,max_fields=2) as form:
        if not previews.check(session,form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
        token=str(form.get("preview_token",""))
    try:
        payload,kind,ids,targets=previews.peek(session,token)
        message,photo,button=payload
    except (ValueError,TypeError):
        return page(request,error="Предпросмотр устарел. Создайте новый.",status=400)
    if test_send_lock.locked():
        return preview_page(request,token,message,photo,button,kind,ids,targets,error="Тест уже выполняется",status=429)
    async with test_send_lock:
        now=time.monotonic()
        if last_test_send is not None and now-last_test_send<15:
            return preview_page(request,token,message,photo,button,kind,ids,targets,error="Повторите тест не раньше чем через 15 секунд",status=429)
        last_test_send=now
        try:
            await asyncio.wait_for(send_admin_preview(message,photo,button),timeout=30)
        except Exception as exc:
            LOG.warning("Broadcast test not confirmed: %s",type(exc).__name__)
            return preview_page(request,token,message,photo,button,kind,ids,targets,error="Тестовая доставка не подтверждена. Проверьте личный чат бота.",status=502)
    return preview_page(request,token,message,photo,button,kind,ids,targets,notice="Тест отправлен только администратору. Массовая рассылка не запущена.")

@broadcast_router.post("/broadcast/send")
async def send_broadcast(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    bounded=await bounded_form_request(request,limit=8192)
    session=request.cookies["session_id"]
    async with bounded.form(max_files=0,max_fields=2) as form:
        if not previews.check(session,form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
        token=str(form.get("preview_token",""))
    try:
        payload,kind,ids,targets=previews.take(session,token)
        message,photo,button=payload
        if targets!=recipients(kind,ids):
            raise ValueError("Список получателей изменился. Повторите предпросмотр.")
    except ValueError as exc:
        return page(request,error=str(exc),status=400)
    history_message=("[Фото] "+message) if photo is not None else message
    bid=create_broadcast(history_message,kind,targets)
    task=asyncio.create_task(process_broadcast(bid,message,targets,photo,button))
    tasks.add(task)
    task.add_done_callback(task_done)
    log_admin_action(None,"send_broadcast",f"Рассылка #{bid}; фильтр {kind}; получателей {len(targets)}")
    return RedirectResponse("/broadcast?queued=1",status_code=303)
