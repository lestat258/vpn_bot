import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import release_control_client as client
from aiogram import types
from test_renewal_checkout import load_functions

BASE = "a"*40
TARGET = "b"*40


def ready(**changes):
    return {**{"state":"ready","installed":BASE,"candidate":TARGET,"installable":True,
               "rollbackable":False,"recovery_required":False,"last":None},**changes}


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def test_exact_request_and_response_validation(self):
        self.assertEqual(client.request("install",TARGET),("INSTALL "+TARGET+"\n").encode())
        for action,target in (("exec","reboot"),("install","../main"),("status",TARGET)):
            with self.assertRaises(ValueError):
                client.request(action,target)
        self.assertEqual(client.validate(ready(),"status",None),ready())
        for data in (ready(installable=1),ready(candidate=BASE),ready(recovery_required=True),
                     ready(installed="wrong"),ready(last={"state":"busy"})):
            with self.assertRaises(ValueError):
                client.validate(data,"status",None)
        with self.assertRaises(ValueError):
            client.validate({"state":"accepted","action":"rollback","revision":TARGET},"install",TARGET)

    async def test_unix_socket_exchange(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/"control.sock")
            requests=[]
            async def handle(reader,writer):
                requests.append(await reader.readline())
                writer.write(json.dumps(ready()).encode()+b"\n")
                await writer.drain()
                writer.close()
                await writer.wait_closed()
            server=await asyncio.start_unix_server(handle,path)
            async with server:
                self.assertEqual(await client.query(socket_path=path),ready())
            self.assertEqual(requests,[b"STATUS\n"])


class AdminUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        notes=patch('release_notes.describe',AsyncMock(return_value='🆕 Что нового в V19:\n• Описание изменений'))
        notes.start()
        self.addCleanup(notes.stop)
        self.render=AsyncMock()
        self.promote=AsyncMock()
        self.cb=SimpleNamespace(data="upd_ask_i_"+TARGET,message=object(),answer=AsyncMock())
        self.allowed=True
        self.current=True
        self.env=load_functions("handlers/admin.py",{"release_buttons","release_action","release_action_allowed",
            "release_confirm","release_execute","release_status_text","render_release_confirmation","release_notice_confirm","release_dismiss_notice"},dict(types=types,ADMIN_ID=42,TelegramAPIError=__import__("aiogram.exceptions",fromlist=["TelegramAPIError"]).TelegramAPIError,
            private_admin=lambda *args:self.allowed,callback_is_current=lambda *args:self.current,
            render_screen=self.render,render_update_notice=self.promote))

    async def test_confirmation_does_not_install(self):
        with patch.object(client,"query",AsyncMock(return_value=ready())) as query:
            await self.env["release_confirm"](self.cb)
            query.assert_awaited_once_with()
        self.assertIn("Что нового в V19",self.render.await_args.args[1])
        markup=self.render.await_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data,"upd_do_i_"+TARGET)
        self.assertLessEqual(len(markup.inline_keyboard[0][0].callback_data.encode()),64)

    async def test_confirmed_install_only_exact_revision(self):
        self.cb.data="upd_do_i_"+TARGET
        with patch.object(client,"query",AsyncMock(return_value={"state":"accepted"})) as query:
            await self.env["release_execute"](self.cb)
            query.assert_awaited_once_with("install",TARGET)
        self.render.assert_awaited_once()
        self.assertIn("отдельным уведомлением",self.render.await_args.args[1])
        self.assertNotIn("успешно установлено",self.render.await_args.args[1])

    async def test_non_admin_and_stale_rejected(self):
        self.cb.data="upd_do_i_"+TARGET
        with patch.object(client,"query",AsyncMock()) as query:
            self.allowed=False
            await self.env["release_execute"](self.cb)
            self.allowed=True
            self.current=False
            await self.env["release_execute"](self.cb)
            query.assert_not_awaited()
        self.render.assert_not_awaited()

    async def test_wrong_version_refused_at_confirmation(self):
        with patch.object(client,"query",AsyncMock(return_value=ready(candidate="c"*40))):
            await self.env["release_confirm"](self.cb)
        self.render.assert_not_awaited()
        self.cb.answer.assert_awaited_once()

    def test_buttons_hidden_during_recovery(self):
        buttons=self.env["release_buttons"](ready(installable=False,rollbackable=True,recovery_required=True))
        self.assertEqual([r[0].callback_data for r in buttons.inline_keyboard],
                         ["upd_history_0","admin_check_updates","admin_section_service"])

    def test_one_installed_revision_and_no_false_candidate_claim(self):
        discovery={"channel":"test","installed":BASE,"candidate":"c"*40}
        text=self.env["release_status_text"](discovery,ready())
        self.assertEqual(text.count("Установленная версия:"),1)
        self.assertIn("не является одобренным пакетом",text)
        self.assertIn("Обновление доступно",text)
        text=self.env["release_status_text"](discovery,ready(candidate=BASE,installable=False))
        self.assertIn("актуальная одобренная версия",text)
        self.assertNotIn("Обновление доступно",text)

    async def test_notice_opens_confirmation_not_install(self):
        value="upd_notice_"+TARGET
        self.cb.data=value
        self.cb.message=SimpleNamespace(text="📦 Доступно обновление VPN4US · TEST\n\nНовая версия: "+TARGET[:12]+"\n",
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(text="Обновить",callback_data=value)]]))
        self.current=False
        with patch.object(client,"query",AsyncMock(return_value=ready())) as query:
            await self.env["release_notice_confirm"](self.cb)
            query.assert_awaited_once_with()
        self.assertEqual(self.promote.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,"upd_do_i_"+TARGET)
        self.render.assert_not_awaited()
        self.promote.reset_mock()
        with patch.object(client,"query",AsyncMock(return_value=ready(candidate="c"*40))) as query:
            await self.env["release_notice_confirm"](self.cb)
            query.assert_awaited_once_with()
        self.render.assert_not_awaited()
        self.promote.assert_not_awaited()
        self.allowed=False
        with patch.object(client,"query",AsyncMock()) as query:
            await self.env["release_notice_confirm"](self.cb)
            query.assert_not_awaited()

    async def test_dismiss_only_deletes_notification(self):
        self.cb.data="upd_dismiss"
        self.cb.message=SimpleNamespace(text="✅ Обновление успешно завершено\n\nVPN4US · TEST\nВерсия: "+TARGET[:12],
            delete=AsyncMock(),reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(text="ОК",callback_data=self.cb.data)]]))
        with patch.object(client,"query",AsyncMock()) as query:
            await self.env["release_dismiss_notice"](self.cb)
            self.cb.message.delete.assert_awaited_once()
            self.allowed=False
            await self.env["release_dismiss_notice"](self.cb)
            self.allowed=True
            self.cb.message.text="Another message"
            await self.env["release_dismiss_notice"](self.cb)
            query.assert_not_awaited()
        self.cb.message.delete.assert_awaited_once()
        self.render.assert_not_awaited()

    async def test_rejected_request_updates_same_screen(self):
        self.cb.data="upd_do_r_"+TARGET
        rendered=SimpleNamespace(message_id=7)
        self.render.return_value=rendered
        with patch.object(client,"query",AsyncMock(return_value={"state":"busy"})):
            await self.env["release_execute"](self.cb)
        self.assertEqual(self.render.await_count,2)
        self.assertIs(self.render.await_args.args[0],rendered)
        self.assertIn("Операция не принята",self.render.await_args.args[1])

    async def test_ambiguous_request_never_retried(self):
        self.cb.data="upd_do_i_"+TARGET
        with patch.object(client,"query",AsyncMock(side_effect=TimeoutError)) as query:
            await self.env["release_execute"](self.cb)
            query.assert_awaited_once_with("install",TARGET)
        self.assertIn("Результат запроса неизвестен",self.render.await_args.args[1])

    def test_removed_test_label(self):
        self.assertNotIn("Тестовый пакет",client.describe(ready()))
