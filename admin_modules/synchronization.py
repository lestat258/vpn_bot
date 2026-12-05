"""Authenticated synchronization dashboard, with session-bound one-use previews."""
import asyncio
import json
from fastapi import APIRouter,Request
from fastapi.responses import RedirectResponse,PlainTextResponse
from fastapi.templating import Jinja2Templates
from runtime_config import DB_PATH,TEMPLATE_DIR
from .auth import check_auth,log_admin_action
from admin_broadcast import Previews
import sync_admin as service

sync_router=APIRouter(tags=["synchronization"])
templates=Jinja2Templates(directory=TEMPLATE_DIR)
templates.env.filters["sync_label"]=service.label
previews=Previews()


def page(request,*,message=None,confirmation=None,status=200,orphans=None):
    return templates.TemplateResponse("synchronization.html",{
        "request":request,"data":service.overview(DB_PATH),
        "csrf":previews.csrf(request.cookies["session_id"]),
        "message":message,"confirmation":confirmation,"orphans":orphans,
    },status_code=status,headers={"Cache-Control":"no-store"})


@sync_router.get("/synchronization")
async def synchronization_page(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    return page(request)


@sync_router.post("/synchronization/action")
async def synchronization_action(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    action=form.get("action")
    try:
        if action=="scan_orphans":
            from orphan_key_removal import candidate_list
            rows=await asyncio.to_thread(candidate_list,DB_PATH)
            return page(request,orphans=rows)
        if action in ("scan_sync","scan_archive"):
            report=await asyncio.to_thread(service.scan,DB_PATH,action.removeprefix("scan_"))
            return page(request,message=service.label(report["status"]))
        if action=="settings":
            before=service.current(DB_PATH)
            values=service.validate({k:str(form.get(k,"")) for k in service.DEFAULTS})
            if json.loads(str(form.get("expected","")))!=before:
                raise ValueError("Настройки изменились")
            plan={"action":"settings","before":before,"values":values}
            summary="Сохранить настройки планировщиков. Автоматические записи в панель возможны только при активированных серверных защитных переключателях."
        elif action=="orphan":
            plan=await asyncio.to_thread(service.orphan_preview,DB_PATH,str(form.get("fingerprint","")))
            summary=service.describe(plan)
            from orphan_key_removal import activated
            if not activated():
                return page(request,message=summary+"\n\nРучное удаление не разрешено на сервере. Ключ не удалён.")
        elif action=="push":
            plan=await asyncio.to_thread(service.push_preview,DB_PATH)
            summary=service.describe(plan)
            if not plan["plans"]:
                return page(request,message=summary)
        elif action=="batch_recover":
            plan=await asyncio.to_thread(service.batch_preview,DB_PATH)
            summary=service.describe(plan)
            if not plan["plans"]:
                return page(request,message=summary)
        else:
            plan=await asyncio.to_thread(service.preview,DB_PATH,action,int(str(form.get("sid",""))))
            summary=service.describe(plan)
        token=previews.create(session,plan,None,None,None)
        return page(request,confirmation={"token":token,"summary":summary,"plan":plan if action=="settings" else None})
    except Exception:
        return page(request,message="Операция недоступна: проверьте параметры, принадлежность ключа и состояние панели.",status=409)


@sync_router.post("/synchronization/confirm")
async def synchronization_confirm(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    session=request.cookies["session_id"]
    if not previews.check(session,form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    try:
        plan,*_=previews.take(session,form.get("token",""))
        if plan["action"]=="settings":
            result=await asyncio.to_thread(service.change,DB_PATH,plan["values"],plan["before"])
        else:
            result=await asyncio.to_thread(service.apply,DB_PATH,plan)
        log_admin_action(None,"synchronization",f"{plan['action']} / {plan.get('sid','settings')} / {result}")
        msg={"SETTINGS_SAVED":"Настройки сохранены","EXPIRY_REPAIRED":"Срок исправлен","ARCHIVED":"Ключ архивирован",
             "EXPIRY_DIFFERS":"Запись в панель выключена","WOULD_ARCHIVE":"Очистка выключена"}.get(result,service.label(result))
        return page(request,message=msg)
    except Exception:
        return page(request,message="Подтверждение устарело или операция требует проверки. Не повторяйте неподтверждённое изменение.",status=409)
