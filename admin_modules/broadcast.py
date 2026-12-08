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
from broadcast_personalization import example_values, render
from broadcast_delivery import enqueue_broadcast
from broadcast_schedule import parse_schedule, schedule_label, schedule_input
from broadcast_queue import cancel as cancel_queued, delivery_page, repeat_content
import broadcast_drafts as drafts
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from runtime_config import DB_PATH, TEMPLATE_DIR
from .auth import check_auth, log_admin_action
from admin_broadcast import AUDIENCES, Previews, select_audience, validate_message
from admin_number_format import register_number_filters
from date_display import display_date,display_utc_msk

broadcast_router = APIRouter(tags=["broadcast"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
register_number_filters(templates.env)
templates.env.filters["display_date"] = display_date
templates.env.filters["display_utc_msk"] = display_utc_msk
templates.env.filters["schedule_label"] = schedule_label
previews = Previews(max_entries=8)
preview_lock = asyncio.Lock()
LOG = logging.getLogger(__name__)
test_send_lock=asyncio.Lock()
last_test_send=None

def history():
    with closing(sqlite3.connect(DB_PATH)) as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_delivery_stats'").fetchone()
        stats="s.total,s.failed" if exists else "NULL,NULL"
        join="LEFT JOIN broadcast_delivery_stats s ON s.broadcast_id=b.id" if exists else ""
        queued=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broadcast_queue_v23'").fetchone()
        schedule="q.due_at,q.completed_at" if queued else "NULL,NULL"
        if queued:
            join+=" LEFT JOIN broadcast_queue_v23 q ON q.broadcast_id=b.id"
        return db.execute(f"""SELECT b.id,b.message,b.filter,b.status,b.total_sent,b.created_at,{stats},{schedule}
             FROM broadcasts b {join} ORDER BY b.created_at DESC,b.id DESC LIMIT 50""").fetchall()

def page(request, *, message="", kind="active", ids="", preview=None, error=None, status=200, button=None, notice=None, scheduled="", repeat_id=None, reuse_preview=None):
    return templates.TemplateResponse("broadcast.html",{
        "request":request,"broadcasts":history(),"audiences":AUDIENCES,
        "message":message,"kind":kind,"ids":ids,"preview":preview,"error":error,
        "button":button,"notice":notice,"scheduled":scheduled,"repeat_id":repeat_id,"reuse_preview":reuse_preview,
        "csrf":previews.csrf(request.cookies["session_id"])
    },status_code=status,headers={"Cache-Control":"no-store"})

def recipients(kind,ids):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return select_audience(db,kind,ids)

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
        try:
            bounded=await bounded_form_request(request)
        except HTTPException as exc:
            if exc.status_code!=413:
                raise
            return page(request,error="Изображение превышает допустимый размер 5 МБ. Выберите файл меньшего размера.",status=413)
        session=request.cookies["session_id"]
        message,kind,ids="","active",""
        repeat_id=reuse_preview=None
        button=None
        scheduled=""
        try:
            async with bounded.form(max_files=1,max_fields=9) as form:
                if not previews.check(session,form.get("csrf","")):
                    return PlainTextResponse("Invalid CSRF token",status_code=403)
                message=str(form.get("message",""))
                kind=str(form.get("filter",""))
                ids=str(form.get("ids",""))
                if len(message)>12000 or len(ids)>2000 or len(kind)>40:
                    raise ValueError("Слишком длинные поля")
                button=validate_button(str(form.get("button_label","")),str(form.get("button_url","")))
                scheduled=str(form.get("scheduled",""))
                upload=form.get("photo")
                photo=None
                if isinstance(upload,UploadFile) and upload.filename:
                    data=await upload.read(MAX_PHOTO_BYTES+1)
                    photo=await asyncio.to_thread(normalize_photo,data)
                elif upload and not isinstance(upload,UploadFile):
                    raise ValueError("Загрузите JPG или PNG")
                if photo is None and form.get("keep_photo")=="1":
                    source=str(form.get("repeat_id",""))
                    previous=str(form.get("reuse_preview",""))
                    if previous:
                        payload,_,_,_=previews.peek(session,previous)
                        photo=payload[1]
                        reuse_preview=previous if photo is not None else None
                    elif source:
                        if not source.isascii() or not source.isdigit() or len(source)>18:
                            raise ValueError("Некорректный номер рассылки")
                        photo=(await asyncio.to_thread(repeat_content,DB_PATH,int(source)))["photo"]
                        repeat_id=int(source) if photo is not None else None
                if photo is not None and not message.strip():
                    message=""
                plain=validate_message(message,photo=photo is not None)
                targets=recipients(kind,ids)
                if not targets:
                    raise ValueError("Нет получателей по выбранному фильтру")
                due=parse_schedule(scheduled)
                token=previews.create(session,(message,photo,button,due,None),kind,ids,targets)
        except ValueError as exc:
            return page(request,message=message[:12000],kind=kind[:40],ids=ids[:2000],error=str(exc),status=400,
                        button=button,scheduled=scheduled[:32],repeat_id=repeat_id,reuse_preview=reuse_preview)
        return preview_page(request,token,message,photo,button,kind,ids,targets,plain=plain,due=due)


def preview_page(request,token,message,photo,button,kind,ids,targets,*,plain=None,notice=None,error=None,status=200,due=None):
    return page(request,message=message,kind=kind,ids=ids,button=button,notice=notice,error=error,status=status,scheduled=schedule_input(due),
                preview={"token":token,"text":validate_message(message,photo=photo is not None) if plain is None else plain,
                         "count":len(targets),"label":AUDIENCES[kind],"button":render("",button,example_values())[1],"schedule":schedule_label(due),"delayed":due is not None,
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
        message,photo,button,due,draft_ref=payload
    except (ValueError,TypeError):
        return page(request,error="Предпросмотр устарел. Создайте новый.",status=400)
    if test_send_lock.locked():
        return preview_page(request,token,message,photo,button,kind,ids,targets,due=due,error="Тест уже выполняется",status=429)
    async with test_send_lock:
        now=time.monotonic()
        if last_test_send is not None and now-last_test_send<15:
            return preview_page(request,token,message,photo,button,kind,ids,targets,due=due,error="Повторите тест не раньше чем через 15 секунд",status=429)
        last_test_send=now
        try:
            await asyncio.wait_for(send_admin_preview(message,photo,button),timeout=30)
        except Exception as exc:
            LOG.warning("Broadcast test not confirmed: %s",type(exc).__name__)
            return preview_page(request,token,message,photo,button,kind,ids,targets,due=due,error="Тестовая доставка не подтверждена. Проверьте личный чат бота.",status=502)
    return preview_page(request,token,message,photo,button,kind,ids,targets,due=due,notice="Тест отправлен только администратору. Массовая рассылка не запущена.")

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
        message,photo,button,due,draft_ref=payload
        if targets!=recipients(kind,ids):
            raise ValueError("Список получателей изменился. Повторите предпросмотр.")
    except ValueError as exc:
        return page(request,error=str(exc),status=400)
    try:
        bid=enqueue_broadcast(message,kind,targets,photo,button,ids=ids,due_at=due,draft_ref=draft_ref)
    except ValueError as exc:
        return page(request,error=str(exc),status=400)
    log_admin_action(None,"send_broadcast",f"Рассылка #{bid}; фильтр {kind}; получателей {len(targets)}")
    return RedirectResponse("/broadcast?queued=1",status_code=303)


@broadcast_router.get("/broadcast/{bid}/delivery",response_class=HTMLResponse)
async def broadcast_detail(request:Request,bid:int,p:int=1,state:str="all"):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    try:
        data=await asyncio.to_thread(delivery_page,DB_PATH,bid,p,100,state)
    except ValueError as exc:
        return PlainTextResponse(str(exc),status_code=400)
    if data is None:
        return PlainTextResponse("Подробный журнал для этой рассылки недоступен",status_code=404)
    return templates.TemplateResponse("broadcast_delivery.html",{
        "request":request,"delivery":data,"csrf":previews.csrf(request.cookies["session_id"])
    },headers={"Cache-Control":"no-store"})


@broadcast_router.post("/broadcast/{bid}/cancel")
async def cancel_broadcast(request:Request,bid:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    bounded=await bounded_form_request(request,limit=8192)
    async with bounded.form(max_files=0,max_fields=1) as form:
        if not previews.check(request.cookies["session_id"],form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
    try:
        await asyncio.to_thread(cancel_queued,DB_PATH,bid,int(time.time()))
    except ValueError as exc:
        return page(request,error=str(exc),status=409)
    log_admin_action(None,"cancel_broadcast",f"Рассылка #{bid} отменена")
    return RedirectResponse("/broadcast",status_code=303)


def draft_owner():
    from database import get_setting
    return configured_admin_id(get_setting("admin_id"))


@broadcast_router.post("/broadcast/draft/save")
async def save_draft(request:Request):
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
        message,photo,button,due,ref=payload
        ref=await asyncio.to_thread(drafts.save,DB_PATH,"web",draft_owner(),message,photo,button,kind,ids,due,expected=ref)
        token=previews.create(session,(message,photo,button,due,ref),kind,ids,targets)
    except ValueError as exc:
        return page(request,error=str(exc),status=409)
    return preview_page(request,token,message,photo,button,kind,ids,targets,due=due,
                        notice="Черновик сохранён. Рассылка не запущена.")


@broadcast_router.get("/broadcast/draft")
async def open_draft(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    try:
        saved=await asyncio.to_thread(drafts.load,DB_PATH,"web",draft_owner())
        if saved is None:
            raise ValueError("Нет сохранённого черновика")
        kind,ids=saved["kind"],saved["ids"]
        targets=recipients(kind,ids)
        if not targets:
            raise ValueError("В сохранённой аудитории нет получателей. Черновик сохранён.")
        message,photo,button,due=(saved[k] for k in ("message","photo","button","due_at"))
        token=previews.create(request.cookies["session_id"],(message,photo,button,due,saved["draft_ref"]),kind,ids,targets)
    except ValueError as exc:
        return page(request,error=str(exc),status=409)
    notice=("Срок сохранённого расписания истёк. Новый предпросмотр — немедленная отправка только после вашего подтверждения."
            if saved["expired_schedule"] else "Черновик открыт. Аудитория пересчитана.")
    return preview_page(request,token,message,photo,button,kind,ids,targets,due=due,notice=notice)


@broadcast_router.get("/broadcast/{bid}/repeat")
async def repeat_broadcast(request: Request,bid:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    try:
        saved=await asyncio.to_thread(repeat_content,DB_PATH,bid)
    except ValueError as exc:
        return page(request,error=str(exc),status=400)
    kind=saved["kind"] if saved["kind"] in AUDIENCES else "active"
    notice=("Скопирован старый текст. Изображение и кнопка старой версии не сохранены; добавьте их заново."
            if saved["legacy"] else "Рассылка скопирована. Проверьте получателей и создайте новый предпросмотр. Отправка не запущена.")
    return page(request,message=saved["message"],kind=kind,ids=saved["ids"],button=saved["button"],
                repeat_id=bid if saved["photo"] is not None else None,notice=notice)
