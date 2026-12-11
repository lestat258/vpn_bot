"""Encrypted database backup administration."""
import asyncio
from backup_sender import run_backup_job, secure_archives
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from runtime_config import BACKUP_DIR, DATA_DIR, APP_DIR, TEMPLATE_DIR
from .auth import check_auth, log_admin_action

backup_router = APIRouter(tags=["backup"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)

def archives():
    return secure_archives()

@backup_router.get("/backup", response_class=HTMLResponse)
async def backup_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    files = archives()
    latest = files[0] if files else None
    from backup_verification import latest_evidence
    verification=await asyncio.to_thread(latest_evidence,str(Path(DATA_DIR)/"data.db"))
    return templates.TemplateResponse("backup.html", {
        "request": request,
        "verification": verification,
        "last_backup_time": datetime.fromtimestamp(latest.stat().st_mtime, ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК") if latest else "Нет данных",
        "backup_size": f"{latest.stat().st_size / 1024:.1f} КБ" if latest else "Нет данных",
        "delivery": ("Доставлено" if latest.with_suffix(".sent").exists() else "Не подтверждено") if latest else "Нет данных",
        "count": len(files)
    })

@backup_router.post("/create")
async def create_backup_api(request: Request):
    if not check_auth(request):
        return JSONResponse({"success": False}, status_code=401)
    if request.headers.get("x-backup-action") != "create":
        return JSONResponse({"success": False}, status_code=403)
    try:
        ok=await run_backup_job(deliver=True)
    except asyncio.TimeoutError:
        return JSONResponse({"success": False, "message": "Превышено время ожидания"}, status_code=504)
    except OSError:
        ok=False
    if not ok:
        return JSONResponse({"success": False, "message": "Ошибка резервирования или уже выполняется другая копия"}, status_code=503)
    log_admin_action(None, "create_backup", "Зашифрованная копия отправлена")
    return {"success": True}

@backup_router.get("/backup/download-db")
async def download_db(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    files = archives()
    if not files:
        return JSONResponse({"message": "Нет резервных копий"}, status_code=404)
    return FileResponse(files[0], filename=files[0].name, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})
