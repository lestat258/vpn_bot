import asyncio
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from release_check import discover, describe, query, validate
from release_check_worker import serve

CURRENT = "a" * 40
CANDIDATE = "b" * 40


class ReleaseDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.installed = Path(temporary.name) / "installed"
        self.installed.write_text(CURRENT + "\n")

    def test_exact_channel_and_revision(self):
        result = subprocess.CompletedProcess([], 0, CANDIDATE + "\trefs/heads/releases/test\n", "")
        with patch("release_check.subprocess.run", return_value=result) as run:
            data = discover("/root/repo", self.installed, "test")
        self.assertEqual(data, {"channel":"test","installed":CURRENT,"candidate":CANDIDATE})
        self.assertEqual(run.call_args.args[0], ["/usr/bin/git","-C","/root/repo",
                         "ls-remote","--exit-code","origin","refs/heads/releases/test"])
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_no_release_is_distinct_from_error(self):
        with patch("release_check.subprocess.run", return_value=subprocess.CompletedProcess([],2,"","")):
            self.assertIsNone(discover("/root/repo", self.installed, "stable")["candidate"])
        with patch("release_check.subprocess.run", return_value=subprocess.CompletedProcess([],128,"","")):
            with self.assertRaises(RuntimeError):
                discover("/root/repo", self.installed, "stable")

    def test_wrong_ref_and_malformed_revision_rejected(self):
        with patch("release_check.subprocess.run", return_value=subprocess.CompletedProcess([],0,CANDIDATE+"\trefs/heads/main\n","")):
            with self.assertRaises(ValueError):
                discover("/root/repo", self.installed, "test")
        with self.assertRaises(ValueError):
            validate({"channel":"test","installed":"invalid","candidate":None})
        with self.assertRaises(ValueError):
            discover("/root/repo", self.installed, "../main")

    def test_worker_accepts_only_check(self):
        payload = {"channel":"test","installed":CURRENT,"candidate":CANDIDATE}
        with patch("release_check_worker.discover", return_value=payload) as check:
            output = io.BytesIO()
            self.assertEqual(serve(io.BytesIO(b"INSTALL\n"), output, "repo", "file", "test"), 2)
            check.assert_not_called()
            self.assertEqual(serve(io.BytesIO(b"CHECK\n"), output, "repo", "file", "test"), 0)
            self.assertEqual(json.loads(output.getvalue()), payload)

    def test_ui_does_not_claim_candidate_is_approved(self):
        base = {"channel":"stable","installed":CURRENT}
        self.assertIn("не проверен", describe({**base,"candidate":CANDIDATE}))
        self.assertIn("Установлена опубликованная версия", describe({**base,"candidate":CURRENT}))
        self.assertIn("не опубликован", describe({**base,"candidate":None}))


class ReleaseSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_request_and_valid_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "check.sock")
            payload = {"channel":"test","installed":CURRENT,"candidate":CANDIDATE}
            requests = []
            async def handle(reader, writer):
                requests.append(await reader.readline())
                writer.write(json.dumps(payload).encode() + b"\n")
                await writer.drain()
                writer.close()
                await writer.wait_closed()
            server = await asyncio.start_unix_server(handle, path)
            async with server:
                self.assertEqual(await query(path), payload)
            self.assertEqual(requests,[b"CHECK\n"])

    async def test_missing_socket_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):
                await query(str(Path(tmp) / "absent.sock"))
