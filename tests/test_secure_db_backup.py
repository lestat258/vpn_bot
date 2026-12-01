import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from cryptography.fernet import Fernet, InvalidToken
from db_snapshot import create_snapshot
from backup_crypto import encrypt_snapshot, decrypt_snapshot

class SecureBackupTests(unittest.TestCase):
    def test_wal_snapshot_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            key = p / "key"
            key.write_bytes(Fernet.generate_key())
            with closing(sqlite3.connect(p / "source.db")) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE users (id INTEGER)")
                db.execute("INSERT INTO users VALUES (42)")
                db.commit()
                snapshot = create_snapshot(p / "source.db", p / "snapshot.db")
                archive = encrypt_snapshot(snapshot, p / "backup.enc", key)
                restored = decrypt_snapshot(archive, p / "restored.db", key)
                with closing(sqlite3.connect(restored)) as result:
                    self.assertEqual(result.execute("SELECT id FROM users").fetchall(), [(42,)])
                    self.assertEqual(result.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                key.write_bytes(Fernet.generate_key())
                with self.assertRaises(InvalidToken):
                    decrypt_snapshot(archive, p / "wrong.db", key)
                self.assertFalse((p / "wrong.db").exists())

if __name__ == "__main__":
    unittest.main()
