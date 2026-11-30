from runtime_config import DB_PATH, TEMPLATE_DIR
from fastapi.responses import RedirectResponse
"""Модуль аналитики"""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
import sqlite3

from .auth import check_auth

analytics_router = APIRouter(tags=["analytics"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)

@analytics_router.get("/analytics", response_class=HTMLResponse)
async def analytics_page(request: Request):
    """Страница аналитики"""
    if not check_auth(request):
        return RedirectResponse("/")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute('''SELECT DATE(created_at), COALESCE(SUM(amount_rub),0)
                 FROM payments WHERE status = 'paid'
                 AND DATE(created_at) BETWEEN DATE('now','-6 days') AND DATE('now')
                 GROUP BY DATE(created_at)''')
    daily = dict(c.fetchall())
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    payments_daily = [((today - timedelta(days=i)).isoformat(), daily.get((today - timedelta(days=i)).isoformat(), 0)) for i in range(6, -1, -1)]

    c.execute('''SELECT t.name, COUNT(*) as count
                 FROM subscriptions s JOIN tariffs t ON s.tariff_id = t.id
                 GROUP BY t.id ORDER BY count DESC''')
    top_tariffs = c.fetchall()

    c.execute('SELECT COUNT(*) FROM users')
    total_users = c.fetchone()[0]

    c.execute('SELECT COUNT(*) FROM users WHERE is_blocked = 0')
    active_users = c.fetchone()[0]

    c.execute('SELECT COUNT(CASE WHEN amount_rub > 0 THEN 1 END), SUM(amount_rub), COUNT(CASE WHEN amount_rub = 0 THEN 1 END) FROM payments WHERE status = "paid"')
    payments_stats = c.fetchone()
    conn.close()

    return templates.TemplateResponse("analytics.html", {
        "request": request,
        "payments_daily": payments_daily,
        "top_tariffs": top_tariffs,
        "total_users": total_users,
        "active_users": active_users,
        "total_payments": payments_stats[0] or 0,
        "free_activations": payments_stats[2] or 0,
        "total_revenue": payments_stats[1] or 0
    })
