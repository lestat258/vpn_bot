"""Read-only analytics: explicit current-state and order-date metrics."""
from datetime import datetime, timedelta, timezone
from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi import APIRouter, Request, HTTPException
import asyncio
from pathlib import Path
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import sqlite3
from contextlib import closing
from .auth import check_auth
from date_display import display_date
from admin_number_format import register_number_filters
from marketing_analytics import acquisition
from business_control import sales,control,purchase_metrics,customer_rows,balance_rows,has

analytics_router = APIRouter(tags=["analytics"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
register_number_filters(templates.env)
templates.env.filters["display_date"] = display_date

from business_reports import analytics_data,detail_data,balance_history

@analytics_router.get("/analytics",response_class=HTMLResponse)
async def analytics_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    data=await asyncio.to_thread(analytics_data,Path(DB_PATH),request.query_params.get("period","month"))
    return templates.TemplateResponse("analytics.html",{"request":request,**data},headers={"Cache-Control":"no-store"})


@analytics_router.get("/analytics/details",response_class=HTMLResponse)
async def analytics_details(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    try:
        data=await asyncio.to_thread(detail_data,DB_PATH,request.query_params.get("kind",""),request.query_params.get("page","1"))
    except ValueError as exc:
        raise HTTPException(400,detail=str(exc)) from None
    return templates.TemplateResponse("analytics_detail.html",{"request":request,**data},headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


@analytics_router.get("/analytics/balance/{owner}",response_class=HTMLResponse)
async def analytics_balance(request: Request,owner:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    try:
        data=await asyncio.to_thread(balance_history,DB_PATH,owner,request.query_params.get("page","1"))
    except ValueError as exc:
        raise HTTPException(404,detail=str(exc)) from None
    return templates.TemplateResponse("analytics_balance.html",{"request":request,**data},headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


@analytics_router.get("/analytics/fiscal",response_class=HTMLResponse)
async def analytics_fiscal(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from fiscal_audit import audit
    try:
        data=await asyncio.to_thread(audit,DB_PATH,request.query_params.get("kind","all"),request.query_params.get("page","1"))
    except ValueError as exc:
        raise HTTPException(400,detail=str(exc)) from None
    return templates.TemplateResponse("analytics_fiscal.html",{"request":request,**data},headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})
