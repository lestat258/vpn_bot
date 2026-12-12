import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
import json

import release_history as history
from release_watch import cycle, update_keyboard, watcher_channel, refresh_pending

A="a"*40
B="b"*40
C="c"*40
D="d"*40


def discovery(candidate=B, installed=A):
    return {"channel":"test","candidate":candidate,"installed":installed}


def ready(candidate=None, installed=A):
    return {"state":"ready","installed":installed,"candidate":candidate,
            "installable":bool(candidate and candidate!=installed),"rollbackable":False,
            "recovery_required":False,"last":None}


class WatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"watch.db"
        self.sender=AsyncMock()

    async def test_old_channel_baseline_and_new_release(self):
        self.assertEqual((await cycle(self.db,discovery(),ready(),self.sender))["sent"],0)
        self.assertEqual((await cycle(self.db,discovery(C),ready(),self.sender))["sent"],1)
        self.assertIn("не допущен",self.sender.await_args.args[0])
        self.assertIsNone(self.sender.await_args.args[1])
        self.assertEqual((await cycle(self.db,discovery(C),ready(),self.sender))["sent"],0)
        self.assertEqual((await cycle(self.db,discovery(C),ready(C),self.sender))["sent"],1)
        self.assertIn("Подпись и исходники проверены",self.sender.await_args.args[0])
        self.assertEqual(self.sender.await_args.args[1],C)
        keyboard=update_keyboard(C)
        self.assertEqual(keyboard.inline_keyboard[0][0].text,"🔄 Обновить")
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data,"upd_notice_"+C)
        self.assertEqual(keyboard.inline_keyboard[1][0].callback_data,"upd_dismiss")
        self.assertEqual(update_keyboard(None).inline_keyboard[0][0].callback_data,"upd_dismiss")
        self.assertEqual((await cycle(self.db,discovery(C),ready(C),self.sender))["sent"],0)

    async def test_ready_notice_includes_notes_for_exact_approved_revision(self):
        notes=AsyncMock(return_value="🆕 Что нового в V19: описание")
        await cycle(self.db,discovery(D),ready(C),self.sender,notes_loader=notes)
        notes.assert_awaited_once_with(A,C)
        self.assertIn("Что нового в V19",self.sender.await_args.args[0])
        self.assertEqual(self.sender.await_args.args[1],C)
        await cycle(self.db,discovery(D),ready(C),self.sender,notes_loader=notes)
        notes.assert_awaited_once()

    async def test_unavailable_notes_do_not_block_ready_notice(self):
        notes=AsyncMock(side_effect=TimeoutError())
        await cycle(self.db,discovery(C),ready(C),self.sender,notes_loader=notes)
        self.assertIn("Описание изменений недоступно",self.sender.await_args.args[0])
        self.assertEqual(self.sender.await_args.args[1],C)

    async def test_approved_on_initial_check(self):
        self.assertEqual((await cycle(self.db,discovery(),ready(C),self.sender))["sent"],1)

    async def test_no_reoffer_after_successful_install_and_rollback(self):
        self.assertEqual((await cycle(self.db,discovery(C),ready(C),self.sender,installed_before={C}))["sent"],0)
        self.sender.assert_not_awaited()

    async def test_busy_recovery_and_mismatched_snapshot_do_not_advance(self):
        for status in ({"state":"busy"}, {**ready(),"recovery_required":True},ready(installed=B)):
            self.assertEqual((await cycle(self.db,discovery(),status,self.sender))["sent"],0)
        self.assertEqual((await cycle(self.db,discovery(D),ready(),self.sender))["sent"],0)
        self.sender.assert_not_awaited()

    async def test_ambiguous_delivery_is_not_replayed(self):
        self.sender.side_effect=TimeoutError()
        self.assertEqual((await cycle(self.db,discovery(),ready(C),self.sender))["unconfirmed"],1)
        self.assertEqual((await cycle(self.db,discovery(),ready(C),self.sender))["sent"],0)
        self.sender.assert_awaited_once()



class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_unadmitted_new_revision_requests_refresh(self):
        refresh=AsyncMock(return_value={"state":"refresh_requested"})
        self.assertEqual(await refresh_pending(discovery(),ready(),refresh=refresh),"refresh_requested")
        refresh.assert_awaited_once_with()

    async def test_never_refresh_current_busy_recovery_or_old_revision(self):
        refresh=AsyncMock()
        cases=[
            (discovery(A),ready(),()),
            (discovery(None),ready(),()),
            (discovery(),{"state":"busy"},()),
            (discovery(),{"state":"rejected"},()),
            (discovery(),{**ready(),"recovery_required":True},()),
            (discovery(),ready(installed=C),()),
            (discovery(),ready(B),()),
            (discovery(),ready(C),()),
            (discovery(),ready(),(B,)),
        ]
        for remote,status,history in cases:
            self.assertEqual(await refresh_pending(remote,status,installed_before=history,refresh=refresh),"not_needed")
        refresh.assert_not_awaited()

    async def test_acknowledgment_is_not_installation_and_failure_is_not_retried(self):
        for result in ({"state":"busy"},{"state":"rejected"}):
            refresh=AsyncMock(return_value=result)
            self.assertEqual(await refresh_pending(discovery(),ready(),refresh=refresh),result["state"])
            refresh.assert_awaited_once_with()
        for refresh in (AsyncMock(side_effect=TimeoutError()),AsyncMock(return_value={"state":"succeeded"})):
            self.assertEqual(await refresh_pending(discovery(),ready(),refresh=refresh),"unconfirmed")
            refresh.assert_awaited_once_with()

    async def test_invalid_discovery_never_requests_refresh(self):
        refresh=AsyncMock()
        with self.assertRaises(ValueError):
            await refresh_pending(discovery("invalid"),ready(),refresh=refresh)
        refresh.assert_not_awaited()


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory=Path(tmp.name)
        for i in range(10):
            ident=f"{i:032x}"
            event={"id":ident,"action":"install" if i%2==0 else "rollback",
                   "revision":B,"installed":B if i%2==0 else A,"outcome":"succeeded",
                   "at":f"2026-11-30T14:{i:02d}:00+00:00"}
            record=self.directory/(ident+".json")
            record.write_text(json.dumps(event))
            record.chmod(0o600)

    def test_paginated_history_and_moscow_timestamp(self):
        events=history.load(self.directory,owner=os.getuid())
        self.assertEqual(len(events),10)
        text,p,total=history.page(events,0)
        self.assertEqual((p,total),(0,2))
        self.assertIn("17:09",text)
        self.assertNotIn("17:00",text)
        text,p,total=history.page(events,99)
        self.assertEqual((p,total),(1,2))
        self.assertIn("17:00",text)

    def test_history_version_label_and_no_duplicate_hash(self):
        events=history.load(self.directory,owner=os.getuid())
        text,_,_=history.page(events,0,notes={B:("V28","Исправлено продление",3)})
        self.assertIn("V28 · "+B[:12],text)
        self.assertIn("Исправлено продление (+2 изменений)",text)
        for line in text.splitlines():
            self.assertLessEqual(line.count(B[:12]),1)
        plain,_,_=history.page(events,0)
        self.assertNotIn("V28",plain)

    def test_reject_writable_or_symlink_record(self):
        target=next(self.directory.glob("*.json"))
        target.chmod(0o666)
        with self.assertRaises(ValueError):
            history.load(self.directory,owner=os.getuid())
        target.unlink()
        target.symlink_to(next(self.directory.glob("*.json")))
        with self.assertRaises(ValueError):
            history.load(self.directory,owner=os.getuid())


class WatchIdentityTests(unittest.TestCase):
    def test_isolated_deployments(self):
        for mode, account, directory, channel in (
            ("test", "vpn4us-test", "/var/lib/vpn4us-test/data", "test"),
            ("live", "vpn4us", "/var/lib/vpn4us/data", "stable"),
        ):
            with self.subTest(mode=mode), patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1001)) as lookup:
                self.assertEqual(watcher_channel(Path(directory), mode, uid=1001), channel)
                lookup.assert_called_once_with(account)
                for bad_directory, bad_uid in ((Path("/tmp"),1001),(Path(directory),1002),(Path(directory),0)):
                    with self.assertRaises(RuntimeError):
                        watcher_channel(bad_directory, mode, uid=bad_uid)

    def test_missing_account_and_invalid_mode_fail_closed(self):
        with patch("pwd.getpwnam", side_effect=KeyError("missing")):
            with self.assertRaises(RuntimeError):
                watcher_channel(Path("/var/lib/vpn4us-test/data"), "test", uid=1001)
        with patch("pwd.getpwnam") as lookup:
            with self.assertRaises(RuntimeError):
                watcher_channel(Path("/var/lib/vpn4us-test/data"), None, uid=1001)
            lookup.assert_not_called()

    def test_root_is_never_a_watcher(self):
        with patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=0)):
            with self.assertRaises(RuntimeError):
                watcher_channel(Path("/var/lib/vpn4us/data"), "live", uid=0)


class HistoryNotesTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_only_exact_install_with_known_previous_revision(self):
        events=[
            dict(action="install",outcome="succeeded",revision=C,installed=C),
            dict(action="install",outcome="succeeded",revision=B,installed=B),
            dict(action="install",outcome="succeeded",revision=A,installed=A),
        ]
        async def loader(prior,target):
            return dict(base=prior,version="V28" if target==C else "V27",changes=["Изменение"])
        lookup=AsyncMock(side_effect=loader)
        labels=await history.page_notes(events,0,loader=lookup)
        self.assertEqual(labels,{C:("V28","Изменение",1),B:("V27","Изменение",1)})
        self.assertEqual(set(c.args for c in lookup.await_args_list),{(B,C),(A,B)})

    async def test_unavailable_or_inherited_metadata_uses_sha_only(self):
        events=[
            dict(action="install",outcome="succeeded",revision=B,installed=B),
            dict(action="install",outcome="succeeded",revision=A,installed=A),
        ]
        loader=AsyncMock(return_value=dict(base=D,version="V1",changes=["old"]))
        self.assertEqual(await history.page_notes(events,0,loader=loader),{})
        loader.side_effect=TimeoutError()
        self.assertEqual(await history.page_notes(events,0,loader=loader),{})
