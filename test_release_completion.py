import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from release_completion import publish
from release_completion_notify import deliver, completion_keyboard, defer_to_active_screen
import test_release_control as fixtures


class CompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_operations_and_no_duplicate(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)/"outbox"
            directory.mkdir(mode=0o750)
            journal=Path(tmp)/"journal.db"
            for ident,action,outcome,installed in (
                ("1"*32,"install","succeeded","b"*40),
                ("2"*32,"rollback","succeeded","a"*40),
                ("3"*32,"install","recovery_required","a"*40),
            ):
                publish(directory,os.getgid(),ident,action,"b"*40,outcome,installed)
            sender=AsyncMock()
            # Production requires root-owned events; tests can also run as nonroot.
            import json
            from release_completion import validate
            reader=lambda path:validate(json.loads(path.read_bytes()))
            self.assertEqual(await deliver(directory,journal,sender,reader=reader),{"sent":3,"unconfirmed":0})
            self.assertEqual(await deliver(directory,journal,sender,reader=reader),{"sent":0,"unconfirmed":0})
            self.assertEqual(sender.await_count,3)
            self.assertIn("Установленная версия: aaaaaaaaaaaa",sender.await_args_list[1].args[0])
            self.assertIn("требуется восстановление",sender.await_args_list[2].args[0])

    async def test_ambiguous_send_not_replayed(self):
        import os,json
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)/"outbox"
            directory.mkdir()
            journal=Path(tmp)/"journal.db"
            publish(directory,os.getgid(),"1"*32,"install","b"*40,"failed","a"*40)
            reader=lambda path:json.loads(path.read_bytes())
            sender=AsyncMock(side_effect=TimeoutError())
            self.assertEqual((await deliver(directory,journal,sender,reader=reader))["unconfirmed"],1)
            await deliver(directory,journal,sender,reader=reader)
            self.assertEqual(sender.await_count,1)


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_grace_then_fallback_and_no_duplicate(self):
        import json, sqlite3
        from datetime import datetime,timezone
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)/"outbox"
            directory.mkdir()
            journal=Path(tmp)/"journal.db"
            nav=Path(tmp)/"navigation.db"
            at=1000
            event=dict(id="1"*32,action="install",revision="b"*40,outcome="succeeded",
                       installed="b"*40,at=datetime.fromtimestamp(at,timezone.utc).isoformat())
            (directory/(event["id"]+".json")).write_text(json.dumps(event))
            with sqlite3.connect(nav) as db:
                db.executescript("""CREATE TABLE release_screen_requests(bot_id,chat_id,message_id,action,revision,requested_at,buttons);
                    CREATE TABLE active_screens(bot_id,chat_id,message_id,kind);
                    CREATE TABLE callback_screens(bot_id,chat_id,message_id,buttons);
                    INSERT INTO active_screens VALUES(100,42,7,'text');
                    INSERT INTO callback_screens VALUES(100,42,7,'map');""")
                db.execute("INSERT INTO release_screen_requests VALUES(100,42,7,'install',?,990,'map')",(event["revision"],))
            reader=lambda path:json.loads(path.read_bytes())
            sender=AsyncMock()
            self.assertTrue(defer_to_active_screen(nav,100,42,event,now=1001))
            self.assertFalse(defer_to_active_screen(nav,100,43,event,now=1001))
            self.assertFalse(defer_to_active_screen(nav,100,42,{**event,"action":"rollback"},now=1001))
            self.assertFalse(defer_to_active_screen(nav,100,42,event,now=1045))
            await deliver(directory,journal,sender,reader=reader,defer=lambda e:defer_to_active_screen(nav,100,42,e,now=1001))
            sender.assert_not_awaited()
            await deliver(directory,journal,sender,reader=reader,defer=lambda e:defer_to_active_screen(nav,100,42,e,now=1045))
            await deliver(directory,journal,sender,reader=reader)
            sender.assert_awaited_once()
            with sqlite3.connect(nav) as db:
                db.execute("UPDATE callback_screens SET buttons='new'")
            self.assertFalse(defer_to_active_screen(nav,100,42,event,now=1001))
            self.assertFalse(defer_to_active_screen(Path(tmp)/"missing.db",100,42,event,now=1001))


class CompletionKeyboardTests(unittest.TestCase):
    def test_completion_notice_has_only_dismiss_button(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(completion_keyboard(tmp))
            (Path(tmp)/"update_notice_ui.py").write_text("# feature marker")
            rows=completion_keyboard(tmp).inline_keyboard
        self.assertEqual(len(rows),1)
        self.assertEqual(len(rows[0]),1)
        self.assertEqual(rows[0][0].text,"ОК")
        self.assertEqual(rows[0][0].callback_data,"upd_dismiss")


class ControlCompletionTests(unittest.TestCase):
    setUp=fixtures.ControlTests.setUp
    prepare_controller=fixtures.ControlTests.prepare_controller
    send=fixtures.ControlTests.send

    def test_completion_after_committed_result(self):
        c=self.prepare_controller()
        events=[]
        def completed(ident,action,target,outcome,installed):
            self.assertEqual(c.last_result()["state"],outcome)
            events.append((ident,action,target,outcome,installed))
        c.completion=completed
        target=fixtures.TARGET
        self.send(c,b"STATUS\n")
        self.assertEqual(events,[])
        self.send(c,("INSTALL "+target+"\n").encode())
        self.send(c,("ROLLBACK "+target+"\n").encode())
        self.assertEqual(events[0][1:],("install",target,"succeeded",target))
        self.assertEqual(events[1][1:],("rollback",target,"succeeded",fixtures.BASE))
        self.assertNotEqual(events[0][0],events[1][0])

    def test_notice_failure_does_not_change_operation_result(self):
        c=self.prepare_controller()
        c.completion=Mock(side_effect=OSError())
        self.send(c,("INSTALL "+fixtures.TARGET+"\n").encode())
        self.assertEqual(c.last_result()["state"],"succeeded")
        self.assertEqual(self.engine.revision(),fixtures.TARGET)
