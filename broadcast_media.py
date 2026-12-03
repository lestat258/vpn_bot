"""Normalize untrusted broadcast photos before storing or sending them.

No network, filesystem paths, or Telegram credentials are accepted here.
The caller must enforce request-size and concurrency limits before decoding.
"""
from io import BytesIO
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PHOTO_PIXELS = 8_000_000
MAX_PHOTO_SIDE = 4096


def normalize_photo(data: bytes) -> bytes:
    """Return a metadata-free JPEG, or reject unsupported/unsafe input."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_PHOTO_BYTES:
        raise ValueError("Изображение должно быть не больше 5 МБ")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=("JPEG", "PNG")) as source:
                width, height = source.size
                if (width < 1 or height < 1 or width * height > MAX_PHOTO_PIXELS
                        or max(width, height) > MAX_PHOTO_SIDE
                        or max(width, height) > 20 * min(width, height)):
                    raise ValueError("Недопустимый размер или пропорции изображения")
                if getattr(source, "n_frames", 1) != 1:
                    raise ValueError("Анимированные изображения не поддерживаются")
                source.verify()
            with Image.open(BytesIO(data), formats=("JPEG", "PNG")) as source:
                source.load()
                oriented = ImageOps.exif_transpose(source)
                rgba = oriented.convert("RGBA")
                clean = Image.new("RGB", rgba.size, "white")
                clean.paste(rgba, mask=rgba.getchannel("A"))
                output = BytesIO()
                clean.save(output, format="JPEG", quality=85, optimize=True)
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise ValueError("Загрузите корректное изображение JPG или PNG") from exc
    result = output.getvalue()
    if not 0 < len(result) <= MAX_PHOTO_BYTES:
        raise ValueError("Изображение после обработки превышает 5 МБ")
    return result
