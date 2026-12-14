"""One atomic, persistent banner per installation. No subscription data."""
import asyncio
import io
import os
import tempfile
from pathlib import Path
from runtime_config import DATA_DIR

FILE = Path(DATA_DIR) / 'welcome-banner.v1'
LIMIT = 5 * 1024 * 1024


def read_banner():
    try:
        with FILE.open('rb') as src:
            record = src.read(LIMIT + 2)
    except FileNotFoundError:
        from welcome_art import JPEG
        return True, JPEG
    if not record or record[:1] not in (b'0', b'1') or len(record) > LIMIT + 1:
        return False, b''
    return record[:1] == b'1' and len(record) > 1, record[1:]


def normalize(data):
    from PIL import Image, ImageOps
    if not data or len(data) > LIMIT:
        raise ValueError('Выберите PNG или JPEG размером до 5 МБ.')
    try:
        with Image.open(io.BytesIO(data), formats=['PNG', 'JPEG']) as im:
            w, h = im.size
            if (w*h > 12000000 or min(w,h) < 64 or max(w,h) > 5*min(w,h)
                    or getattr(im, 'is_animated', False)):
                raise ValueError
            im = ImageOps.exif_transpose(im)
            im.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
            rgba = im.convert('RGBA')
            clean = Image.new('RGB', im.size, '#02021F')
            clean.paste(rgba, mask=rgba.getchannel('A'))
            out = io.BytesIO()
            clean.save(out, 'JPEG', quality=91, subsampling=0)
            if out.tell() > LIMIT:
                raise ValueError
            return out.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError('Нужен обычный PNG или JPEG до 12 Мп, без анимации. Рекомендуем 1280 × 720.') from exc


def save_banner(action, enabled, data):
    if action == 'delete':
        enabled, image = False, b''
    elif action == 'save':
        image = normalize(data) if data is not None else read_banner()[1]
        if enabled and not image:
            raise ValueError('Сначала выберите картинку.')
    else:
        raise ValueError('Неизвестное действие.')
    with tempfile.NamedTemporaryFile(dir=FILE.parent, delete=False) as out:
        try:
            out.write((b'1' if enabled else b'0') + image)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(out.name, FILE)
        finally:
            Path(out.name).unlink(missing_ok=True)


async def send_welcome(message, text, keyboard, options):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.types import BufferedInputFile
    try:
        enabled, image = await asyncio.to_thread(read_banner)
    except OSError:
        enabled, image = False, None
    if enabled and image:
        try:
            return await message.answer_photo(
                photo=BufferedInputFile(image, filename='welcome.jpg'),
                caption=text, parse_mode=options.get('parse_mode'), reply_markup=keyboard)
        except TelegramBadRequest:
            # Definitive rejection, including a caption that is too long.
            # Do not retry on ambiguous delivery errors.
            pass
    return await message.answer(text, reply_markup=keyboard, **options)
