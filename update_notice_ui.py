"""Shared unprivileged update notification buttons."""
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from release_control_client import revision as validate_revision


def update_keyboard(revision=None):
    rows=[]
    if revision is not None:
        target=validate_revision(revision)
        rows.append([InlineKeyboardButton(text="🔄 Обновить",callback_data="upd_notice_"+target)])
    rows.append([InlineKeyboardButton(text="✅ ОК",callback_data="upd_dismiss")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
