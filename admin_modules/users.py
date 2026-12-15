"""Модуль управления пользователями"""
from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
import asyncio
import sqlite3
from admin_user_list import load_users, user_list_query, user_summary, set_user_block
from datetime import datetime
from manual_key_terms import admin_tariffs
from web_key_issue import IssuePreviews, prepare, issue
from contextlib import closing
import logging

key_previews = IssuePreviews()
edit_previews = IssuePreviews()
from admin_broadcast import Previews as RemovalPreviews
removal_previews = RemovalPreviews()
LOG = logging.getLogger(__name__)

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
    context["block_csrf"]=removal_previews.csrf(request.cookies["session_id"])
    return templates.TemplateResponse("users.html", {"request": request, **context})


@users_router.post("/users/toggle-block/{telegram_id}")
async def toggle_block_user(request: Request, telegram_id: int, csrf: str=Form(""), expected: str=Form("")):
    if not check_auth(request):
        return RedirectResponse("/")
    if not removal_previews.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    if expected not in ("0","1"):
        return PlainTextResponse("Откройте список заново",status_code=409)
    try:
        blocked=await asyncio.to_thread(set_user_block,DB_PATH,telegram_id,expected=="0",expected=expected=="1")
    except ValueError as exc:
        return PlainTextResponse(str(exc),status_code=409)
    log_admin_action(None,'toggle_block',f'Пользователь {telegram_id}: блокировка={int(blocked)}')
    params = request.query_params
    back = user_list_query(params.get("status"), params.get("month"), params.get("q"), params.get("page"))
    return RedirectResponse("/users?" + back, status_code=303)

@users_router.get("/users/{telegram_id}")
async def user_detail(request: Request, telegram_id: int):
    if not check_auth(request):
        return RedirectResponse("/")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    user = user_summary(conn,telegram_id)

    if not user:
        conn.close()
        return RedirectResponse("/users")

    from admin_key_removal import visible_clause
    c.execute(f'''
        SELECT s.id, t.name, s.xui_email, s.end_date, s.is_active,
               s.xui_client_uid, t.price_rub, t.duration_days,
               CASE WHEN s.is_active=1 AND (s.end_date='' OR datetime(s.end_date)>datetime('now')) THEN 'active'
                    WHEN datetime(s.end_date)<=datetime('now') THEN 'expired' ELSE 'inactive' END
        FROM subscriptions s JOIN tariffs t ON s.tariff_id = t.id
        WHERE s.telegram_id = ? AND {visible_clause(conn)} ORDER BY s.end_date DESC
    ''', (telegram_id,))
    subscriptions = c.fetchall()

    c.execute('''
        SELECT id, amount_rub, status, created_at
        FROM payments WHERE telegram_id = ?
        ORDER BY created_at DESC LIMIT 20
    ''', (telegram_id,))
    payments = c.fetchall()

    tariffs = admin_tariffs(conn)
    conn.close()

    return templates.TemplateResponse("user_detail.html", {
        "request": request,
        "user": user,
        "subscriptions": subscriptions,
        "list_query": user_list_query(request.query_params.get("status"), request.query_params.get("month"),
                                      request.query_params.get("q"), request.query_params.get("page")),
        "payments": payments,
        "tariffs": tariffs,
        "csrf": key_previews.csrf(request.cookies["session_id"]),
        "now": datetime.now().isoformat()
    })

# ============ ДОБАВЛЕНИЕ КЛЮЧА ============

def key_form_values(form):
    """Retain bounded, untrusted text for rendering only; never authorize issuance."""
    result={}
    for name,limit in (("tariff_id",20),("days",20),("traffic_gb",30),("ip_limit",20),("device_limit",20)):
        value=form.get(name,"")
        result[name]=value[:limit] if isinstance(value,str) else ""
    return result


def key_issue_page(request, telegram_id, *, plan=None, token=None, error=None, status=200, values=None):
    with closing(sqlite3.connect(DB_PATH)) as db:
        tariffs = admin_tariffs(db)
    return templates.TemplateResponse("add_key.html", {
        "request": request, "telegram_id": telegram_id, "tariffs": tariffs,
        "csrf": key_previews.csrf(request.cookies["session_id"]),
        "plan": plan, "confirm_token": token, "error": error, "values": values or {},
    }, status_code=status, headers={"Cache-Control": "no-store"})


@users_router.get("/users/{telegram_id}/add-key")
async def add_key_page(request: Request, telegram_id: int):
    if not check_auth(request):
        return RedirectResponse("/", status_code=303)
    return key_issue_page(request, telegram_id)


@users_router.post("/users/{telegram_id}/add-key")
async def add_key_submit(request: Request, telegram_id: int):
    if not check_auth(request):
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    session = request.cookies["session_id"]
    if not key_previews.check(session, form.get("csrf", "")):
        return PlainTextResponse("Invalid CSRF token", status_code=403)
    try:
        # Empty values are invalid: only explicit zero or /skip means unlimited.
        tariff_id = int(str(form.get("tariff_id", "")))
        plan = prepare(DB_PATH, telegram_id, tariff_id, str(form.get("days", "")),
                       str(form.get("traffic_gb", "")), str(form.get("ip_limit", "/skip")),devices=str(form.get("device_limit", "/skip")))
        token = key_previews.create(session, plan)
    except (ValueError, TypeError, OverflowError):
        return key_issue_page(request, telegram_id,
                              error="Проверьте пользователя, тариф и введённые параметры.",
                              status=400, values=key_form_values(form))
    return key_issue_page(request, telegram_id, plan=plan, token=token)


async def notify_key_recipient(telegram_id, plan, result):
    from aiogram import Bot
    from database import get_setting
    from encryption import decrypt
    from web_key_issue import notify_recipient
    bot = None
    try:
        if plan[0] != telegram_id:
            return False
        from bot_icons import attach_icon_skin
        bot = attach_icon_skin(Bot(token=decrypt(get_setting("bot_token"))))
        return await notify_recipient(bot, plan, result)
    except Exception as exc:
        LOG.warning("Manual grant delivery unconfirmed: %s", type(exc).__name__)
        return False
    finally:
        if bot is not None:
            try:
                await bot.session.close()
            except Exception:
                pass


@users_router.post("/users/{telegram_id}/add-key/confirm")
async def add_key_confirm(request: Request, telegram_id: int):
    if not check_auth(request):
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    session = request.cookies["session_id"]
    if not key_previews.check(session, form.get("csrf", "")):
        return PlainTextResponse("Invalid CSRF token", status_code=403)
    try:
        plan = key_previews.take(session, form.get("confirm_token", ""), telegram_id)
    except ValueError:
        return key_issue_page(request, telegram_id,
                              error="Подтверждение устарело. Создайте новый предпросмотр.",
                              status=409)
    if form.get("revise")=="yes":
        owner,tariff,terms=plan
        days,traffic,ip=terms[:3]
        return key_issue_page(request,telegram_id,values={
            "tariff_id":str(tariff[0]),"days":str(days),
            "traffic_gb":str(traffic),"ip_limit":str(ip),**({"device_limit":str(terms[3])} if len(terms)==4 else {})})
    from services import vpn_service
    try:
        result = await issue(DB_PATH, plan, vpn_service)
        if not result.get("success"):
            raise ValueError("Issuance not confirmed")
    except Exception as exc:
        LOG.warning("Manual grant requires review: %s", type(exc).__name__)
        return key_issue_page(request, telegram_id,
                              error="Выдача не подтверждена. Проверьте журнал выдачи перед повтором.",
                              status=409)
    log_admin_action(None, "add_key", f"Выдан ключ {(result.get('email') or 'без имени').removeprefix('user_')} пользователю {telegram_id}")
    delivered = await notify_key_recipient(telegram_id, plan, result)
    message = "Ключ добавлен" if delivered else "Ключ добавлен; уведомление не подтверждено"
    from urllib.parse import urlencode
    return RedirectResponse(f"/users/{telegram_id}?" + urlencode({"success": f"{message} · {(result.get('email') or 'без имени').removeprefix('user_')}"}), status_code=303)


# ============ ИЗМЕНЕНИЕ ПАРАМЕТРОВ КЛЮЧА ============

def key_edit_page(request, telegram_id, sub_id, *, snapshot=None, plan=None, token=None, error=None, status=200, values=None):
    return templates.TemplateResponse("edit_key.html", {
        "request": request, "telegram_id": telegram_id, "sub_id": sub_id,
        "csrf": edit_previews.csrf(request.cookies["session_id"]),
        "snapshot": snapshot, "plan": plan, "confirm_token": token, "error": error, "values": values or {},
    }, status_code=status, headers={"Cache-Control": "no-store"})


@users_router.get("/users/{telegram_id}/keys/{sub_id}/edit")
async def edit_key_page(request: Request, telegram_id: int, sub_id: int):
    if not check_auth(request):
        return RedirectResponse("/", status_code=303)
    from admin_key_edit import read
    from xui_client import XUIClient
    try:
        snapshot = await asyncio.to_thread(read, DB_PATH, sub_id, telegram_id, XUIClient)
    except Exception as exc:
        LOG.warning("Key edit unavailable: %s", type(exc).__name__)
        return key_edit_page(request, telegram_id, sub_id, error="Редактирование недоступно: нужна сверка ключа, версии панели и незавершённых операций.", status=409)
    return key_edit_page(request, telegram_id, sub_id, snapshot=snapshot)


@users_router.post("/users/{telegram_id}/keys/{sub_id}/edit")
async def edit_key_preview(request: Request, telegram_id: int, sub_id: int):
    if not check_auth(request):
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    session = request.cookies["session_id"]
    if not edit_previews.check(session, form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token", status_code=403)
    from admin_key_edit import read, prepare
    from xui_client import XUIClient
    snapshot=None
    try:
        snapshot = await asyncio.to_thread(read, DB_PATH, sub_id, telegram_id, XUIClient)
        if form.get("fingerprint") != snapshot["fingerprint"]:
            raise ValueError("Stale form")
    except Exception as exc:
        LOG.warning("Key edit snapshot rejected: %s",type(exc).__name__)
        return key_edit_page(request,telegram_id,sub_id,error="Состояние ключа изменилось или не подтверждено. Откройте форму заново.",status=409)
    try:
        plan = prepare(snapshot, str(form.get("days","")), str(form.get("traffic_gb","")), str(form.get("ip_limit","")))
        token = edit_previews.create(session, (telegram_id, sub_id, plan))
    except (ValueError,TypeError,OverflowError):
        return key_edit_page(request,telegram_id,sub_id,snapshot=snapshot,
            values=key_form_values(form),error="Проверьте введённые параметры.",status=400)
    return key_edit_page(request,telegram_id,sub_id,snapshot=snapshot,plan=plan,token=token)


@users_router.post("/users/{telegram_id}/keys/{sub_id}/edit/confirm")
async def edit_key_confirm(request: Request, telegram_id: int, sub_id: int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not edit_previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from admin_key_edit import apply
    from xui_client import XUIClient
    try:
        _, target_id, plan=edit_previews.take(session,form.get("confirm_token",""),telegram_id)
        if target_id!=sub_id:
            raise ValueError("Key changed")
        if form.get("revise")=="yes":
            return key_edit_page(request,telegram_id,sub_id,snapshot=plan["snapshot"],values={
                "days":"/skip" if plan["issued_days"] is None else str(plan["issued_days"]),
                "traffic_gb":str(plan["traffic_gb"]),"ip_limit":str(plan["ip_limit"])})
        result=await asyncio.to_thread(apply,DB_PATH,plan,XUIClient)
    except Exception as exc:
        LOG.warning("Key edit rejected: %s",type(exc).__name__)
        return key_edit_page(request,telegram_id,sub_id,error="Изменение не выполнено. Проверьте состояние ключа.",status=409)
    if result=="review":
        return key_edit_page(request,telegram_id,sub_id,error="Изменение требует сверки. Повтор и продление заблокированы до проверки журнала.",status=409)
    if result=="done":
        log_admin_action(None,"edit_key",f"Изменены параметры ключа {plan['snapshot']['email'].removeprefix('user_')} пользователя {telegram_id}")
    from urllib.parse import urlencode
    return RedirectResponse(f"/users/{telegram_id}?"+urlencode({"success":"Параметры сохранены" if result=="done" else "Изменений нет"}),status_code=303)


# ============ УДАЛЕНИЕ КЛЮЧА ============

def removal_redirect(telegram_id, message, *, success=False):
    from urllib.parse import urlencode
    return RedirectResponse(f"/users/{telegram_id}?"+urlencode({"success" if success else "error":message}),status_code=303)


@users_router.get("/users/{telegram_id}/delete-key/{sub_id}")
async def user_delete_key_preview(request: Request, telegram_id: int, sub_id: int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from admin_key_removal import preview
    try:
        expected=await asyncio.to_thread(preview,DB_PATH,sub_id,telegram_id)
        session=request.cookies["session_id"]
        token=removal_previews.create(session,expected,"remove",sub_id,telegram_id)
    except Exception:
        return removal_redirect(telegram_id,"Ключ не найден или требует сверки.")
    return templates.TemplateResponse("delete_key.html",{
        "request":request,"telegram_id":telegram_id,"sub_id":sub_id,
        "key_name":expected[0]["xui_email"].removeprefix("user_"),
        "csrf":removal_previews.csrf(session),"token":token,
    },headers={"Cache-Control":"no-store"})


@users_router.post("/users/{telegram_id}/delete-key/{sub_id}")
async def user_delete_key(request: Request, telegram_id: int, sub_id: int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not removal_previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from admin_key_removal import remove
    from xui_client import XUIClient
    try:
        expected,kind,sid,owner=removal_previews.take(session,form.get("token",""))
        if (kind,sid,owner)!=("remove",sub_id,telegram_id):
            raise ValueError("Invalid deletion target")
        result=await asyncio.to_thread(remove,DB_PATH,sid,owner,expected,XUIClient)
    except Exception:
        return removal_redirect(telegram_id,"Удаление не подтверждено. Проверьте ключ и незавершённые операции.")
    if result in ("done","absent"):
        log_admin_action(None,"remove_key",f"Удалён ключ {sub_id} пользователя {telegram_id}")
        return removal_redirect(telegram_id,"Ключ удалён. История платежей сохранена.",success=True)
    return removal_redirect(telegram_id,"Удаление требует сверки. Не повторяйте операцию до проверки.")


balance_previews=IssuePreviews()


def balance_page(request,telegram_id,*,plan=None,token=None,error=None,status=200):
    return templates.TemplateResponse("balance_adjust.html",{
        "request":request,"telegram_id":telegram_id,"plan":plan,"confirm_token":token,
        "error":error,"csrf":balance_previews.csrf(request.cookies["session_id"])},
        status_code=status,headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


@users_router.get("/users/{telegram_id}/balance-adjust")
async def balance_adjust_page(request:Request,telegram_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    return balance_page(request,telegram_id)


@users_router.post("/users/{telegram_id}/balance-adjust")
async def balance_adjust_preview(request:Request,telegram_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not balance_previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from web_balance_adjust import prepare
    try:
        plan=await asyncio.to_thread(prepare,DB_PATH,session,telegram_id,form.get("action"),form.get("amount"))
        token=balance_previews.create(session,plan)
    except (ValueError,TypeError):
        return balance_page(request,telegram_id,error="Проверьте сумму, пользователя и доступный баланс.",status=400)
    return balance_page(request,telegram_id,plan=plan,token=token)


@users_router.post("/users/{telegram_id}/balance-adjust/confirm")
async def balance_adjust_confirm(request:Request,telegram_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not balance_previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    try:
        plan=balance_previews.take(session,form.get("confirm_token",""),telegram_id)
    except ValueError:
        return balance_page(request,telegram_id,error="Подтверждение устарело.",status=409)
    if form.get("confirm")!="yes":
        return balance_page(request,telegram_id)
    from web_balance_adjust import apply
    try:
        balance,changed=await asyncio.to_thread(apply,DB_PATH,session,plan)
    except ValueError:
        return balance_page(request,telegram_id,error="Баланс или условия изменились. Создайте новый предпросмотр.",status=409)
    except Exception as exc:
        LOG.warning("Web balance adjustment requires review: %s",type(exc).__name__)
        return balance_page(request,telegram_id,error="Результат не подтверждён. Проверьте историю баланса перед повтором.",status=409)
    if changed:
        log_admin_action(plan[1],"balance_adjust",f"Пользователь {telegram_id}: {plan[4]} коп.")
    from urllib.parse import urlencode
    return RedirectResponse(f"/users/{telegram_id}?"+urlencode({"success":"Баланс изменён" if changed else "Операция уже учтена"}),status_code=303)


@users_router.get("/users/{telegram_id}/keys/{sub_id}/diagnostics",response_class=HTMLResponse)
async def key_diagnostics_page(request:Request,telegram_id:int,sub_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from key_diagnostics import facts
    try:
        await asyncio.to_thread(facts,DB_PATH,telegram_id,sub_id)
    except LookupError:
        return PlainTextResponse("Ключ не найден",status_code=404)
    return templates.TemplateResponse("key_diagnostics.html",{"request":request,"owner":telegram_id,
        "sid":sub_id,"csrf":key_previews.csrf(request.cookies["session_id"]),"result":None},
        headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


@users_router.post("/users/{telegram_id}/keys/{sub_id}/diagnostics",response_class=HTMLResponse)
async def key_diagnostics_run(request:Request,telegram_id:int,sub_id:int,csrf:str=Form("")):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    if not key_previews.check(request.cookies["session_id"],csrf):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from key_diagnostics import diagnose,LOCK
    if LOCK.locked():
        return PlainTextResponse("Диагностика уже выполняется",status_code=429)
    try:
        async with LOCK:
            result=await diagnose(DB_PATH,telegram_id,sub_id)
    except LookupError:
        return PlainTextResponse("Ключ не найден",status_code=404)
    except Exception as exc:
        LOG.warning("Key diagnostics unavailable: %s",type(exc).__name__)
        return PlainTextResponse("Диагностика недоступна",status_code=503)
    return templates.TemplateResponse("key_diagnostics.html",{"request":request,"owner":telegram_id,
        "sid":sub_id,"csrf":key_previews.csrf(request.cookies["session_id"]),"result":result},
        headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})

# ============ ЛИМИТ УСТРОЙСТВ ============

device_previews = IssuePreviews()

def device_limit_page(request,telegram_id,sub_id,*,view=None,plan=None,token=None,error=None,notice=None,status=200):
    return templates.TemplateResponse("device_limit.html",{
        "request":request,"telegram_id":telegram_id,"sub_id":sub_id,"view":view,
        "plan":plan,"confirm_token":token,"error":error,"notice":notice,
        "csrf":device_previews.csrf(request.cookies["session_id"])
    },status_code=status,headers={"Cache-Control":"no-store"})


@users_router.get("/users/{telegram_id}/keys/{sub_id}/devices")
async def device_limit_get(request:Request,telegram_id:int,sub_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from device_migration import limit_view
    try:
        view=await asyncio.to_thread(limit_view,DB_PATH,sub_id,telegram_id)
    except Exception as exc:
        LOG.warning("Device limit preview held: %s",type(exc).__name__)
        return device_limit_page(request,telegram_id,sub_id,error="Ключ требует проверки или не подходит для изменения лимита.",status=409)
    return device_limit_page(request,telegram_id,sub_id,view=view)


@users_router.post("/users/{telegram_id}/keys/{sub_id}/devices")
async def device_limit_prepare(request:Request,telegram_id:int,sub_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not device_previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from device_migration import limit_view,prepare_limit
    try:
        view=await asyncio.to_thread(limit_view,DB_PATH,sub_id,telegram_id)
        if form.get("fingerprint")!=view["fingerprint"]:
            raise ValueError("Stale form")
        plan=prepare_limit(view,form.get("limit"))
        token=device_previews.create(session,(telegram_id,sub_id,plan))
    except Exception as exc:
        LOG.warning("Device limit form held: %s",type(exc).__name__)
        return device_limit_page(request,telegram_id,sub_id,error="Лимит не изменён. Проверьте условия и откройте форму заново.",status=409)
    return device_limit_page(request,telegram_id,sub_id,view=view,plan=plan,token=token)


@users_router.post("/users/{telegram_id}/keys/{sub_id}/devices/confirm")
async def device_limit_confirm(request:Request,telegram_id:int,sub_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not device_previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    from device_migration import apply_lab_plan,limit_view
    try:
        _,target_id,plan=device_previews.take(session,form.get("confirm_token",""),telegram_id)
        if target_id!=sub_id or plan["sid"]!=sub_id or plan["owner"]!=telegram_id:
            raise ValueError("Wrong target")
        if plan["old"]>0 and plan["desired"]<plan["old"] and form.get("pause_confirm")!="yes":
            raise ValueError("Pause acknowledgement missing")
        view=await asyncio.to_thread(limit_view,DB_PATH,sub_id,telegram_id)
        if view.get("production"):
            from device_rollout_apply import apply_stable_plan
            result=await asyncio.to_thread(apply_stable_plan,DB_PATH,plan)
        elif view["lab"]:
            result=await asyncio.to_thread(apply_lab_plan,DB_PATH,plan)
        else:
            raise ValueError("Edit unavailable")
        if result!="done":
            return device_limit_page(request,telegram_id,sub_id,error="Результат требует сверки. Повтор заблокирован.",status=409)
    except Exception as exc:
        LOG.warning("Device limit confirmation held: %s",type(exc).__name__)
        return device_limit_page(request,telegram_id,sub_id,error="Не удалось подтвердить изменение. Проверьте текущий лимит и журнал.",status=409)
    log_admin_action(None,"device_limit" if view.get("production") else "device_limit_lab",f"Ключ {sub_id}, лимит {plan['old']} → {plan['desired']}")
    return RedirectResponse(f"/users/{telegram_id}/keys/{sub_id}/devices",status_code=303)
