from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi.responses import RedirectResponse
"""Модуль управления промокодами и достижениями"""
import json
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import sqlite3
from contextlib import closing
from admin_broadcast import Previews
from promo_first_purchase import policy_for,overview,create_restricted,set_active

from .auth import check_auth, log_admin_action

promocodes_router = APIRouter(tags=["promocodes"])
from date_display import display_date,display_utc_msk
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)
templates.env.filters['display_date'] = display_date
templates.env.filters['display_utc_msk'] = display_utc_msk
promo_csrf=Previews()

@promocodes_router.get("/promocodes", response_class=HTMLResponse)
async def promocodes_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, code, discount_percent, discount_amount, valid_until, max_uses, used_count, trigger_type, is_active FROM promocodes WHERE trigger_type = "manual" ORDER BY created_at DESC')
    promocodes = c.fetchall()
    tariffs,first_purchase=overview(conn)
    conn.close()
    return templates.TemplateResponse("promocodes.html", {"request": request, "promocodes": promocodes,
        "first_purchase":first_purchase,"monthly_tariffs":tariffs,
        "promo_csrf":promo_csrf.csrf(request.cookies["session_id"])},
        headers={"Cache-Control":"no-store"})

@promocodes_router.post("/promocodes/add")
async def add_promocode(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    form = await request.form()
    code = form.get('code', '').strip().upper()
    if not code:
        return RedirectResponse("/promocodes?error=Введите код промокода", status_code=302)
    trigger_type = form.get('trigger_type', 'manual')
    if trigger_type != 'manual':
        return RedirectResponse("/promocodes?error=Доступны только ручные промокоды", status_code=303)
    trigger_params = {}
    discount_percent = int(form.get('discount_percent', 0) or 0)
    discount_amount = float(form.get('discount_amount', 0) or 0)
    valid_until = form.get('valid_until') or None
    max_uses = int(form.get('max_uses', 1) or 1)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""INSERT INTO promocodes
                 (code, discount_percent, discount_amount, valid_until, max_uses, trigger_type, trigger_params, is_active)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
              (code, discount_percent, discount_amount, valid_until, max_uses, trigger_type,
               json.dumps(trigger_params) if trigger_params else '{}', 1))
    conn.commit()
    conn.close()
    log_admin_action(None, 'add_promocode', f'Добавлен промокод: {code} (тип: {trigger_type})')
    return RedirectResponse("/promocodes?saved=1", status_code=302)

@promocodes_router.post("/promocodes/delete/{promocode_id}")
async def delete_promocode(request: Request, promocode_id: int):
    if not check_auth(request):
        return RedirectResponse("/")
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT code FROM promocodes WHERE id = ? AND trigger_type = "manual"', (promocode_id,))
    promo = c.fetchone()
    if not promo:
        conn.close()
        return RedirectResponse("/promocodes?error=Промокод не найден", status_code=302)
    if policy_for(conn,promocode_id) is not None:
        conn.close()
        return RedirectResponse("/promocodes?error=Для промокода первой покупки доступно только отключение",status_code=303)
    c.execute('DELETE FROM promocode_uses WHERE promocode_id = ?', (promocode_id,))
    c.execute('DELETE FROM promocodes WHERE id = ? AND trigger_type = "manual"', (promocode_id,))
    conn.commit()
    conn.close()
    log_admin_action(None, 'delete_promocode', f'Удалён промокод: {promo[0]} (ID: {promocode_id})')
    return RedirectResponse("/promocodes?deleted=1", status_code=302)

@promocodes_router.get("/promocodes/edit/{promocode_id}", response_class=HTMLResponse)
async def edit_promocode_page(request: Request, promocode_id: int):
    if not check_auth(request):
        return RedirectResponse("/")
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, code, discount_percent, discount_amount, valid_until, max_uses, used_count, trigger_type, is_active, created_at FROM promocodes WHERE id = ? AND trigger_type = "manual"', (promocode_id,))
    promo = c.fetchone()
    restricted=policy_for(conn,promocode_id) is not None
    conn.close()
    if restricted:
        return RedirectResponse("/promocodes?error=Условия промокода первой покупки неизменяемы",status_code=303)
    if not promo:
        return RedirectResponse("/promocodes?error=Промокод не найден", status_code=302)
    return templates.TemplateResponse("edit_promocode.html", {"request": request, "promo": promo, "saved": request.query_params.get('saved') == '1'})

@promocodes_router.post("/promocodes/edit/{promocode_id}")
async def edit_promocode(request: Request, promocode_id: int,
                         discount_percent: int = Form(...),
                         discount_amount: float = Form(...),
                         max_uses: int = Form(...),
                         valid_until: str = Form(None),
                         is_active: int = Form(...)):
    if not check_auth(request):
        return RedirectResponse("/")
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT code FROM promocodes WHERE id = ? AND trigger_type = "manual"', (promocode_id,))
    promo = c.fetchone()
    if not promo:
        conn.close()
        return RedirectResponse("/promocodes?error=Промокод не найден", status_code=302)
    if policy_for(conn,promocode_id) is not None:
        conn.close()
        return RedirectResponse("/promocodes?error=Условия промокода первой покупки неизменяемы",status_code=303)
    c.execute('''
        UPDATE promocodes
        SET discount_percent = ?,
            discount_amount = ?,
            max_uses = ?,
            valid_until = ?,
            is_active = ?
        WHERE id = ?
    ''', (discount_percent, discount_amount, max_uses, valid_until if valid_until else None, is_active, promocode_id))
    conn.commit()
    conn.close()
    log_admin_action(None, 'edit_promocode', f'Изменён промокод ID: {promocode_id}')
    return RedirectResponse(f"/promocodes/edit/{promocode_id}?saved=1", status_code=302)

# Legacy links cannot create or enable achievements.
@promocodes_router.get("/achievements")
async def achievements_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    return RedirectResponse("/promocodes", status_code=303)


@promocodes_router.post("/achievements/toggle/{promo_id}")
async def achievement_toggle(request: Request, promo_id: int):
    if not check_auth(request):
        return RedirectResponse("/")
    return RedirectResponse("/promocodes", status_code=303)


@promocodes_router.post("/promocodes/first-purchase/add")
async def add_first_purchase(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from fastapi.responses import PlainTextResponse
    from urllib.parse import urlencode
    from .broadcast import bounded_form_request
    bounded=await bounded_form_request(request,limit=8192)
    async with bounded.form(max_files=0,max_fields=7) as form:
        if not promo_csrf.check(request.cookies["session_id"],form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
        try:
            import asyncio
            pid=await asyncio.to_thread(create_restricted,DB_PATH,str(form.get("code","")),
                int(str(form.get("tariff_id","0"))),int(str(form.get("discount_percent","0") or "0")),
                str(form.get("discount_amount","0") or "0"),int(str(form.get("max_uses","0"))),
                str(form.get("valid_until","")))
        except (ValueError,TypeError) as exc:
            return RedirectResponse("/promocodes?"+urlencode({"error":str(exc)}),status_code=303)
    log_admin_action(None,"create_first_purchase",f"Неактивный промокод #{pid}")
    return RedirectResponse("/promocodes?saved=1",status_code=303)


@promocodes_router.post("/promocodes/first-purchase/{promo_id}/status")
async def first_purchase_status(request:Request,promo_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from fastapi.responses import PlainTextResponse
    from urllib.parse import urlencode
    from .broadcast import bounded_form_request
    bounded=await bounded_form_request(request,limit=8192)
    async with bounded.form(max_files=0,max_fields=2) as form:
        if not promo_csrf.check(request.cookies["session_id"],form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
        enabled=form.get("enabled")
        if enabled not in ("0","1"):
            return PlainTextResponse("Invalid status",status_code=400)
    try:
        import asyncio
        await asyncio.to_thread(set_active,DB_PATH,promo_id,enabled=="1")
    except ValueError as exc:
        return RedirectResponse("/promocodes?"+urlencode({"error":str(exc)}),status_code=303)
    log_admin_action(None,"first_purchase_status",f"Промокод #{promo_id}: {enabled}")
    return RedirectResponse("/promocodes",status_code=303)
