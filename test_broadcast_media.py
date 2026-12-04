"""Offline image validation; no bot, HTTP requests, or application database."""
from io import BytesIO
import unittest
from unittest.mock import patch

from PIL import Image

from broadcast_media import MAX_PHOTO_BYTES, normalize_photo


def encoded(image, fmt="PNG", **kwargs):
    data = BytesIO()
    image.save(data, format=fmt, **kwargs)
    return data.getvalue()


class BroadcastMediaTests(unittest.TestCase):
    def test_normalizes_png_and_flattens_transparency(self):
        data = encoded(Image.new("RGBA", (20, 20), (0, 0, 0, 0)))
        with Image.open(BytesIO(normalize_photo(data))) as image:
            self.assertEqual((image.format, image.mode, image.size), ("JPEG", "RGB", (20, 20)))
            self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))

    def test_jpeg_rotated_and_exif_removed(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "private description"
        data = encoded(Image.new("RGB", (30, 20)), "JPEG", exif=exif)
        with Image.open(BytesIO(normalize_photo(data))) as image:
            self.assertEqual(image.size, (20, 30))
            self.assertEqual(len(image.getexif()), 0)

    def test_rejects_empty_large_and_nonbytes(self):
        for data in (b"", b"x" * (MAX_PHOTO_BYTES + 1), "file.jpg", None):
            with self.subTest(data_type=type(data).__name__), self.assertRaises(ValueError):
                normalize_photo(data)

    def test_rejects_unsupported_and_corrupt(self):
        png = encoded(Image.new("RGB", (20, 20)))
        for data in (b"<svg/>", b"PK\x03\x04", png[:40], encoded(Image.new("RGB", (20, 20)), "GIF")):
            with self.subTest(data=data[:12]), self.assertRaises(ValueError):
                normalize_photo(data)

    def test_rejects_excessive_dimensions_and_aspect_ratio(self):
        for size in ((4097, 300), (4000, 2100), (200, 1)):
            with self.subTest(size=size), self.assertRaises(ValueError):
                normalize_photo(encoded(Image.new("1", size)))

    def test_rejects_animated_png(self):
        frames = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
        data = encoded(frames[0], save_all=True, append_images=frames[1:], duration=100)
        with self.assertRaises(ValueError):
            normalize_photo(data)

    def test_decompression_bomb_warning_is_rejected(self):
        data = encoded(Image.new("RGB", (30, 30)))
        with patch.object(Image, "MAX_IMAGE_PIXELS", 600), self.assertRaises(ValueError):
            normalize_photo(data)


if __name__ == "__main__":
    unittest.main()
