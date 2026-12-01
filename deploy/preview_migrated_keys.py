"""Send key-card previews from an isolated migration database to their owner."""

import asyncio
import getpass
import re
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from aiogram import Bot

from runtime_config import DB_PATH


def sample_keys(owner):
    with closing(sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)) as db:
        return db.execute("""
            SELECT min(id) FROM subscriptions
            WHERE telegram_id=? AND is_active=1 AND sub_url LIKE 'https://%'
            GROUP BY end_date=''
        """, (owner,)).fetchall()


async def preview(token, username, owner, rows):
    async with Bot(token=token) as bot:
        me = await bot.get_me()
        if (me.username or "").casefold() != username.casefold():
            raise ValueError("Токен относится к другому имени бота.")
        from handlers import profile

        async def photo_card(_message, media, **_options):
            await bot.send_photo(owner, media.media, caption=media.caption, parse_mode="HTML")

        async def text_card(_message, text, **_options):
            await bot.send_message(owner, text, parse_mode="HTML")

        # Render the normal card without attaching controls that need a running bot.
        profile.render_photo_screen = photo_card
        profile.render_screen = text_card
        async def preview_photo(photo):
            await bot.send_photo(owner, photo)

        callback = SimpleNamespace(from_user=SimpleNamespace(id=owner),
                                   message=SimpleNamespace(answer_photo=preview_photo))
        for (subscription_id,) in rows:
            await profile.render_key_detail(callback, subscription_id)


def main():
    with open("/dev/tty", encoding="utf-8") as tty:
        print("@username тестового бота: ", end="", flush=True)
        username = tty.readline().strip().removeprefix("@")
        print("Твой числовой Telegram ID: ", end="", flush=True)
        raw_owner = tty.readline().strip()

    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise SystemExit("Некорректное имя тестового бота.")
    if not re.fullmatch(r"[1-9][0-9]{0,17}", raw_owner):
        raise SystemExit("Некорректный Telegram ID.")
    owner = int(raw_owner)
    rows = sample_keys(owner)
    if not rows:
        raise SystemExit("Для этого Telegram ID в копии нет действующих ключей со ссылкой.")

    token = getpass.getpass("Токен тестового бота: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Некорректный формат токена.")
    try:
        asyncio.run(preview(token, username, owner, rows))
    except Exception as exc:
        raise SystemExit(f"Проверка остановлена: {type(exc).__name__}.") from None
    print(f"Тестовых карточек отправлено: {len(rows)}")


if __name__ == "__main__":
    main()
