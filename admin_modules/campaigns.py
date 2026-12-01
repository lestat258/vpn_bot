"""Authenticated campaign draft editor; no activation endpoint."""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from runtime_config import DB_PATH, TEMPLATE_DIR
from .auth import check_auth, log_admin_action
from admin_broadcast import Previews
from marketing_campaigns import AUDIENCES, SOURCES, create, add_source, overview

campaigns_router=APIRouter(tags=["campaigns"])
templates=Jinja2Templates(directory=TEMPLATE_DIR)
csrf=Previews()

def page(request,*,error=None,status=200,form=None):
    tariffs,campaigns=overview(DB_PATH)
    return templates.TemplateResponse("campaigns.html",{
        "request":request,"tariffs":tariffs,"campaigns":campaigns,
        "audiences":AUDIENCES,"sources":SOURCES,"csrf":csrf.csrf(request.cookies["session_id"]),
        "error":error,"form":form or {}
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
    fields={key:str(form.get(key,"")) for key in ("title","description","start","end","tariff_id","bonus_days","audience","max_uses")}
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
