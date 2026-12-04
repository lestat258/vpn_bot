import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from cryptography.fernet import Fernet
from backup_crypto import decrypt_snapshot
from deploy.panel_backup_offline import panel_snapshot


class PanelBackupTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.source=self.root/"panel.db"
        self.key=self.root/"private.key"
        self.key.write_bytes(Fernet.generate_key())
        self.key.chmod(0o600)
        self.destination=self.root/"backups"
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("CREATE TABLE inbounds(id INTEGER); CREATE TABLE settings(key,value); INSERT INTO inbounds VALUES(42);")

    def test_encrypted_round_trip_separate_from_live_db(self):
        archive=panel_snapshot(self.source,self.destination,self.key,label="test-isolated")
        self.assertTrue(archive.name.startswith("panel-test-isolated-"))
        self.assertEqual(archive.stat().st_mode&0o777,0o600)
        self.assertNotEqual(archive.read_bytes()[:16],b"SQLite format 3\x00")
        restored=decrypt_snapshot(archive,self.root/"restored.db",self.key)
        with closing(sqlite3.connect(restored)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(),[("ok",)])
            self.assertEqual(db.execute("SELECT id FROM inbounds").fetchall(),[(42,)])
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute("SELECT id FROM inbounds").fetchall(),[(42,)])
        self.assertEqual(list(self.destination.iterdir()),[archive])

    def test_invalid_source_key_and_scope_refused(self):
        with self.assertRaises(ValueError):
            panel_snapshot(self.source,self.destination,self.key,label="unknown")
        self.key.chmod(0o644)
        with self.assertRaises(ValueError):
            panel_snapshot(self.source,self.destination,self.key,label="test-isolated")
        self.key.chmod(0o600)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DROP TABLE inbounds")
        with self.assertRaises(ValueError):
            panel_snapshot(self.source,self.destination,self.key,label="test-isolated")
        self.assertEqual(list(self.destination.iterdir()),[])
