#!/usr/bin/env python3
"""
Админ-панель VPN Bot (МОДУЛЬНАЯ ВЕРСИЯ)
"""
from runtime_config import ADMIN_ALLOWED_HOSTS, ADMIN_CORS_ORIGINS, TEMPLATE_DIR
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
import os

import uvicorn

from database import init_db
from admin_pwa import pwa_router
from admin_modules.campaigns import campaigns_router
from admin_modules.export import export_router
from admin_modules.synchronization import sync_router

# Импорт всех модулей админ-панели
from admin_modules import (
    auth_router,
    dashboard_router,
    users_router,
    servers_router,
    tariffs_router,
    payments_router,
    promocodes_router,
    broadcast_router,
    analytics_router,
    backup_router,
    settings_router,
    security_router,
)

app = FastAPI(title="VPN Bot Admin", version="2.0")
templates = Jinja2Templates(directory=TEMPLATE_DIR)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=ADMIN_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Trusted Hosts
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=ADMIN_ALLOWED_HOSTS
)

# ============================================================
# ПОДКЛЮЧЕНИЕ ВСЕХ РОУТЕРОВ
# ============================================================

app.include_router(pwa_router)
app.include_router(auth_router)          # /, /login, /logout, /health
app.include_router(dashboard_router)     # /dashboard
app.include_router(users_router)         # /users, /users/{id}
app.include_router(servers_router)       # /servers, /servers/add, /servers/delete, /servers/check
app.include_router(tariffs_router)       # /tariffs, /tariffs/add, /tariffs/edit, /tariffs/delete
app.include_router(payments_router)      # /payments
app.include_router(promocodes_router)    # /promocodes
app.include_router(export_router)
app.include_router(sync_router)
app.include_router(campaigns_router)    # /campaigns
app.include_router(broadcast_router)     # /broadcast
app.include_router(analytics_router)     # /analytics
app.include_router(backup_router)        # /backup
app.include_router(settings_router)      # /settings, /tax-settings, /bot-texts
app.include_router(security_router)      # /2fa, /change-credentials, /admin-logs

# ============================================================
# ЗАПУСК
# ============================================================

if __name__ == "__main__":
    init_db()
    print("=" * 50)
    print("🔐 Админ-панель VPN4US")
    print("📊 Доступные страницы:")
    print("  - /dashboard - Дашборд")
    print("  - /users - Пользователи")
    print("  - /servers - Серверы")
    print("  - /tariffs - Тарифы")
    print("  - /payments - Оплаты")
    print("  - /promocodes - Промокоды")
    print("  - /broadcast - Рассылка")
    print("  - /analytics - Аналитика")
    print("  - /backup - Бэкап")
    print("  - /admin-logs - Логи")
    print("  - /2fa - 2FA")
    print("  - /change-credentials - Смена пароля")
    print("  - /tax-settings - Налоги")
    print("  - /bot-texts - Тексты бота")
    print("=" * 50)
    uvicorn.run(app, host=os.environ.get("VPN4US_ADMIN_BIND", "0.0.0.0"),
                port=int(os.environ.get("VPN4US_ADMIN_PORT", "8000")))
