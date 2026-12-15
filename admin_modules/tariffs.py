"""Модуль управления тарифами"""
from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import sqlite3
import json
import asyncio
from catalog_admin import tariff_overview,tariff_snapshot
from fastapi.responses import JSONResponse, PlainTextResponse
from urllib.parse import urlencode
from admin_broadcast import Previews
import tariff_schedule as prices
price_csrf=Previews()

from .auth import check_auth, log_admin_action

tariffs_router = APIRouter(tags=["tariffs"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)

@tariffs_router.get("/tariffs", response_class=HTMLResponse)
async def tariffs_page(request: Request):
    """Страница списка тарифов"""
    if not check_auth(request):
        return RedirectResponse("/")

    tariffs,monthly,selected,scheduled=await asyncio.to_thread(tariff_overview,DB_PATH)

    from tariff_device_limits import catalog_map
    devices=await asyncio.to_thread(catalog_map,DB_PATH,tariffs)
    return templates.TemplateResponse("tariffs.html", {"request": request, "tariffs": tariffs,"device_limits":devices,
        "monthly":monthly,"website_tariff":selected,"price_jobs":scheduled,
        "price_csrf":price_csrf.csrf(request.cookies["session_id"]),"error":request.query_params.get("error")},
        headers={"Cache-Control":"no-store"})

@tariffs_router.get("/tariffs/add", response_class=HTMLResponse)
async def add_tariff_page(request: Request):
    """Страница добавления тарифа"""
    if not check_auth(request):
        return RedirectResponse("/")
    return templates.TemplateResponse("add_tariff.html", {"request": request,
        "price_csrf":price_csrf.csrf(request.cookies["session_id"])}, headers={"Cache-Control":"no-store"})

@tariffs_router.post("/tariffs/add")
async def add_tariff(request: Request, name: str = Form(...), price_rub: float = Form(...),
                     duration_days: int = Form(...), traffic_gb: float = Form(0),
                     ip_limit: int = Form(3), device_limit: int = Form(5), scope: str = Form("public"), csrf: str = Form("")):
    """Добавление тарифа"""
    if not check_auth(request):
        return RedirectResponse("/")

    if not price_csrf.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from catalog_admin import create_tariff
    try:
        await asyncio.to_thread(create_tariff,DB_PATH,name,price_rub,duration_days,traffic_gb,ip_limit,scope=scope,device_limit=device_limit)
    except ValueError as exc:
        return RedirectResponse("/tariffs?"+urlencode({"error":str(exc)}),status_code=303)

    log_admin_action(None, 'add_tariff', f'Добавлен тариф: {name}')
    return RedirectResponse("/tariffs", status_code=302)

@tariffs_router.get("/tariffs/edit/{tariff_id}", response_class=HTMLResponse)
async def edit_tariff_page(request: Request, tariff_id: int):
    """Страница редактирования тарифа"""
    if not check_auth(request):
        return RedirectResponse("/")

    tariff=await asyncio.to_thread(tariff_snapshot,DB_PATH,tariff_id,include_visibility=True)

    if not tariff:
        return RedirectResponse("/tariffs")

    from manual_key_terms import is_admin_tariff
    if is_admin_tariff(tariff[1]):
        return RedirectResponse("/tariffs?"+urlencode({"error":"Admin Tariff предназначен только для ручной выдачи."}),status_code=303)
    from tariff_device_limits import read
    devices=await asyncio.to_thread(read,DB_PATH,tariff_id,manual=tariff[7]=="manual")
    return templates.TemplateResponse("edit_tariff.html", {"request": request, "tariff": tariff,"device_limit":devices,
        "expected":json.dumps(tariff,ensure_ascii=False),
        "price_csrf":price_csrf.csrf(request.cookies["session_id"])},headers={"Cache-Control":"no-store"})

@tariffs_router.post("/tariffs/edit/{tariff_id}")
async def edit_tariff(request: Request, tariff_id: int,
                      name: str = Form(...),
                      price_rub: float = Form(...),
                      duration_days: int = Form(...),
                      traffic_gb: float = Form(0),
                      ip_limit: int = Form(3), device_limit: int = Form(...), expected_device_limit: int = Form(...),
                      is_active: bool = Form(False), scope: str = Form(""), expected: str = Form(""),
                      csrf: str = Form("")):
    """Редактирование тарифа"""
    if not check_auth(request):
        return RedirectResponse("/")

    if not price_csrf.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from catalog_admin import update_tariff
    try:
        snapshot=json.loads(expected) if len(expected)<=16384 else None
        await asyncio.to_thread(update_tariff,DB_PATH,tariff_id,name,price_rub,duration_days,traffic_gb,ip_limit,
                                expected=snapshot,is_active=is_active,scope=scope or None,device_limit=device_limit,expected_device_limit=expected_device_limit)
    except ValueError as exc:
        return RedirectResponse("/tariffs?"+urlencode({"error":str(exc)}),status_code=303)

    log_admin_action(None, 'edit_tariff', f'Изменён тариф: {name} (ID: {tariff_id})')
    return RedirectResponse("/tariffs?edited=1", status_code=302)

@tariffs_router.post("/tariffs/delete/{tariff_id}")
async def delete_tariff(request: Request, tariff_id: int, csrf: str = Form("")):
    """Удаление тарифа"""
    if not check_auth(request):
        return RedirectResponse("/")

    if not price_csrf.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from catalog_admin import archive_tariff
    try:
        await asyncio.to_thread(archive_tariff,DB_PATH,tariff_id)
    except ValueError as exc:
        return RedirectResponse("/tariffs?"+urlencode({"error":str(exc)}),status_code=303)
    log_admin_action(None,"archive_tariff",f"Тариф {tariff_id} снят с продажи")
    return RedirectResponse("/tariffs?archived=1",status_code=303)


@tariffs_router.post("/tariffs/price-schedule")
async def schedule_price(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from .broadcast import bounded_form_request
    bounded=await bounded_form_request(request,limit=8192)
    async with bounded.form(max_files=0,max_fields=4) as form:
        if not price_csrf.check(request.cookies["session_id"],form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
        try:
            tid,old=str(form.get("tariff","")).split(":",1)
            jid=await asyncio.to_thread(prices.schedule,DB_PATH,int(tid),old,
                str(form.get("price","")),str(form.get("due","")))
        except (ValueError,TypeError) as exc:
            return RedirectResponse("/tariffs?"+urlencode({"error":str(exc)}),status_code=303)
    log_admin_action(None,"schedule_price",f"Изменение цены #{jid}")
    return RedirectResponse("/tariffs",status_code=303)


@tariffs_router.post("/tariffs/price-schedule/{jid}/cancel")
async def cancel_price(request:Request,jid:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from .broadcast import bounded_form_request
    bounded=await bounded_form_request(request,limit=8192)
    async with bounded.form(max_files=0,max_fields=1) as form:
        if not price_csrf.check(request.cookies["session_id"],form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
    try:
        await asyncio.to_thread(prices.cancel,DB_PATH,jid)
    except ValueError as exc:
        return RedirectResponse("/tariffs?"+urlencode({"error":str(exc)}),status_code=303)
    log_admin_action(None,"cancel_price",f"Отмена изменения цены #{jid}")
    return RedirectResponse("/tariffs",status_code=303)


@tariffs_router.post("/tariffs/website-price")
async def choose_website_price(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from .broadcast import bounded_form_request
    bounded=await bounded_form_request(request,limit=8192)
    async with bounded.form(max_files=0,max_fields=2) as form:
        if not price_csrf.check(request.cookies["session_id"],form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
        try:
            await asyncio.to_thread(prices.select_public,DB_PATH,int(str(form.get("tariff_id","0"))))
        except (ValueError,TypeError) as exc:
            return RedirectResponse("/tariffs?"+urlencode({"error":str(exc)}),status_code=303)
    log_admin_action(None,"website_price","Выбран публичный месячный тариф")
    return RedirectResponse("/tariffs",status_code=303)


@tariffs_router.get("/public/price")
async def public_monthly_price(request:Request):
    # Publish only this exact read-only route via a separately configured
    # reverse proxy. Never expose the admin service as a whole.
    try:
        payload=await asyncio.to_thread(prices.public_price,DB_PATH)
    except (sqlite3.Error,ValueError,OSError):
        payload=None
    headers={"Cache-Control":"no-store" if payload is None else "public, max-age=30","Vary":"Origin"}
    origin=request.headers.get("origin")
    if origin in ("https://vpn4us.ru","https://www.vpn4us.ru"):
        headers["Access-Control-Allow-Origin"]=origin
    if payload is None:
        return JSONResponse({"status":"unavailable"},status_code=503,headers=headers)
    return JSONResponse(payload,headers=headers)
