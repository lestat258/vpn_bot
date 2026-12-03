"""Explicit service time zone for scheduled broadcasts (Moscow, UTC+03:00)."""
import re
import time
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
MAX_DELAY = 90 * 86400


def parse_schedule(value, *, now=None):
    if not isinstance(value,str):
        raise ValueError("Некорректная дата")
    value=value.strip()
    if not value:
        return None
    formats=((r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}","%Y-%m-%dT%H:%M"),
             (r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{2}:[0-9]{2}","%d.%m.%Y %H:%M"))
    try:
        fmt=next(fmt for pattern,fmt in formats if re.fullmatch(pattern,value))
        due=int(datetime.strptime(value,fmt).replace(tzinfo=MSK).timestamp())
    except (ValueError,StopIteration,OverflowError):
        raise ValueError("Введите дату и время по Москве: ДД.ММ.ГГГГ ЧЧ:ММ") from None
    now=int(time.time()) if now is None else int(now)
    if not now<due<=now+MAX_DELAY:
        raise ValueError("Выберите будущее время не позднее 90 дней")
    return due


def schedule_label(due):
    if due is None:
        return "Сразу после подтверждения"
    return datetime.fromtimestamp(due,MSK).strftime("%d.%m.%Y %H:%M МСК (UTC+3)")


def schedule_input(due):
    return "" if due is None else datetime.fromtimestamp(due,MSK).strftime("%Y-%m-%dT%H:%M")
