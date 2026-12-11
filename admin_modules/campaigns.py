"""Authenticated campaign constructor and explicitly confirmed lifecycle."""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from runtime_config import DB_PATH, TEMPLATE_DIR
from .auth import check_auth, log_admin_action
from admin_broadcast import Previews
from marketing_campaigns import (AUDIENCES, SOURCES, create, add_source, overview,
    edit,duplicate,delete_draft,source_remove,change_state)

campaigns_router=APIRouter(tags=["campaigns"])
templates=Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)
csrf=Previews()

def page(request,*,error=None,status=200,form=None,edit_id=None):
    tariffs,campaigns=overview(DB_PATH)
    if edit_id is None:
        raw=request.query_params.get("edit","")
        edit_id=int(raw) if raw.isascii() and raw.isdigit() and len(raw)<=10 else None
    editing=next((c for c in campaigns if c["id"]==edit_id and c["state"]=="draft"),None)
    if editing and form is None:
        form={key:str(editing[key]) if editing[key] is not None else "" for key in
            ("title","description","start","end","tariff_id","bonus_days","discount_percent","audience","max_uses","allow_renewals")}
        form["offer_type"]="discount" if editing["discount_percent"] else "bonus"
    return templates.TemplateResponse("campaigns.html",{
        "request":request,"tariffs":tariffs,"campaigns":campaigns,
        "audiences":AUDIENCES,"sources":SOURCES,"csrf":csrf.csrf(request.cookies["session_id"]),
        "error":error,"form":form or {},"editing":editing
    },status_code=status,headers={"Cache-Control":"no-store"})

@campaigns_router.get("/campaigns",response_class=HTMLResponse)
async def campaigns_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    return page(request)

@campaigns_router.post("/campaigns/create")
async def create_campaign(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    if not csrf.check(request.cookies["session_id"],form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    fields={key:str(form.get(key,"")) for key in ("title","description","start","end","tariff_id","bonus_days","discount_percent","offer_type","audience","max_uses","allow_renewals")}
    try:
        ident=create(DB_PATH,**fields)
    except ValueError as exc:
        return page(request,error=str(exc),status=400,form=fields)
    log_admin_action(None,"campaign_draft_created",f"Черновик акции #{ident}")
    return RedirectResponse("/campaigns?saved=1",status_code=303)

@campaigns_router.post("/campaigns/{campaign_id}/sources")
async def create_source(request: Request,campaign_id: int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    if not csrf.check(request.cookies["session_id"],form.get("csrf","")):
        return PlainTextResponse("Invalid CSRF token",status_code=403)
    try:
        add_source(DB_PATH,campaign_id,str(form.get("kind","")),str(form.get("label","")))
    except ValueError as exc:
        return page(request,error=str(exc),status=400)
    log_admin_action(None,"campaign_source_created",f"Источник черновика #{campaign_id}")
    return RedirectResponse("/campaigns?source=1",status_code=303)


@campaigns_router.post("/campaigns/{campaign_id}/action")
async def manage_campaign(request:Request,campaign_id:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from .broadcast import bounded_form_request
    bounded=await bounded_form_request(request,limit=16384)
    async with bounded.form(max_files=0,max_fields=16) as form:
        if not csrf.check(request.cookies["session_id"],form.get("csrf","")):
            return PlainTextResponse("Invalid CSRF token",status_code=403)
        action=str(form.get("action",""))
        expected=str(form.get("revision",""))
        fields={key:str(form.get(key,"")) for key in
            ("title","description","start","end","tariff_id","bonus_days","discount_percent","offer_type","audience","max_uses","allow_renewals")}
        try:
            if action=="edit":
                edit(DB_PATH,campaign_id,expected,**fields)
            elif action=="duplicate":
                ident=duplicate(DB_PATH,campaign_id,expected)
                log_admin_action(None,"campaign_duplicate",f"Копия акции #{campaign_id} → #{ident}")
                return RedirectResponse(f"/campaigns?edit={ident}",status_code=303)
            elif action=="delete":
                if form.get("confirm")!="yes":
                    raise ValueError("Подтвердите удаление черновика")
                delete_draft(DB_PATH,campaign_id,expected)
            elif action=="remove_source":
                if form.get("confirm")!="yes":
                    raise ValueError("Подтвердите удаление источника")
                source_remove(DB_PATH,campaign_id,expected,str(form.get("source_code","")))
            elif action in ("active","paused","ended"):
                if form.get("confirm")!="yes":
                    raise ValueError("Подтвердите изменение статуса")
                change_state(DB_PATH,campaign_id,expected,action)
            else:
                raise ValueError("Неизвестное действие")
        except ValueError as exc:
            return page(request,error=str(exc),status=400,edit_id=campaign_id if action=="edit" else None,
                        form=fields if action=="edit" else None)
    log_admin_action(None,"campaign_manage",f"Акция #{campaign_id}: {action}")
    return RedirectResponse("/campaigns?changed=1",status_code=303)
