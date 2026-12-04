import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import release_screen as screen
import screen_navigation as nav
from aiogram.exceptions import TelegramBadRequest

class ReleaseScreenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        p=patch.object(nav,"NAV_DB_PATH",self.path/"navigation.db")
        p.start()
        self.addCleanup(p.stop)
        self.bot=SimpleNamespace(id=100,edit_message_text=AsyncMock())
        self.message=SimpleNamespace(bot=self.bot,chat=SimpleNamespace(id=42,type="private"),
                                     from_user=SimpleNamespace(id=100),message_id=7)
        self.key=(100,42)
        nav._save(self.key,7,"text")
        from callback_navigation import remember
        self.mapping={f"nav:{i}":value for i,value in enumerate(screen.LABELS)}
        remember(self.key,7,self.mapping)
        self.handle=screen.register(self.message,"install","b"*40)
        self.assertIsNotNone(self.handle)
        self.event=dict(id="1"*32,action="install",revision="b"*40,outcome="succeeded",
                        installed="b"*40,at=datetime.now(timezone.utc).isoformat())
        self.journal=self.path/"notices.db"

    async def run_reconcile(self,events=None):
        return await screen.reconcile(self.bot,42,history=lambda:[self.event] if events is None else events,journal=self.journal)

    async def test_updates_same_screen_once_after_restart(self):
        self.assertTrue(screen.planned_restart(*self.key))
        self.assertTrue(await self.run_reconcile())
        self.assertFalse(await self.run_reconcile())
        self.bot.edit_message_text.assert_awaited_once()
        kwargs=self.bot.edit_message_text.await_args.kwargs
        self.assertEqual((kwargs["chat_id"],kwargs["message_id"]),(42,7))
        self.assertIn("успешно завершено",kwargs["text"])
        self.assertEqual({row[0].callback_data for row in kwargs["reply_markup"].inline_keyboard},set(self.mapping))
        self.assertFalse(screen.planned_restart(*self.key))

    async def test_superseded_same_message_generation_not_overwritten(self):
        from callback_navigation import remember
        remember(self.key,7,{"nav:other":"admin_tariffs"})
        self.assertFalse(await self.run_reconcile())
        self.bot.edit_message_text.assert_not_awaited()
        self.assertFalse(self.journal.exists())

    async def test_old_event_and_wrong_action_never_claimed(self):
        old={**self.event,"at":datetime.fromtimestamp(self.handle[2]-1,timezone.utc).isoformat()}
        self.assertFalse(await self.run_reconcile([old,{**self.event,"action":"rollback"}]))
        self.bot.edit_message_text.assert_not_awaited()

    async def test_existing_notifier_claim_is_not_duplicated(self):
        self.assertTrue(screen._claim(self.journal,self.event["id"]))
        self.assertFalse(await self.run_reconcile())
        self.bot.edit_message_text.assert_not_awaited()

    async def test_deleted_message_releases_claim_for_fallback(self):
        self.bot.edit_message_text.side_effect=TelegramBadRequest(method=None,message="message to edit not found")
        self.assertFalse(await self.run_reconcile())
        self.assertTrue(screen._claim(self.journal,self.event["id"]))

    async def test_uncertain_edit_is_not_replayed(self):
        self.bot.edit_message_text.side_effect=TimeoutError()
        self.assertFalse(await self.run_reconcile())
        self.assertFalse(screen._claim(self.journal,self.event["id"]))
        with closing(sqlite3.connect(self.journal)) as db:
            self.assertEqual(db.execute("SELECT state FROM deliveries").fetchone(),("unconfirmed",))

    async def test_rollback_actual_installed_revision(self):
        screen.forget(self.handle)
        screen.register(self.message,"rollback","b"*40)
        event={**self.event,"action":"rollback","installed":"a"*40,"at":datetime.now(timezone.utc).isoformat()}
        self.assertTrue(await self.run_reconcile([event]))
        self.assertIn("Установленная версия: aaaaaaaaaaaa",self.bot.edit_message_text.await_args.kwargs["text"])
