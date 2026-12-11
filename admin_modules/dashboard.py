"""Authenticated read-only dashboard."""
from runtime_config import DB_PATH, TEMPLATE_DIR
import asyncio
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from .auth import check_auth
from dashboard_metrics import dashboard_data, local_metrics
from server_telemetry import dashboard_snapshot

dashboard_router = APIRouter(tags=["dashboard"])
from date_display import display_date
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)
templates.env.filters['display_date'] = display_date
DB = DB_PATH
HEADERS = {"Cache-Control":"no-store","Referrer-Policy":"no-referrer"}


@dashboard_router.get("/dashboard",response_class=HTMLResponse)
async def dashboard(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303,headers=HEADERS)
    context, metrics = await asyncio.gather(asyncio.to_thread(dashboard_data,DB),asyncio.to_thread(local_metrics))
    return templates.TemplateResponse("dashboard.html",{"request":request,**context,"metrics":metrics},headers=HEADERS)


@dashboard_router.get("/dashboard/live")
async def dashboard_live(request: Request):
    if not check_auth(request):
        return JSONResponse({"detail":"Unauthorized"},status_code=401,headers=HEADERS)
    return JSONResponse(await asyncio.to_thread(local_metrics),headers=HEADERS)


@dashboard_router.get("/dashboard/panels")
async def dashboard_panels(request: Request):
    if not check_auth(request):
        return JSONResponse({"detail":"Unauthorized"},status_code=401,headers=HEADERS)
    try:
        data=await asyncio.to_thread(dashboard_snapshot,DB)
    except Exception:
        return JSONResponse({"detail":"Unavailable"},status_code=503,headers=HEADERS)
    return JSONResponse(data,headers=HEADERS)


@dashboard_router.get("/monitoring",response_class=HTMLResponse)
async def monitoring(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303,headers=HEADERS)
    from system_monitor import history
    from monitoring_view import project
    import time
    now=time.time()
    data=await asyncio.to_thread(history,DB,now=now)
    return templates.TemplateResponse("monitoring.html",{"request":request,**project(data,now)},headers=HEADERS)


@dashboard_router.get("/monitoring/quality",response_class=HTMLResponse)
async def monitoring_quality(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303,headers=HEADERS)
    from panel_quality import report
    rows=await asyncio.to_thread(report,DB)
    return templates.TemplateResponse("panel_quality.html",{"request":request,"panels":rows},headers=HEADERS)


@dashboard_router.get("/monitoring/capacity",response_class=HTMLResponse)
async def capacity_review(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303,headers=HEADERS)
    from capacity_review import review
    rows=await asyncio.to_thread(review,DB)
    return templates.TemplateResponse("capacity_review.html",{"request":request,"rows":rows},headers=HEADERS)


@dashboard_router.get("/monitoring/operations",response_class=HTMLResponse)
async def operations_review(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303,headers=HEADERS)
    from operations_audit import queues
    rows=await asyncio.to_thread(queues,DB)
    from backup_verification import latest_evidence
    backup=await asyncio.to_thread(latest_evidence,DB)
    return templates.TemplateResponse("operations_review.html",{"request":request,"rows":rows,"backup":backup},headers=HEADERS)


@dashboard_router.get("/monitoring/routes",response_class=HTMLResponse)
async def monitoring_routes(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303,headers=HEADERS)
    from route_quality import report
    data=await asyncio.to_thread(report,DB)
    return templates.TemplateResponse("route_quality.html",{"request":request,"quality":data},headers=HEADERS)
