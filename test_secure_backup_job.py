import contextlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from backup_crypto import decrypt_snapshot
import secure_backup_job as job


class SecureBackupJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "source.db"
        self.key = self.root / "backup.key"
        self.key.write_bytes(Fernet.generate_key())
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE payments (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO payments VALUES (1)")
        self.backups = self.root / "backups"
        for patcher in (patch.object(job,"DB_PATH",str(self.db)),
                        patch.object(job,"DATA_DIR",self.root),
                        patch.object(job,"BACKUP_DIR",str(self.backups)),
                        patch.dict(os.environ,{"VPN4US_BACKUP_KEY_FILE":str(self.key),"VPN4US_BACKUP_KEEP":"14"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def verify_copy(self, archive):
        restored = self.root / "restored.db"
        decrypt_snapshot(archive, restored, self.key)
        with contextlib.closing(sqlite3.connect(restored)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),[("ok",)])
            self.assertEqual(db.execute("SELECT id FROM payments").fetchall(),[(1,)])
        self.assertNotEqual(archive.read_bytes()[:16],b"SQLite format 3\x00")
        self.assertEqual(archive.stat().st_mode & 0o777,0o600)

    async def test_local_copy_does_not_contact_telegram(self):
        with patch.object(job,"Bot") as bot:
            archive = await job.run(deliver=False)
        bot.assert_not_called()
        self.assertFalse(archive.with_suffix(".sent").exists())
        self.verify_copy(archive)

    async def test_delivery_success_marks_archive(self):
        bot = AsyncMock()
        with patch.object(job,"Bot",return_value=bot), patch.object(job,"get_setting",side_effect=lambda key: "42" if key=="admin_id" else "fake"), patch.object(job,"decrypt",return_value="fake"):
            archive = await job.run()
        bot.send_document.assert_awaited_once()
        self.assertEqual(bot.send_document.await_args.args[0],42)
        bot.session.close.assert_awaited_once()
        self.assertTrue(archive.with_suffix(".sent").exists())
        self.verify_copy(archive)

    async def test_failed_delivery_preserves_copy_and_no_false_marker(self):
        bot = AsyncMock()
        bot.send_document.side_effect = TimeoutError()
        with patch.object(job,"Bot",return_value=bot), patch.object(job,"get_setting",side_effect=lambda key: "42" if key=="admin_id" else "fake"), patch.object(job,"decrypt",return_value="fake"):
            with self.assertRaises(TimeoutError):
                await job.run()
        archives = list((self.backups/"secure").glob("db-*.enc"))
        self.assertEqual(len(archives),1)
        self.assertFalse(archives[0].with_suffix(".sent").exists())
        self.verify_copy(archives[0])
