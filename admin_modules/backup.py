"""Модуль управления бэкапами"""
from runtime_config import DB_PATH, TEMPLATE_DIR
import json
import asyncio
import hmac
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

from .auth import check_auth, log_admin_action
from database import get_all_settings, set_setting
from backup_manager import backup_manager

backup_router = APIRouter(tags=["backup"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)

@backup_router.get("/backup", response_class=HTMLResponse)
async def backup_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    
    last_backup_time = 'Нет данных'
    backup_size = 'Нет данных'
    
    try:
        backups = backup_manager.get_backup_list()
        if backups:
            latest = backups[0]
            last_backup_time = latest.get('datetime', 'Нет данных')
            backup_size = f"{latest.get('size', 0) / 1024:.1f} KB"
    except Exception as e:
        print(f"Ошибка: {e}")
    
    from telegram_backup import status
    from .settings import activation_token
    telegram = await asyncio.to_thread(status,DB_PATH)
    return templates.TemplateResponse("backup.html", {
        "request": request,
        "last_backup_time": last_backup_time,
        "backup_size": backup_size,
        "telegram": telegram, "csrf": activation_token(request)
    }, headers={"Cache-Control":"no-store"})

@backup_router.post("/create")
async def create_backup_api(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    try:
        result = backup_manager.create_full_backup()
        if result["success"]:
            log_admin_action(None, 'create_backup', f'Создан бэкап: {result["timestamp"]}')
            return {"success": True, "message": "Бэкап создан", "timestamp": result["timestamp"], "size": result["size"]}
        else:
            return {"success": False, "message": result.get("error", "Ошибка создания")}
    except Exception as e:
        return {"success": False, "message": str(e)}

@backup_router.post("/create-full")
async def create_full_backup_api(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    try:
        result = backup_manager.create_full_project_backup()
        if result["success"]:
            log_admin_action(None, 'create_full_backup', f'Создан полный бэкап: {result["name"]}')
            return {
                "success": True,
                "message": "Полный бэкап создан",
                "timestamp": result["timestamp"],
                "size": result["size"],
                "name": result["name"]
            }
        else:
            return {"success": False, "message": result.get("error", "Ошибка создания")}
    except Exception as e:
        return {"success": False, "message": str(e)}

@backup_router.get("/backup/download-db")
async def download_db(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    log_admin_action(None, 'download_db', 'Скачивание БД')
    return FileResponse(
        path=DB_PATH,
        filename="vpn-bot-backup.db",
        media_type="application/octet-stream"
    )

@backup_router.get("/backup/download-settings")
async def download_settings(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    settings = get_all_settings()
    settings.pop('admin_password', None)
    log_admin_action(None, 'download_settings', 'Скачивание настроек')
    return PlainTextResponse(
        content=json.dumps(settings, indent=2, ensure_ascii=False),
        headers={"Content-Disposition": "attachment; filename=vpn-bot-settings.json"}
    )

@backup_router.post("/backup/restore")
async def restore_backup(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    form = await request.form()
    settings_json = form.get("settings_json")
    if settings_json:
        try:
            settings = json.loads(settings_json)
            for key, value in settings.items():
                set_setting(key, str(value))
            log_admin_action(None, 'restore_settings', 'Восстановление настроек')
            return RedirectResponse("/backup?restored=1", status_code=302)
        except:
            return RedirectResponse("/backup?error=1", status_code=302)
    return RedirectResponse("/backup", status_code=302)


@backup_router.post("/backup/telegram/settings")
async def telegram_backup_settings(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from .settings import activation_token
    from telegram_backup import configure
    form=await request.form()
    if not hmac.compare_digest(activation_token(request),str(form.get("csrf",""))):
        return HTMLResponse("Обновите страницу.",status_code=403)
    try:
        await asyncio.to_thread(configure,DB_PATH,form.get("enabled")=="1",int(form.get("hour","0")))
    except (OSError,ValueError):
        return RedirectResponse("/backup?telegram=configuration_error",status_code=303)
    log_admin_action(None,"telegram_backup_config","Изменено расписание резервного копирования")
    return RedirectResponse("/backup?telegram=saved",status_code=303)


@backup_router.post("/backup/telegram/send")
async def telegram_backup_send(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from .settings import activation_token
    from telegram_backup import deliver
    form=await request.form()
    if not hmac.compare_digest(activation_token(request),str(form.get("csrf",""))):
        return HTMLResponse("Обновите страницу.",status_code=403)
    try:
        result=await deliver(DB_PATH,manual=True)
    except Exception:
        result="failed"
    log_admin_action(None,"telegram_backup_send","Результат отправки: "+result)
    return RedirectResponse("/backup?telegram="+result,status_code=303)
