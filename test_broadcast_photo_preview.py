"""V23 web photo contract tests. No network or live bot."""
import asyncio
import base64
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from fastapi import HTTPException, Request
from admin_broadcast import validate_message, Previews
from broadcast_media import MAX_PHOTO_BYTES
from test_renewal_checkout import load_functions


class PhotoPreviewTests(unittest.TestCase):
    def test_caption_limits_and_photo_only(self):
        self.assertEqual(validate_message("",photo=True),"")
        self.assertEqual(validate_message("<b>abc</b>",photo=True),"abc")
        self.assertEqual(validate_message("x"*1024,photo=True),"x"*1024)
        with self.assertRaises(ValueError):
            validate_message("x"*1025,photo=True)
        with self.assertRaises(ValueError):
            validate_message("")
        self.assertEqual(validate_message("x"*4096),"x"*4096)

    def test_payload_bound_to_one_use_preview(self):
        p=Previews(max_entries=1)
        payload=("caption",b"jpeg")
        token=p.create("a",payload,"active","",(123,))
        with self.assertRaises(ValueError):
            p.take("b",token)
        with self.assertRaises(ValueError):
            p.create("b",payload,"all","",(456,))
        self.assertEqual(p.take("a",token),(payload,"active","",(123,)))
        with self.assertRaises(ValueError):
            p.take("a",token)


class UploadLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bounded=load_functions("admin_modules/broadcast.py",{"bounded_form_request"},
            dict(MAX_PHOTO_BYTES=MAX_PHOTO_BYTES,Request=Request,HTTPException=HTTPException))["bounded_form_request"]

    async def test_declared_oversize_rejected_before_stream(self):
        request=SimpleNamespace(headers={"content-length":str(MAX_PHOTO_BYTES+65537)},stream=AsyncMock())
        with self.assertRaises(HTTPException) as ctx:
            await self.bounded(request)
        self.assertEqual(ctx.exception.status_code,413)
        request.stream.assert_not_called()

    async def test_chunked_oversize_rejected(self):
        async def chunks():
            yield b"x"*MAX_PHOTO_BYTES
            yield b"x"*65537
        request=SimpleNamespace(headers={},stream=chunks)
        with self.assertRaises(HTTPException) as ctx:
            await self.bounded(request)
        self.assertEqual(ctx.exception.status_code,413)

    async def test_preview_oversize_returns_friendly_page(self):
        env=load_functions("admin_modules/broadcast.py",{"preview_broadcast"},dict(
            Request=Request,HTTPException=HTTPException,check_auth=lambda request:True,
            preview_lock=asyncio.Lock(),bounded_form_request=AsyncMock(side_effect=HTTPException(413,"too large")),
            page=lambda request,**kwargs:kwargs))
        result=await env["preview_broadcast"](SimpleNamespace())
        self.assertEqual(result["status"],413)
        self.assertIn("5 МБ",result["error"])

    async def test_small_urlencoded_form_preserved(self):
        async def chunks():
            yield b"message=hello&filter=active"
        scope={"type":"http","headers":[(b"content-type",b"application/x-www-form-urlencoded")]}
        request=SimpleNamespace(headers={},stream=chunks,scope=scope)
        bounded=await self.bounded(request)
        async with bounded.form() as form:
            self.assertEqual(form["message"],"hello")
            self.assertEqual(form["filter"],"active")


if __name__=="__main__":
    unittest.main()
