from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi.responses import RedirectResponse
"""Модуль авторизации и аутентификации"""
from datetime import datetime, timezone
import hmac
import admin_password
import pyotp
from web_admin_sessions import credentials, create, authenticated, revoke, revoke_all
import logging
from fastapi import APIRouter, Request, Form, Response, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi import APIRouter

from database import get_setting, set_setting
from two_factor_auth import two_factor_auth

# Создаем роутер
auth_router = APIRouter(tags=["auth"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
logger = logging.getLogger(__name__)

def check_auth(request: Request):
    return authenticated(DB_PATH,request.cookies.get("session_id"))

def login_form(request, *, error=None, status=200, remember=False):
    return templates.TemplateResponse("login.html",{
        "request":request,"error":error,"remember":remember,
        "twofa_enabled":get_setting("2fa_enabled")=="true"
    },status_code=status,headers={"Cache-Control":"no-store"})

def log_admin_action(admin_id, action, details=None, ip=None):
    """Record web-admin actions under the configured ID, or 0 before setup."""
    if admin_id is None:
        try:
            admin_id = max(0, int(get_setting('admin_id') or 0))
        except (TypeError, ValueError):
            admin_id = 0
    try:
        import sqlite3
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('INSERT INTO admin_logs (admin_id, action, details, ip) VALUES (?, ?, ?, ?)',
                  (admin_id, action, details, ip))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Failed to log admin action: {e}")

@auth_router.get("/", response_class=HTMLResponse)
async def login_page(request: Request):
    if check_auth(request):
        return RedirectResponse("/change-password" if get_setting("first_login")=="true" else "/dashboard",status_code=303)
    return login_form(request)

@auth_router.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    form=await request.form()
    remember=form.get("remember")=="1"
    values=credentials(DB_PATH)
    admin_user,admin_pass,_,first_login,twofa,secret=values
    if not admin_user or not admin_pass or not hmac.compare_digest(username.encode(),admin_user.encode()) or not admin_password.verify(admin_pass,password):
        return login_form(request,error="Неверный логин или пароль",status=401,remember=remember)
    if twofa=="true":
        code=str(form.get("twofa_code",""))
        try:
            ok=bool(secret and len(code)==6 and code.isascii() and code.isdigit() and pyotp.TOTP(secret).verify(code))
        except (ValueError,TypeError):
            ok=False
        if not ok:
            return login_form(request,error="Неверный код 2FA",status=401,remember=remember)
    try:
        token,ttl=create(DB_PATH,values,remember)
    except ValueError:
        return login_form(request,error="Настройки входа изменились. Повторите вход.",status=401,remember=remember)
    revoke(DB_PATH,request.cookies.get("session_id"))
    log_admin_action(None,"login","Успешный вход",ip=request.client.host if request.client else None)
    response=RedirectResponse("/change-password" if first_login=="true" else "/dashboard",status_code=303)
    response.set_cookie("session_id",token,max_age=ttl if remember else None,httponly=True,secure=True,samesite="lax",path="/")
    response.headers["Cache-Control"]="no-store"
    return response

@auth_router.get("/change-password", response_class=HTMLResponse)
async def change_password_page(request: Request):
    """Страница смены пароля"""
    if not check_auth(request):
        return RedirectResponse("/")
    if get_setting("first_login") != "true":
        return RedirectResponse("/change-credentials",status_code=303)
    return templates.TemplateResponse("change_password.html", {"request": request})

@auth_router.post("/change-password")
async def change_password(request: Request, new_password: str = Form(...)):
    """Смена пароля"""
    if not check_auth(request):
        return RedirectResponse("/")
    if get_setting("first_login") != "true":
        return RedirectResponse("/change-credentials",status_code=303)
    if len(new_password) < 12:
        return templates.TemplateResponse("change_password.html", {
            "request": request,
            "error": "Пароль должен содержать минимум 12 символов"
        })
    set_setting('admin_password', admin_password.encode(new_password))
    set_setting('first_login', 'false')
    revoke_all(DB_PATH)
    log_admin_action(None, 'change_password', 'Смена пароля')
    response=RedirectResponse("/",status_code=303)
    response.delete_cookie("session_id",secure=True,httponly=True,samesite="lax")
    return response

@auth_router.get("/logout")
async def logout(request: Request):
    """Выход из системы"""
    session_id = request.cookies.get("session_id")
    revoke(DB_PATH,session_id)
    log_admin_action(None, 'logout', 'Выход из админки')
    response = RedirectResponse("/")
    response.delete_cookie("session_id",secure=True,httponly=True,samesite="lax")
    return response

@auth_router.get("/health")
async def health_check():
    """Health check для мониторинга"""
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}
