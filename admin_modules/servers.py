from runtime_config import DB_PATH, TEMPLATE_DIR
"""Модуль управления серверами"""
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import sqlite3

from .auth import check_auth, log_admin_action
from admin_broadcast import Previews
from urllib.parse import urlencode
from fastapi.responses import PlainTextResponse
server_csrf=Previews()
import asyncio
from server_telemetry import snapshot,refresh,time_label,metric_label,traffic_label

servers_router = APIRouter(tags=["servers"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)
templates.env.filters["telemetry_time"]=time_label
templates.env.filters["telemetry_metric"]=metric_label
templates.env.filters["telemetry_traffic"]=traffic_label

@servers_router.get("/servers", response_class=HTMLResponse)
async def servers_page(request: Request):
    """Страница списка серверов"""
    if not check_auth(request):
        return RedirectResponse("/")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT id, name, url, CASE WHEN LENGTH(api_token)>0 THEN 'configured' ELSE '' END AS api_token, is_active, status, online_count, sub_url FROM servers")
    servers = c.fetchall()
    conn.close()

    telemetry=await asyncio.to_thread(snapshot,DB_PATH)
    return templates.TemplateResponse("servers.html", {"request": request, "servers": servers,"telemetry":telemetry,"server_csrf":server_csrf.csrf(request.cookies["session_id"])},headers={"Cache-Control":"no-store"})

@servers_router.get("/servers/add", response_class=HTMLResponse)
async def add_server_page(request: Request):
    """Страница добавления сервера"""
    if not check_auth(request):
        return RedirectResponse("/")
    return templates.TemplateResponse("add_server.html", {"request": request,
        "server_csrf":server_csrf.csrf(request.cookies["session_id"])},headers={"Cache-Control":"no-store"})

@servers_router.post("/servers/add")
async def add_server(request: Request,
                     name: str = Form(...),
                     url: str = Form(...),
                     api_token: str = Form(...),
                     sub_url: str = Form(""), csrf: str = Form("")):
    """Добавление сервера"""
    if not check_auth(request):
        return RedirectResponse("/")

    if not server_csrf.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from catalog_admin import create_server
    try:
        await asyncio.to_thread(create_server,DB_PATH,name,url,api_token,sub_url)
    except (ValueError,RuntimeError) as exc:
        return RedirectResponse("/servers?"+urlencode({"error":str(exc)}),status_code=303)

    log_admin_action(None, 'add_server', f'Добавлен сервер: {name}')
    return RedirectResponse("/servers?added=1", status_code=302)

@servers_router.post("/servers/check/{server_id}")
async def check_server(request: Request, server_id: int, csrf: str = Form("")):
    """Проверка сервера"""
    if not check_auth(request):
        return RedirectResponse("/")
    if not server_csrf.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    try:
        await refresh(DB_PATH,server_id)
        status="completed"
    except Exception:
        status="unavailable"
    log_admin_action(None,'check_server',f'Проверка телеметрии #{server_id}: {status}')
    return RedirectResponse(f"/servers?checked={server_id}&status={status}",status_code=303)

@servers_router.post("/servers/delete/{server_id}")
async def delete_server(request: Request, server_id: int, csrf: str = Form("")):
    """Удаление сервера"""
    if not check_auth(request):
        return RedirectResponse("/")

    if not server_csrf.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from catalog_admin import remove_server
    try:
        await asyncio.to_thread(remove_server,DB_PATH,server_id)
    except ValueError as exc:
        return RedirectResponse("/servers?"+urlencode({"error":str(exc)}),status_code=303)
    log_admin_action(None,"delete_server",f"Удалён сервер {server_id}")
    return RedirectResponse("/servers?deleted=1",status_code=303)


# vpn4us stage3: editor routes and protected token handling
@servers_router.get('/servers/edit/{server_id}', response_class=HTMLResponse)
async def edit_server_page(request: Request, server_id: int):
    """Authenticated server editor; never echo stored API tokens to HTML."""
    import secrets
    from fastapi import HTTPException
    if not check_auth(request):
        return RedirectResponse('/login', status_code=303)

    from catalog_admin import edit_server_snapshot,CatalogConflict
    try:
        server,expected=await asyncio.to_thread(edit_server_snapshot,DB_PATH,server_id,server_csrf.secret)
    except CatalogConflict:
        raise HTTPException(status_code=404, detail='Server not found') from None

    csrf = secrets.token_urlsafe(32)
    response = templates.TemplateResponse(
        'edit_server_safe.html',
        {'request': request, 'server': server, 'csrf': csrf, 'expected':expected},
    )
    response.set_cookie(
        'vpn_bot_edit_csrf', csrf, httponly=True,
        secure=request.url.scheme == 'https',
        samesite='strict', max_age=600, path='/',
    )
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'same-origin'
    return response


@servers_router.post('/servers/edit/{server_id}')
async def edit_server(
    request: Request, server_id: int, name: str=Form(...),
    url: str=Form(...), api_token: str=Form(''), sub_url: str=Form(''),
    csrf: str=Form(...), expected: str=Form(""),
):
    """Update a server, preserving the previous token if field is empty."""
    import secrets
    import logging
    from fastapi import HTTPException
    if not check_auth(request):
        return RedirectResponse('/login', status_code=303)

    cookie_csrf = request.cookies.get('vpn_bot_edit_csrf', '')
    if not cookie_csrf or not secrets.compare_digest(cookie_csrf, csrf):
        raise HTTPException(status_code=403, detail='CSRF validation failed')

    from catalog_admin import update_server
    try:
        await asyncio.to_thread(update_server,DB_PATH,server_id,name,url,api_token,sub_url,
                                expected=expected,secret=server_csrf.secret)
    except (ValueError,RuntimeError) as exc:
        return RedirectResponse("/servers?"+urlencode({"error":str(exc)}),status_code=303)

    # No credentials or URLs in admin audit log.
    try:
        from database import get_setting
        admin_id = int(get_setting('admin_id') or 0)
        if admin_id > 0:
            log_admin_action(admin_id, 'edit_server', f'server_id={server_id}')
    except Exception:
        logging.getLogger(__name__).warning('Server updated; audit logging failed')
    response = RedirectResponse('/servers?edited=1', status_code=303)
    response.delete_cookie('vpn_bot_edit_csrf', path='/')
    return response


# vpn4us stage4: per-server inbound policy routes
@servers_router.get('/servers/inbounds/{server_id}', response_class=HTMLResponse)
async def stage4_inbounds_page(request: Request, server_id: int):
    import secrets
    from fastapi import HTTPException
    if not check_auth(request):
        return RedirectResponse('/login', status_code=303)
    from catalog_admin import server_identity,CatalogConflict
    try:
        safe_server=await asyncio.to_thread(server_identity,DB_PATH,server_id)
    except CatalogConflict:
        raise HTTPException(status_code=404, detail='Server not found') from None
    from inbound_visibility import inventory
    visibility = None
    try:
        visibility = await asyncio.to_thread(inventory, DB_PATH, server_id)
    except Exception:
        pass
    csrf = secrets.token_urlsafe(32)
    resp = templates.TemplateResponse('server_inbounds.html', {
        'request': request, 'server': safe_server,
        'visibility': visibility,
        'visibility_error': request.query_params.get('visibility_error','')[:250],
        'visibility_saved': request.query_params.get('visibility_saved') == '1',
        'refresh_result': request.query_params.get('refresh_result','')[:250],
        'csrf': csrf, 'error': None,
    })
    resp.set_cookie('vpn_bot_inbound_csrf', csrf, httponly=True,
                    secure=request.url.scheme == 'https',
                    samesite='strict', max_age=600, path='/')
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Referrer-Policy'] = 'same-origin'
    return resp


@servers_router.post('/servers/inbounds/{server_id}/visibility')
async def change_inbound_visibility(
    request: Request, server_id: int, csrf: str=Form(...),
    inbound_id: int=Form(...), target: str=Form(...), revision: str=Form(...),
):
    import secrets
    from fastapi import HTTPException
    from inbound_visibility import change_visibility, VisibilityError
    if not check_auth(request):
        return RedirectResponse('/login', status_code=303)
    cookie = request.cookies.get('vpn_bot_inbound_csrf','')
    if not cookie or not secrets.compare_digest(cookie,csrf):
        raise HTTPException(status_code=403,detail='Invalid CSRF token')
    if target not in ('hide','show'):
        raise HTTPException(status_code=422,detail='Invalid visibility action')
    try:
        await asyncio.to_thread(change_visibility,DB_PATH,server_id,inbound_id,
                                target=='hide',revision)
        params={'visibility_saved':'1'}
        try:
            from database import get_setting
            uid=int(get_setting('admin_id') or 0)
            if uid>0:
                log_admin_action(uid,'inbound_visibility',
                                 f'server_id={server_id}, inbound_id={inbound_id}, action={target}')
        except Exception:
            pass
    except VisibilityError as exc:
        params={'visibility_error':str(exc)}
    except Exception:
        params={'visibility_error':'Результат не подтверждён. Проверьте панель перед повтором.'}
    response=RedirectResponse(f'/servers/inbounds/{server_id}?'+urlencode(params),status_code=303)
    response.delete_cookie('vpn_bot_inbound_csrf',path='/')
    return response


@servers_router.post('/servers/inbounds/{server_id}/refresh')
async def refresh_selected_inbound(
    request: Request, server_id: int, csrf: str=Form(...),
    inbound_id: int=Form(...), revision: str=Form(...),
):
    """Same guarded membership cycle as the Telegram refresh button."""
    import secrets
    from fastapi import HTTPException
    from inbound_visibility import inventory
    from lifecycle_sync import run_cycle
    if not check_auth(request):
        return RedirectResponse('/login',status_code=303)
    cookie=request.cookies.get('vpn_bot_inbound_csrf','')
    if not cookie or not secrets.compare_digest(cookie.encode(),csrf.encode()):
        raise HTTPException(status_code=403,detail='Invalid CSRF token')
    if server_id<=0 or inbound_id<=0:
        raise HTTPException(status_code=422,detail='Invalid inbound')
    try:
        view=await asyncio.to_thread(inventory,DB_PATH,server_id)
        item=next((i for i in view["inbounds"] if i["id"]==inbound_id),None)
        if view["revision"]!=revision:
            notice="Данные изменились. Обновите список."
        elif not view["dynamic"] or not item or not item["eligible"]:
            notice="Подключение недоступно для синхронизации."
        else:
            report=await asyncio.to_thread(run_cycle,DB_PATH,membership_target=(server_id,inbound_id))
            status=report["status"]
            if status in ("OK","PARTIAL"):
                notice=(f"Inbound {inbound_id}: добавлено {report['added']} · уже подключено {report['already']} · "
                        f"пропущено {report['skipped']} · требуют проверки {report['review']}")
            else:
                notice={"BUSY":"Синхронизация уже выполняется.",
                        "DISABLED":"Синхронизация выключена.",
                        "NOT_VISIBLE":"Подключение скрыто или отключено.",
                        "UNVERIFIED":"Состав панелей не подтверждён."}.get(status,"Синхронизация не подтверждена.")
            try:
                log_admin_action(None,"inbound_refresh",f"server_id={server_id}, inbound_id={inbound_id}, status={status}")
            except Exception:
                pass
    except Exception:
        notice="Синхронизация не подтверждена. Проверьте карточку и журнал."
    response=RedirectResponse(f"/servers/inbounds/{server_id}?"+urlencode({"refresh_result":notice}),status_code=303)
    response.delete_cookie('vpn_bot_inbound_csrf',path='/')
    return response
