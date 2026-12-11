"""Read-only analytics: explicit current-state and order-date metrics."""
from datetime import datetime, timedelta, timezone
from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import sqlite3
from contextlib import closing
from .auth import check_auth
from date_display import display_date
from admin_number_format import register_number_filters
from marketing_analytics import acquisition
from business_control import sales,control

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
    return dict(marketing=marketing,sales_summary=sales_summary,financial_control=financial_control,period=period,period_label=period_label,active_keys=active_keys,total_refunds=payments[3],payments_daily=[((first+timedelta(days=i)).isoformat(),daily.get((first+timedelta(days=i)).isoformat(),0)) for i in range(length)],
        top_tariffs=tariffs,total_users=users[0],unblocked_users=users[1],active_users=users[2],
        total_payments=payments[0],free_activations=payments[2],total_revenue=payments[1])

@analytics_router.get("/analytics",response_class=HTMLResponse)
async def analytics_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    from pathlib import Path
    data=analytics_data(Path(DB_PATH),request.query_params.get("period","month"))
    return templates.TemplateResponse("analytics.html",{"request":request,**data},headers={"Cache-Control":"no-store"})
