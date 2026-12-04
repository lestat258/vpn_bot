"""Модуль безопасности (2FA, смена пароля, логи)"""
import admin_password
from runtime_config import DB_PATH, TEMPLATE_DIR
import sqlite3
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from .auth import check_auth, log_admin_action
from web_admin_sessions import revoke_all
from database import get_setting, set_setting, get_all_settings
from two_factor_auth import two_factor_auth

security_router = APIRouter(tags=["security"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)

# ============ 2FA ============

@security_router.get("/2fa", response_class=HTMLResponse)
async def two_factor_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    status = two_factor_auth.get_status()
    return templates.TemplateResponse("two_factor.html", {
        "request": request,
        "status": status
    })

@security_router.post("/2fa/enable")
async def enable_2fa(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    data = await request.json()
    code = data.get('code')
    if two_factor_auth.verify_code(code):
        two_factor_auth.enable_2fa()
        revoke_all(DB_PATH)
        log_admin_action(None, '2fa_enable', 'Включена 2FA')
        return {"success": True, "message": "2FA успешно включена"}
    else:
        return {"success": False, "message": "Неверный код"}

@security_router.post("/2fa/disable")
async def disable_2fa(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    data = await request.json()
    code = data.get('code')
    if two_factor_auth.verify_code(code):
        two_factor_auth.disable_2fa()
        revoke_all(DB_PATH)
        log_admin_action(None, '2fa_disable', 'Выключена 2FA')
        return {"success": True, "message": "2FA успешно выключена"}
    else:
        return {"success": False, "message": "Неверный код"}

@security_router.get("/2fa/qr")
async def get_2fa_qr(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    username = get_setting('admin_username') or 'admin'
    if two_factor_auth.get_status()["enabled"]:
        return JSONResponse({"success": False}, status_code=409, headers={"Cache-Control": "no-store"})
    qr_data = two_factor_auth.get_qr_code(username)
    return JSONResponse(qr_data, headers={"Cache-Control": "no-store"})

@security_router.post("/2fa/regenerate")
async def regenerate_2fa(request: Request):
    if not check_auth(request):
        return JSONResponse({"success": False}, status_code=401)
    if request.headers.get("x-2fa-action") != "regenerate":
        return JSONResponse({"success": False}, status_code=403)
    if two_factor_auth.get_status()["enabled"]:
        return JSONResponse({"success": False}, status_code=409)
    data = await request.json()
    password = get_setting("admin_password")
    if not admin_password.verify(password,data.get("password")):
        return JSONResponse({"success": False, "message": "Неверный пароль"}, status_code=403)
    two_factor_auth.generate_secret()
    revoke_all(DB_PATH)
    log_admin_action(None, "2fa_regenerate", "Обновлён ключ настройки 2FA")
    return JSONResponse({"success": True}, headers={"Cache-Control": "no-store"})

@security_router.get("/2fa/status")
async def get_2fa_status(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    return two_factor_auth.get_status()

# ============ СМЕНА ЛОГИНА И ПАРОЛЯ ============

@security_router.get("/change-credentials", response_class=HTMLResponse)
async def change_credentials_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    return templates.TemplateResponse("change_credentials.html", {
        "request": request,
        "settings": get_all_settings()
    })

@security_router.post("/change-credentials")
async def change_credentials(request: Request,
                             current_password: str = Form(...),
                             new_username: str = Form(...),
                             new_password: str = Form(...),
                             confirm_password: str = Form(...)):
    if not check_auth(request):
        return RedirectResponse("/")
    admin_pass = get_setting('admin_password')
    if not admin_password.verify(admin_pass,current_password):
        return templates.TemplateResponse("change_credentials.html", {
            "request": request,
            "error": "❌ Неверный текущий пароль"
        })
    if not new_password or len(new_password) < 12:
        return templates.TemplateResponse("change_credentials.html", {
            "request": request,
            "error": "❌ Пароль должен содержать минимум 12 символов"
        })
    if new_password != confirm_password:
        return templates.TemplateResponse("change_credentials.html", {
            "request": request,
            "error": "❌ Пароли не совпадают"
        })
    if new_username:
        set_setting('admin_username', new_username)
    set_setting('admin_password', admin_password.encode(new_password))
    revoke_all(DB_PATH)
    log_admin_action(None, 'change_credentials', f'Смена логина/пароля')
    return templates.TemplateResponse("change_credentials.html", {
        "request": request,
        "success": "✅ Логин и пароль успешно обновлены!"
    })

# ============ ЛОГИ АДМИНОВ ============

@security_router.get("/admin-logs", response_class=HTMLResponse)
async def admin_logs_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    
    from datetime import date
    from contextlib import closing
    action = request.query_params.get("action", "")[:100]
    start = request.query_params.get("start", "")
    end = request.query_params.get("end", "")
    try:
        start = date.fromisoformat(start).isoformat() if start else ""
        end = date.fromisoformat(end).isoformat() if end else ""
        page = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        return HTMLResponse("Некорректный период или номер страницы", status_code=400)
    clauses, args = [], []
    if action:
        clauses.append("action = ?")
        args.append(action)
    if start:
        clauses.append("date(created_at, '+3 hours') >= ?")
        args.append(start)
    if end:
        clauses.append("date(created_at, '+3 hours') <= ?")
        args.append(end)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        actions = [r[0] for r in conn.execute("SELECT DISTINCT action FROM admin_logs ORDER BY action") if r[0]]
        total = conn.execute("SELECT COUNT(*) FROM admin_logs"+where,args).fetchone()[0]
        pages = max(1,(total+49)//50)
        page = min(page,pages)
        logs = conn.execute("SELECT id, admin_id, action, details, ip, datetime(created_at, '+3 hours') FROM admin_logs"+where+" ORDER BY created_at DESC,id DESC LIMIT 50 OFFSET ?",args+[(page-1)*50]).fetchall()
    return templates.TemplateResponse("admin_logs.html", {
        "request": request, "logs": logs, "actions": actions,
        "action": action, "start": start, "end": end,
        "page": page, "pages": pages, "total": total
    })
