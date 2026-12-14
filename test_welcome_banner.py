import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from PIL import Image
from aiogram.exceptions import TelegramBadRequest
import welcome_banner as wb


class WelcomeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = patch.object(wb, 'FILE', Path(folder.name)/'welcome')
        path.start()
        self.addCleanup(path.stop)
        self.m = SimpleNamespace(answer_photo=AsyncMock(return_value=35),answer=AsyncMock(return_value=36))
        self.opts = dict(parse_mode='HTML',disable_web_page_preview=True)
        self.kb = object()

    async def send(self):
        return await wb.send_welcome(self.m,'<b>VPN4US</b>',self.kb,self.opts)

    async def test_send(self):
        self.assertEqual(await self.send(),35)
        self.m.answer.assert_not_awaited()
        args = self.m.answer_photo.await_args.kwargs
        self.assertEqual(args['caption'],'<b>VPN4US</b>')
        self.assertIs(args['reply_markup'],self.kb)
        self.assertNotIn('disable_web_page_preview',args)
        self.assertEqual(Image.open(io.BytesIO(wb.read_banner()[1])).width,1280)

    async def test_reject(self):
        self.m.answer_photo.side_effect = TelegramBadRequest(method=None,message='caption too long')
        self.assertEqual(await self.send(),36)
        self.m.answer.assert_awaited_once_with('<b>VPN4US</b>',reply_markup=self.kb,**self.opts)

    async def test_uncertain_delivery(self):
        self.m.answer_photo.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.send()
        self.m.answer.assert_not_awaited()

    async def test_change(self):
        buf=io.BytesIO()
        Image.new('RGBA',(400,300)).save(buf,'PNG')
        wb.save_banner('save',True,buf.getvalue())
        image=wb.read_banner()[1]
        self.assertEqual(Image.open(io.BytesIO(image)).size,(400,300))
        for bad in (b'not an image',b'x'*(wb.LIMIT+1)):
            with self.assertRaises(ValueError):
                wb.save_banner('save',True,bad)
        self.assertEqual(wb.read_banner(),(True,image))
        wb.save_banner('save',False,None)
        self.assertEqual(wb.read_banner(),(False,image))
        self.assertEqual(await self.send(),36)
        self.m.answer_photo.assert_not_awaited()
        wb.save_banner('delete',True,None)
        self.assertEqual(wb.read_banner(),(False,b''))
        with self.assertRaises(ValueError):
            wb.save_banner('save',True,None)
