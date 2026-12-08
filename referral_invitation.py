"""Plain-text referral invitations with the current public 30-day tariff price."""
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlencode

from tariff_schedule import public_price

LOG = logging.getLogger(__name__)
SETTING = "referral_invitation_text"
PRICE = "{monthly_price}"
LEGACY_DEFAULT = ("Попробуй VPN4US!\n\n"
                  "3 дня бесплатно\n"
                  "Стоимость — {monthly_price} ₽ за 30 дней\n"
                  "Подключение в один клик\n\n"
                  "Подключайся по моей ссылке:")
PRICED_DEFAULT = ("Попробуй VPN4US!\n\n"
                  "✓ 3 дня бесплатно\n"
                  "✓ {monthly_price} ₽ за 30 дней\n"
                  "✓ Подключение в один клик\n\n"
                  "Подключайся по ссылке выше.")
DEFAULT = ("Попробуй VPN4US!\n\n"
           "Быстрый и удобный VPN для телефона и компьютера.\n\n"
           "3 дня бесплатно. Подключение в один клик.")


def validate_template(text):
    if not isinstance(text,str):
        raise ValueError("Введите текст приглашения")
    text=text.replace("\r\n","\n").strip()
    if not text or len(text)>240 or any(ord(c)<32 and c!="\n" for c in text):
        raise ValueError("Текст приглашения: от 1 до 240 символов")
    if text.count(PRICE)>1 or any(c in text.replace(PRICE,"") for c in "{}"):
        raise ValueError("Необязательный тег {monthly_price} можно указать один раз")
    if PRICE in text and not any(line.strip() and PRICE not in line for line in text.splitlines()):
        raise ValueError("Добавьте текст приглашения отдельно от строки с ценой")
    return text


def template(path):
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
            row=db.execute("SELECT value FROM settings WHERE key=?",(SETTING,)).fetchone()
        return validate_template(row[0]) if row and row[0] not in (LEGACY_DEFAULT, PRICED_DEFAULT) else DEFAULT
    except (sqlite3.Error,ValueError,TypeError):
        return DEFAULT


def save(path,text):
    text=validate_template(text)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=10)) as db,db:
        db.execute("""INSERT INTO settings(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",(SETTING,text))


def current_price(path):
    try:
        info=public_price(path)
    except (sqlite3.Error,ValueError,TypeError,ArithmeticError) as exc:
        LOG.warning("Referral invitation price unavailable: %s",type(exc).__name__)
        return None
    if not info:
        return None
    value=info["price_kopecks"]
    whole,fraction=divmod(value,100)
    return str(whole) if not fraction else f"{whole},{fraction:02d}"


def invitation_text(path):
    source=template(path)
    if PRICE not in source:
        return source
    price=current_price(path)
    if price is None:
        return "\n".join(line for line in source.splitlines() if PRICE not in line).strip()
    return source.replace(PRICE,price)


def share_url(username,uid,text):
    if not isinstance(username,str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}",username):
        raise ValueError("Некорректное имя бота")
    if type(uid) is not int or not 0<uid<2**63:
        raise ValueError("Некорректный получатель")
    link=f"https://t.me/{username}?start=ref_{uid}"
    # Telegram iOS may interpret '+' literally rather than as a form-space.
    # Percent-encode spaces, line breaks and literal plus signs separately.
    url="https://t.me/share/url?"+urlencode({"url":link,"text":text},quote_via=quote)
    if len(url)>2048:
        raise ValueError("Приглашение слишком длинное для кнопки Telegram")
    return url
