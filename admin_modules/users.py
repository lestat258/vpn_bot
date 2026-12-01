"""Модуль управления пользователями"""
from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import asyncio
import sqlite3
from admin_user_list import load_users, user_list_query
from datetime import datetime

from .auth import check_auth, log_admin_action

users_router = APIRouter(tags=["users"])
from date_display import display_date
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)
templates.env.filters['display_date'] = display_date

@users_router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")

    params = request.query_params
    context = await asyncio.to_thread(
        load_users, DB_PATH, params.get("status", "all"), params.get("page", "1"),
        month=params.get("month", ""), query=params.get("q", ""), include_keys=True,
    )
    current = dict(status=context["selected"], month=context["month"], query=context["q"])
    context["list_query"] = user_list_query(**current, page=context["page"])
    context["previous_query"] = user_list_query(**current, page=context["page"]-1)
    context["next_query"] = user_list_query(**current, page=context["page"]+1)
    return templates.TemplateResponse("users.html", {"request": request, **context})


@users_router.post("/users/toggle-block/{telegram_id}")
async def toggle_block_user(request: Request, telegram_id: int):
    if not check_auth(request):
        return RedirectResponse("/")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('UPDATE users SET is_blocked = NOT is_blocked WHERE telegram_id = ?', (telegram_id,))
    conn.commit()
    conn.close()

    log_admin_action(None, 'toggle_block', f'Изменен статус блокировки пользователя {telegram_id}')
    params = request.query_params
    back = user_list_query(params.get("status"), params.get("month"), params.get("q"), params.get("page"))
    return RedirectResponse("/users?" + back, status_code=303)

@users_router.get("/users/{telegram_id}")
async def user_detail(request: Request, telegram_id: int):
    if not check_auth(request):
        return RedirectResponse("/")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, telegram_id, username, first_name, created_at, is_blocked, balance FROM users WHERE telegram_id = ?', (telegram_id,))
    user = c.fetchone()

    if not user:
        conn.close()
        return RedirectResponse("/users")

    c.execute('''
        SELECT s.id, t.name, s.xui_email, s.end_date, s.is_active,
               s.xui_client_uid, t.price_rub, t.duration_days,
               CASE WHEN s.is_active=1 AND (s.end_date='' OR datetime(s.end_date)>datetime('now')) THEN 'active'
                    WHEN datetime(s.end_date)<=datetime('now') THEN 'expired' ELSE 'inactive' END
        FROM subscriptions s JOIN tariffs t ON s.tariff_id = t.id
        WHERE s.telegram_id = ? ORDER BY s.end_date DESC
    ''', (telegram_id,))
    subscriptions = c.fetchall()

    c.execute('''
        SELECT id, amount_rub, status, created_at
        FROM payments WHERE telegram_id = ?
        ORDER BY created_at DESC LIMIT 20
    ''', (telegram_id,))
    payments = c.fetchall()

    c.execute('SELECT id, name, price_rub, duration_days FROM tariffs WHERE is_active = 1')
    tariffs = c.fetchall()
    conn.close()

    return templates.TemplateResponse("user_detail.html", {
        "request": request,
        "user": user,
        "subscriptions": subscriptions,
        "list_query": user_list_query(request.query_params.get("status"), request.query_params.get("month"),
                                      request.query_params.get("q"), request.query_params.get("page")),
        "payments": payments,
        "tariffs": tariffs,
        "now": datetime.now().isoformat()
    })

# ============ ДОБАВЛЕНИЕ КЛЮЧА ============

@users_router.get("/users/{telegram_id}/add-key")
async def add_key_page(request: Request, telegram_id: int):
    if not check_auth(request):
        return RedirectResponse("/")
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, name, price_rub, duration_days FROM tariffs WHERE is_active = 1')
    tariffs = c.fetchall()
    conn.close()
    
    return templates.TemplateResponse("add_key.html", {
        "request": request,
        "telegram_id": telegram_id,
        "tariffs": tariffs
    })

@users_router.post("/users/{telegram_id}/add-key")
async def add_key_submit(request: Request, telegram_id: int, 
                         tariff_id: int = Form(...),
                         days: int = Form(...)):
    if not check_auth(request):
        return RedirectResponse("/")
    
    from services import vpn_service
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT name, traffic_gb, ip_limit FROM tariffs WHERE id = ?', (tariff_id,))
    tariff = c.fetchone()
    
    if not tariff:
        conn.close()
        return RedirectResponse(f"/users/{telegram_id}?error=Тариф не найден", status_code=302)
    
    tariff_name, traffic_gb, ip_limit = tariff
    
    result = await vpn_service.create_subscription(
        telegram_id=telegram_id,
        tariff_id=tariff_id,
        days=days,
        traffic_gb=traffic_gb or 0,
        ip_limit=ip_limit or 3
    )
    
    conn.close()
    
    if result['success']:
        log_admin_action(None, 'add_key', f'Добавлен ключ для {telegram_id}, тариф: {tariff_name}')
        return RedirectResponse(f"/users/{telegram_id}?success=Ключ добавлен", status_code=302)
    else:
        return RedirectResponse(f"/users/{telegram_id}?error={result.get('error', 'Ошибка создания')}", status_code=302)

# ============ УДАЛЕНИЕ КЛЮЧА ============

@users_router.post("/users/{telegram_id}/delete-key/{sub_id}")
async def user_delete_key(request: Request, telegram_id: int, sub_id: int):
    """Fail closed until deletion can be scoped to verified vpn4us ownership.

    The old implementation could target the wrong server, silently fail on
    3x-ui and still delete the subscription database record.
    """
    if not check_auth(request):
        return RedirectResponse("/")
    return RedirectResponse(
        f"/users/{telegram_id}?error=Удаление+через+панель+временно+недоступно",
        status_code=302,
    )
