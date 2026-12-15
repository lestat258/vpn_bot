"""Shared administrative grant service for Telegram and web.

The historical module name is retained for signed-release compatibility.
UI-specific confirmation storage remains separate from issuance.
"""
from contextlib import closing
import sqlite3
from manual_key_terms import admin_tariff, parse_term, validate_terms
from html import escape
import logging

LOG = logging.getLogger(__name__)


def _owner_available(db, owner):
    return type(owner) is int and owner > 0 and bool(db.execute(
        "SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0", (owner,)).fetchone())


def owner_available(path, owner):
    with closing(sqlite3.connect(path)) as db:
        return _owner_available(db, owner)


def selected_tariff(path, tariff_id):
    with closing(sqlite3.connect(path)) as db:
        return admin_tariff(db, tariff_id)


def grant_context(path, owner, tariff_id, *, expected=None, include_devices=False):
    """Read recipient and tariff together; reject stale selections."""
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        if not _owner_available(db, owner):
            raise ValueError("Пользователь не найден или заблокирован")
        tariff = admin_tariff(db, tariff_id)
        if not tariff:
            raise ValueError("Тариф недоступен для ручной выдачи")
        tariff = tuple(tariff)
        if include_devices:
            from tariff_device_limits import get
            tariff=(*tariff,get(db,tariff_id,manual=True))
        if expected is not None and tuple(expected) != tariff:
            raise ValueError("Тариф изменился. Откройте форму заново.")
        return tariff

from admin_broadcast import Previews


def prepare(path, owner, tariff_id, days, traffic, ip, *, expected=None, devices=None):
    tariff = grant_context(path, owner, tariff_id, expected=expected,include_devices=devices is not None)
    values = (parse_term(days, tariff[3], "days"),
              parse_term(traffic, tariff[4], "traffic"),
              parse_term(ip, tariff[5], "ip"))
    if devices is not None:
        from tariff_device_limits import validate
        values=(*values,validate(devices,tariff[6]))
    return owner, tariff, values


class IssuePreviews:
    def __init__(self, *, store=None):
        self.store = store if store is not None else Previews()

    def csrf(self, session):
        return self.store.csrf(session)

    def check(self, session, token):
        return self.store.check(session, token)

    def create(self, session, plan):
        return self.store.create(session, plan, None, None, None)

    def take(self, session, token, owner):
        plan, _, _, _ = self.store.take(session, token)
        if plan[0] != owner:
            raise ValueError("Получатель изменился. Создайте новый предпросмотр.")
        return plan


def revalidate(path, plan):
    owner, tariff, values = plan
    # Only explicit, already confirmed terms are accepted here. Never resolve
    # a missing field or /skip at the execution boundary.
    if len(values) not in (3,4):
        raise ValueError("Invalid terms")
    normalized = validate_terms(*values[:3])
    devices=None
    if len(values)==4:
        from tariff_device_limits import validate
        devices=validate(values[3])
    confirmed = normalized if devices is None else (*normalized,devices)
    if confirmed != tuple(values):
        raise ValueError("Тариф или получатель изменился. Повторите выдачу.")
    grant_context(path, owner, tariff[0], expected=tariff, include_devices=devices is not None)
    return owner, tariff[0], confirmed


class GrantConflict(ValueError):
    """The confirmed grant is invalid before any provisioning attempt."""


async def issue(path, plan, vpn):
    try:
        owner, tariff_id, values = revalidate(path, plan)
        days,traffic,ip=values[:3]
    except (ValueError, TypeError) as exc:
        raise GrantConflict("Пользователь или тариф изменились. Откройте форму заново.") from exc
    return await vpn.create_subscription(telegram_id=owner, tariff_id=tariff_id,
        days=days, traffic_gb=traffic, ip_limit=ip,
        allow_additional_key=True, manual_issue=True,
        **({"device_limit":values[3]} if len(values)==4 else {}))


async def notify_recipient(bot, plan, result):
    """Send one identical, escaped grant notice; never replay an uncertain send."""
    from aiogram import types
    try:
        if result.get("success") is not True:
            return False
        owner, tariff, values = plan
        days=values[0]
        date = "Бессрочно" if days == 0 else result["end_date"].strftime("%d.%m.%Y")
        sid = result.get("subscription_id")
        action = f"notice_install_key_{sid}" if type(sid) is int and sid > 0 else "paid_key_guide"
        await bot.send_message(
            chat_id=owner,
            text=f"🎉 <b>Администратор выдал вам ключ!</b>\n\n"
                 f"Ключ: {escape((result.get('email') or 'без имени').removeprefix('user_'))}\n📦 Тариф: {escape(tariff[1])}\n"
                 f"📅 Действует до: {date}\n"+(f"📱 Лимит устройств: {values[3] or 'Без ограничений'}\n" if len(values)==4 else "")+f"\n<code>{escape(result['link'])}</code>",
            parse_mode="HTML",
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
                types.InlineKeyboardButton(text="📥 Установить ключ", callback_data=action)]]))
        return True
    except Exception as exc:
        LOG.warning("Manual grant delivery unconfirmed: %s", type(exc).__name__)
        return False
