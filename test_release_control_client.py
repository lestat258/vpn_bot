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

    def test_refresh_protocol_is_argument_free(self):
        self.assertEqual(client.request("refresh"),b"REFRESH\n")
        self.assertEqual(client.validate({"state":"refresh_requested"},"refresh",None),{"state":"refresh_requested"})
        for value in ({"state":"accepted"},{"state":"refresh_requested","revision":TARGET}):
            with self.assertRaises(ValueError):
                client.validate(value,"refresh",None)
        with self.assertRaises(ValueError):
            client.request("refresh",TARGET)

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
        registration=patch("release_screen.register",return_value=None)
        self.register=registration.start()
        self.addCleanup(registration.stop)
        self.cb=SimpleNamespace(data="upd_ask_i_"+TARGET,message=object(),answer=AsyncMock())
        self.allowed=True
        self.current=True
        self.env=load_functions("handlers/admin.py",{"release_buttons","release_action","release_action_allowed",
            "release_confirm","release_execute","release_status_text","admin_check_updates","render_release_confirmation","release_notice_confirm","release_dismiss_notice"},dict(types=types,ADMIN_ID=42,TelegramAPIError=__import__("aiogram.exceptions",fromlist=["TelegramAPIError"]).TelegramAPIError,
            private_admin=lambda *args:self.allowed,callback_is_current=lambda *args:self.current,
            render_screen=self.render,render_update_notice=self.promote))

    async def test_manual_check_requests_refresh_not_install(self):
        discovery={"channel":"stable","installed":BASE,"candidate":TARGET}
        waiting=ready(candidate=BASE,installable=False)
        with patch("release_check.query",AsyncMock(return_value=discovery)), \
             patch.object(client,"query",AsyncMock(side_effect=[waiting,{"state":"refresh_requested"}])) as query:
            await self.env["admin_check_updates"](self.cb)
            self.assertEqual([x.args for x in query.await_args_list],[(),("refresh",)])
        self.assertIn("Загрузка подписанного пакета запрошена",self.render.await_args.args[1])
        self.assertNotIn("актуальная одобренная версия",self.render.await_args.args[1])
        self.render.reset_mock()
        with patch("release_check.query",AsyncMock(return_value=discovery)), \
             patch.object(client,"query",AsyncMock(return_value=ready())) as query:
            await self.env["admin_check_updates"](self.cb)
            query.assert_awaited_once_with()

    async def test_current_version_never_requests_download(self):
        for candidate in (BASE, None):
            with self.subTest(candidate=candidate):
                discovery={"channel":"test","installed":BASE,"candidate":candidate}
                current=ready(candidate=BASE,installable=False)
                with patch("release_check.query",AsyncMock(return_value=discovery)), \
                     patch.object(client,"query",AsyncMock(return_value=current)) as query:
                    await self.env["admin_check_updates"](self.cb)
                    query.assert_awaited_once_with()
                self.assertNotIn("Загрузка подписанного пакета",self.render.await_args.args[1])
                self.assertNotIn("Загрузчик занят",self.render.await_args.args[1])

    async def test_discovery_unavailable_keeps_refresh_fallback(self):
        current=ready(candidate=BASE,installable=False)
        with patch("release_check.query",AsyncMock(side_effect=OSError)), \
             patch.object(client,"query",AsyncMock(side_effect=[current,{"state":"refresh_requested"}])) as query:
            await self.env["admin_check_updates"](self.cb)
            self.assertEqual([x.args for x in query.await_args_list],[(),("refresh",)])
        self.assertIn("Канал: не подтверждён",self.render.await_args.args[1])
        self.assertIn("Канал GitHub недоступен",self.render.await_args.args[1])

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
        self.assertIn("По завершении здесь появится результат",self.render.await_args.args[1])
        self.assertNotIn("успешно установлено",self.render.await_args.args[1])

    async def test_registered_screen_precedes_request_and_survives_lost_ack(self):
        self.cb.data="upd_do_i_"+TARGET
        self.register.return_value=(100,42,123.0)
        async def lost(action,target):
            self.register.assert_called_once_with(self.render.return_value,"install",TARGET)
            raise TimeoutError
        with patch.object(client,"query",AsyncMock(side_effect=lost)) as query, \
             patch("release_screen.forget") as forget:
            await self.env["release_execute"](self.cb)
            query.assert_awaited_once_with("install",TARGET)
            forget.assert_not_called()
        self.render.assert_awaited_once()

    async def test_progress_uses_advisory_version_not_raw_commit(self):
        self.cb.data="upd_do_i_"+TARGET
        self.cb.message=SimpleNamespace(text="Что нового в V23:\n• Изменения")
        with patch.object(client,"query",AsyncMock(return_value={"state":"accepted"})) as query:
            await self.env["release_execute"](self.cb)
            query.assert_awaited_once_with("install",TARGET)
        rendered=self.render.await_args.args[1]
        self.assertIn("Установка обновления V23",rendered)
        self.assertNotIn(TARGET[:12],rendered)
        self.assertIn("Бот может быть временно недоступен",rendered)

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
        self.assertIn("новая версия в GitHub ещё не допущена",text)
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
        self.assertIn("Не удалось начать операцию",self.render.await_args.args[1])

    async def test_ambiguous_request_never_retried(self):
        self.cb.data="upd_do_i_"+TARGET
        with patch.object(client,"query",AsyncMock(side_effect=TimeoutError)) as query:
            await self.env["release_execute"](self.cb)
            query.assert_awaited_once_with("install",TARGET)
        self.assertIn("Не удалось подтвердить начало операции",self.render.await_args.args[1])

    def test_removed_test_label(self):
        self.assertNotIn("Тестовый пакет",client.describe(ready()))
