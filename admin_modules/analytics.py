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

analytics_router = APIRouter(tags=["analytics"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
register_number_filters(templates.env)
templates.env.filters["display_date"] = display_date

PERIODS = {"7":7,"30":30,"90":90}
def analytics_data(path, period="7"):
    period=period if period in PERIODS else "7"
    length=PERIODS[period]
    today=datetime.now(timezone(timedelta(hours=3))).date()
    first=today-timedelta(days=length-1)
    bounds=(first.isoformat(),today.isoformat())
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        daily=dict(db.execute("""SELECT date(created_at,'+3 hours'),COALESCE(SUM(amount_rub),0)
            FROM payments WHERE status='paid' AND amount_rub>0
            AND date(created_at,'+3 hours') BETWEEN ? AND ? GROUP BY 1""",bounds))
        users=db.execute("""SELECT COUNT(*),COUNT(CASE WHEN is_blocked=0 THEN 1 END),
            COUNT(CASE WHEN is_blocked=0 AND EXISTS(
                SELECT 1 FROM subscriptions s WHERE s.telegram_id=u.telegram_id
                  AND s.is_active=1 AND (s.end_date='' OR datetime(s.end_date)>datetime('now'))
            ) THEN 1 END) FROM users u""").fetchone()
        tariffs=db.execute("""SELECT t.name,COUNT(*) FROM subscriptions s JOIN tariffs t ON t.id=s.tariff_id
            WHERE s.is_active=1 AND (s.end_date='' OR datetime(s.end_date)>datetime('now'))
            GROUP BY t.id ORDER BY COUNT(*) DESC,t.id""").fetchall()
        payments=db.execute("""SELECT COUNT(CASE WHEN amount_rub>0 THEN 1 END),
            COALESCE(SUM(CASE WHEN amount_rub>0 THEN amount_rub ELSE 0 END),0),
            COUNT(CASE WHEN amount_rub=0 THEN 1 END)
            FROM payments WHERE status='paid' AND date(created_at,'+3 hours') BETWEEN ? AND ?""",bounds).fetchone()
        marketing=acquisition(db,first,today)
    return dict(marketing=marketing,period=period,payments_daily=[((first+timedelta(days=i)).isoformat(),daily.get((first+timedelta(days=i)).isoformat(),0)) for i in range(length)],
        top_tariffs=tariffs,total_users=users[0],unblocked_users=users[1],active_users=users[2],
        total_payments=payments[0],free_activations=payments[2],total_revenue=payments[1])

@analytics_router.get("/analytics",response_class=HTMLResponse)
async def analytics_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    from pathlib import Path
    data=analytics_data(Path(DB_PATH),request.query_params.get("period","7"))
    return templates.TemplateResponse("analytics.html",{"request":request,**data},headers={"Cache-Control":"no-store"})
