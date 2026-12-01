import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_transaction as tx
from release_build import build
from release_manifest import parse, verify

BASE = "a" * 40
TARGET = "b" * 40


class SignedReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app, self.target, self.state = [self.root / name for name in ("app", "target", "state")]
        for path in (self.app, self.target, self.state):
            path.mkdir(mode=0o700)
        (self.app / "handlers").mkdir()
        (self.target / "handlers").mkdir()
        (self.app / "handlers/admin.py").write_bytes(b"old")
        (self.app / "handlers/admin.py").chmod(0o640)
        (self.target / "handlers/admin.py").write_bytes(b"new")
        (self.target / "release_check.py").write_bytes(b"added")
        self.private, self.public = self.root / "private.pem", self.root / "public.pem"
        subprocess.run(["/usr/bin/openssl", "genpkey", "-algorithm", "ED25519", "-out", str(self.private)],
                       check=True, capture_output=True)
        subprocess.run(["/usr/bin/openssl", "pkey", "-in", str(self.private), "-pubout", "-out", str(self.public)],
                       check=True, capture_output=True)
        self.package = build(self.app, self.target, self.root / "package", channel="test",
                             base=BASE, target=TARGET, files=["handlers/admin.py", "release_check.py"],
                             private_key=self.private)

    def verify(self, **overrides):
        args = {"channel":"test","installed":BASE,"candidate":TARGET}
        args.update(overrides)
        return verify(self.package, self.public, self.app, **args)

    def transaction(self):
        manifest, changes = self.verify()
        return tx.prepare(self.app, self.state, manifest, changes)

    def test_signed_apply_commit_and_rollback(self):
        transaction = self.transaction()
        self.assertEqual(tx.read_phase(transaction), "prepared")
        tx.apply(self.app, transaction)
        self.assertEqual((self.app / "handlers/admin.py").read_bytes(), b"new")
        self.assertEqual((self.app / "release_check.py").read_bytes(), b"added")
        tx.commit(transaction)
        self.assertEqual(tx.read_phase(transaction), "committed")
        tx.rollback(self.app, transaction)
        self.assertEqual((self.app / "handlers/admin.py").read_bytes(), b"old")
        self.assertEqual((self.app / "handlers/admin.py").stat().st_mode & 0o777, 0o640)
        self.assertFalse((self.app / "release_check.py").exists())
        self.assertEqual(tx.read_phase(transaction), "rolled_back")

    def test_tampered_manifest_rejected(self):
        path = self.package / "manifest.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "signature"):
            self.verify()

    def test_tampered_payload_rejected(self):
        (self.package / "payload/handlers/admin.py").write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.verify()

    def test_wrong_channel_base_target_rejected(self):
        for overrides in ({"channel":"stable"}, {"installed":"c"*40}, {"candidate":"c"*40}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.verify(**overrides)

    def test_unexpected_and_symlink_payload_rejected(self):
        extra = self.package / "payload/extra.py"
        extra.write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "file list"):
            self.verify()
        extra.unlink()
        extra.symlink_to(self.private)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.verify()

    def test_local_edit_blocks_install(self):
        transaction = self.transaction()
        (self.app / "handlers/admin.py").write_bytes(b"local edit")
        with self.assertRaisesRegex(ValueError, "drift"):
            tx.apply(self.app, transaction)
        self.assertFalse((self.app / "release_check.py").exists())

    def test_rollback_does_not_overwrite_later_edit(self):
        transaction = self.transaction()
        tx.apply(self.app, transaction)
        tx.commit(transaction)
        (self.app / "handlers/admin.py").write_bytes(b"later edit")
        with self.assertRaisesRegex(ValueError, "Later source change"):
            tx.rollback(self.app, transaction)
        self.assertEqual((self.app / "handlers/admin.py").read_bytes(), b"later edit")
        self.assertTrue((self.app / "release_check.py").exists())

    def test_recover_partial_install(self):
        transaction = self.transaction()
        real_write = tx.atomic_write
        def fail_second(path, data, *args, **kwargs):
            if Path(path) == self.app / "release_check.py":
                raise OSError("simulated failure")
            return real_write(path, data, *args, **kwargs)
        with patch("release_transaction.atomic_write", side_effect=fail_second):
            with self.assertRaises(OSError):
                tx.apply(self.app, transaction)
        self.assertEqual(tx.read_phase(transaction), "applying")
        self.assertEqual((self.app / "handlers/admin.py").read_bytes(), b"new")
        tx.rollback(self.app, transaction)
        self.assertEqual((self.app / "handlers/admin.py").read_bytes(), b"old")
        self.assertFalse((self.app / "release_check.py").exists())

    def test_corrupted_backup_refuses_rollback_before_writes(self):
        transaction = self.transaction()
        tx.apply(self.app, transaction)
        (transaction / "0.before").write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "Damaged backup"):
            tx.rollback(self.app, transaction)
        self.assertEqual((self.app / "handlers/admin.py").read_bytes(), b"new")

    def test_path_policy(self):
        data = json.loads((self.package / "manifest.json").read_bytes())
        for path in ("../escape.py", "/root/file.py", ".env", "data.db", "deploy/run.py",
                     "release_manifest.py", "templates/../bot.py", "handlers//admin.py",
                     "handlers/test_secret.py"):
            data["files"][0]["path"] = path
            with self.subTest(path=path), self.assertRaises(ValueError):
                parse(json.dumps(data).encode())

    def test_duplicate_json_key_rejected(self):
        raw = (self.package / "manifest.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            parse(raw[:-1] + b',"format":1}')
