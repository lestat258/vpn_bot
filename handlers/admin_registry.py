from aiogram import Router
from database import get_setting

router = Router()
ADMIN_ID = int(get_setting("admin_id") or 0)
extend_temp = {}
