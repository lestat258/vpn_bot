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

PERIODS = {"7":7,"30":30,"90":90}
def analytics_data(path, period="month", *, today=None):
    period=period if period in PERIODS or period=="month" else "month"
    today=today or datetime.now(timezone(timedelta(hours=3))).date()
    first=today.replace(day=1) if period=="month" else today-timedelta(days=PERIODS[period]-1)
    length=(today-first).days+1
    period_label="Текущий месяц" if period=="month" else {"7":"7 дней","30":"30 дней","90":"90 дней"}[period]
    bounds=(first.isoformat(),today.isoformat())
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        daily=dict(db.execute("""SELECT date(p.created_at,'+3 hours'),COALESCE(SUM(p.amount_rub),0)
            FROM payments p LEFT JOIN payment_processing j USING(payment_id)
            WHERE p.status='paid' AND p.amount_rub>0 AND COALESCE(j.refund_state,'none')='none'
            AND date(p.created_at,'+3 hours') BETWEEN ? AND ? GROUP BY 1""",bounds))
        users=db.execute("""SELECT COUNT(*),COUNT(CASE WHEN is_blocked=0 THEN 1 END),
            COUNT(CASE WHEN is_blocked=0 AND EXISTS(
                SELECT 1 FROM subscriptions s WHERE s.telegram_id=u.telegram_id
                  AND s.is_active=1 AND (s.end_date='' OR datetime(s.end_date)>datetime('now'))
            ) THEN 1 END) FROM users u""").fetchone()
        tariffs=db.execute("""SELECT t.name,COUNT(*) FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id
            WHERE s.is_active=1 AND (s.end_date='' OR datetime(s.end_date)>datetime('now'))
            GROUP BY t.id ORDER BY COUNT(*) DESC,t.id""").fetchall()
        payments=db.execute("""SELECT COUNT(CASE WHEN p.status='paid' AND p.amount_rub>0
                AND COALESCE(j.refund_state,'none')='none' THEN 1 END),
            COALESCE(SUM(CASE WHEN p.status='paid' AND p.amount_rub>0
                AND COALESCE(j.refund_state,'none')='none' THEN p.amount_rub ELSE 0 END),0),
            COUNT(CASE WHEN p.status='paid' AND p.amount_rub=0 THEN 1 END),
            COALESCE(SUM(CASE WHEN j.refund_state='full_done' THEN p.amount_rub ELSE 0 END),0)
            FROM payments p LEFT JOIN payment_processing j USING(payment_id)
            WHERE date(p.created_at,'+3 hours') BETWEEN ? AND ?""",bounds).fetchone()
        active_keys=db.execute("""SELECT COUNT(*) FROM subscriptions
            WHERE is_active=1 AND (end_date='' OR datetime(end_date)>datetime('now'))""").fetchone()[0]
        marketing=acquisition(db,first,today)
        sales_summary=sales(db,first,today)
        financial_control=control(db)
        purchases=purchase_metrics(db,first,today)
    return dict(purchases=purchases,first=first.isoformat(),last=today.isoformat(),marketing=marketing,sales_summary=sales_summary,financial_control=financial_control,period=period,period_label=period_label,active_keys=active_keys,total_refunds=payments[3],payments_daily=[((first+timedelta(days=i)).isoformat(),daily.get((first+timedelta(days=i)).isoformat(),0)) for i in range(length)],
        top_tariffs=tariffs,total_users=users[0],unblocked_users=users[1],active_users=users[2],
        total_payments=payments[0],free_activations=payments[2],total_revenue=payments[1])

@analytics_router.get("/analytics",response_class=HTMLResponse)
async def analytics_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    data=await asyncio.to_thread(analytics_data,Path(DB_PATH),request.query_params.get("period","month"))
    return templates.TemplateResponse("analytics.html",{"request":request,**data},headers={"Cache-Control":"no-store"})


DETAIL_LABELS={"paid_users":"Ранее платившие пользователи",
    "without_active_key":"Ранее платили, сейчас без ключа",
    "balance_mismatch":"Расхождения журнала баланса",
    "balance_without_history":"Ненулевые балансы без журнала",
    "invalid_balances":"Некорректные балансы"}


def detail_data(path,kind,page=1):
    if kind not in DETAIL_LABELS:
        raise ValueError("Неизвестный показатель")
    try:
        page=max(1,min(100000,int(page)))
    except (ValueError,TypeError):
        page=1
    from itertools import islice
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        if kind in ("paid_users","without_active_key"):
            rows=((owner,active,None) for owner,active in customer_rows(db,kind=="without_active_key"))
        elif has(db,"users","telegram_id","balance"):
            rows=((owner,current/100 if current is not None else None,
                   previous/100 if previous is not None else None)
                  for owner,current,previous,state in balance_rows(db) if state==kind)
        else:
            rows=iter(())
        selected=list(islice(rows,(page-1)*50,page*50+1))
        data=[]
        for owner,value,previous in selected[:50]:
            user=db.execute("SELECT first_name,username FROM users WHERE telegram_id=?",(owner,)).fetchone()
            data.append(dict(owner=owner,name=(user[0] or "") if user else "",
                             username=(user[1] or "") if user else "",value=value,previous=previous))
    return dict(rows=data,kind=kind,label=DETAIL_LABELS[kind],page=page,has_next=len(selected)>50,
        customer=kind in ("paid_users","without_active_key"))


@analytics_router.get("/analytics/details",response_class=HTMLResponse)
async def analytics_details(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    try:
        data=await asyncio.to_thread(detail_data,DB_PATH,request.query_params.get("kind",""),request.query_params.get("page","1"))
    except ValueError as exc:
        raise HTTPException(400,detail=str(exc)) from None
    return templates.TemplateResponse("analytics_detail.html",{"request":request,**data},headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


def balance_history(path,owner,page=1):
    if type(owner) is not int or not 0<owner<2**63:
        raise ValueError("Некорректный пользователь")
    try:
        page=max(1,min(100000,int(page)))
    except (ValueError,TypeError):
        page=1
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        user=db.execute("SELECT first_name,username,balance FROM users WHERE telegram_id=?",(owner,)).fetchone()
        if user is None:
            raise ValueError("Пользователь не найден")
        available=has(db,"balance_operations","telegram_id","kind","before_kopecks","delta_kopecks","after_kopecks","created_at")
        rows=db.execute("""SELECT kind,before_kopecks,delta_kopecks,after_kopecks,created_at
            FROM balance_operations WHERE telegram_id=? ORDER BY rowid DESC LIMIT 51 OFFSET ?""",
            (owner,(page-1)*50)).fetchall() if available else []
        def rub(value):
            return value/100 if type(value) is int else None
        operations=[dict(kind=k,before=rub(b),delta=rub(d),after=rub(a),when=w) for k,b,d,a,w in rows[:50]]
    return dict(owner=owner,name=user[0] or user[1] or str(owner),balance=user[2],operations=operations,
        page=page,available=available,has_next=len(rows)>50)


@analytics_router.get("/analytics/balance/{owner}",response_class=HTMLResponse)
async def analytics_balance(request: Request,owner:int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    try:
        data=await asyncio.to_thread(balance_history,DB_PATH,owner,request.query_params.get("page","1"))
    except ValueError as exc:
        raise HTTPException(404,detail=str(exc)) from None
    return templates.TemplateResponse("analytics_balance.html",{"request":request,**data},headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})
