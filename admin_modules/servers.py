from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi.responses import RedirectResponse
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
    from pathlib import Path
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
    from pathlib import Path
    from urllib.parse import urlsplit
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
async def _stage4_load_inbounds(server):
    """Fetch via server's configured auth, bounded by XUIClient request timeout."""
    import asyncio
    from services.xui_client import XUIClient
    def load():
        xui = XUIClient(url=server['url'], api_token=server['api_token'], verify_ssl=True)
        try:
            return xui.get_inbounds()
        finally:
            xui.session.close()
    try:
        records = await asyncio.to_thread(load)
        if not isinstance(records, list) or not records:
            return []
        result = []
        for i in records:
            if not isinstance(i, dict):
                continue
            try:
                ident = int(i['id'])
            except (KeyError, ValueError, TypeError):
                continue
            if ident <= 0:
                continue
            result.append({
                'id': ident, 'tag': str(i.get('tag') or ''),
                'protocol': str(i.get('protocol') or ''),
                'remark': str(i.get('remark') or ''),
                'enabled': i.get('enable') is True,
            })
        return result
    except Exception:
        import logging
        logging.getLogger(__name__).warning('Unable to fetch inbound list for server id=%s', server['id'])
        return []


@servers_router.get('/servers/inbounds/{server_id}', response_class=HTMLResponse)
async def stage4_inbounds_page(request: Request, server_id: int):
    import secrets
    from pathlib import Path
    from fastapi import HTTPException
    from inbound_policy import get_policy
    if not check_auth(request):
        return RedirectResponse('/login', status_code=303)
    db_path = Path(DB_PATH)
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        row = con.execute('SELECT id,name,url,api_token FROM servers WHERE id=?',
                          (server_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail='Server not found')
        server = dict(row)
    finally:
        con.close()
    policy = get_policy(db_path, server_id) or {
        'mode': 'group', 'group_number': 1,
        'inbound_ids': [], 'minimum_count': 1, 'allow_all': False,
    }
    from inbound_visibility import inventory
    visibility = None
    try:
        visibility = await asyncio.to_thread(inventory, db_path, server_id)
        inbounds = visibility["inbounds"]
    except Exception:
        inbounds = await _stage4_load_inbounds(server)
    csrf = secrets.token_urlsafe(32)
    safe_server = {'id': server['id'], 'name': server['name']}
    resp = templates.TemplateResponse('server_inbounds.html', {
        'request': request, 'server': safe_server,
        'policy': policy, 'inbounds': inbounds,
        'visibility': visibility,
        'visibility_error': request.query_params.get('visibility_error','')[:250],
        'visibility_saved': request.query_params.get('visibility_saved') == '1',
        'csrf': csrf, 'error': None,
        'success': request.query_params.get('saved') == '1',
    })
    resp.set_cookie('vpn_bot_inbound_csrf', csrf, httponly=True,
                    secure=request.url.scheme == 'https',
                    samesite='strict', max_age=600, path='/')
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Referrer-Policy'] = 'same-origin'
    return resp


@servers_router.post('/servers/inbounds/{server_id}')
async def stage4_save_inbounds(
    request: Request, server_id: int, csrf: str=Form(...),
    mode: str=Form(...), group_number: str=Form('1'),
    minimum_count: int=Form(1), selected_ids: list[str]=Form([]),
    allow_all: str=Form(''),
):
    import secrets
    from pathlib import Path
    from fastapi import HTTPException
    from inbound_policy import InboundPolicyError, select_inbounds, save_policy
    if not check_auth(request):
        return RedirectResponse('/login', status_code=303)
    cookie = request.cookies.get('vpn_bot_inbound_csrf', '')
    if not cookie or not secrets.compare_digest(cookie, csrf):
        raise HTTPException(status_code=403, detail='Invalid CSRF token')
    db_path = Path(DB_PATH)
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        row = con.execute('SELECT id,name,url,api_token FROM servers WHERE id=?',
                          (server_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail='Server not found')
        server = dict(row)
    finally:
        con.close()
    policy = {
        'mode': mode, 'group_number': group_number,
        'inbound_ids': selected_ids, 'minimum_count': minimum_count,
        'allow_all': allow_all == 'yes',
    }
    inbounds = await _stage4_load_inbounds(server)
    if not inbounds:
        raise HTTPException(status_code=503, detail='3x-ui inbound list unavailable; policy not saved')
    try:
        selected = select_inbounds(policy, [
            {'id': i['id'], 'tag': i['tag'], 'remark': i['remark'], 'protocol': i['protocol'], 'enable': i['enabled']}
            for i in inbounds
        ])
        saved = save_policy(db_path, server_id, policy)
    except (InboundPolicyError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        from database import get_setting
        uid = int(get_setting('admin_id') or 0)
        if uid > 0:
            log_admin_action(uid, 'update_inbound_policy',
                             f'server_id={server_id}, mode={saved["mode"]}, count={len(selected)}')
    except Exception:
        import logging
        logging.getLogger(__name__).warning('Policy saved; audit log failed')
    response = RedirectResponse(f'/servers/inbounds/{server_id}?saved=1', status_code=303)
    response.delete_cookie('vpn_bot_inbound_csrf', path='/')
    return response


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
