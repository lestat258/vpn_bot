import contextlib
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from release_build import build
from release_engine import Engine, locked
import release_transaction as tx

BASE = "a" * 40
TARGET = "b" * 40


class FakeServices:
    def __init__(self):
        self.events = []
        self.fail_health = 0

    def preflight(self):
        self.events.append("preflight")

    def stop(self):
        self.events.append("stop")

    def start(self):
        self.events.append("start")

    def health(self):
        self.events.append("health")
        if self.fail_health:
            self.fail_health -= 1
            raise RuntimeError("simulated health failure")

    def invalidate_cache(self, manifest):
        self.events.append("cache")


class EngineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.app, self.state, target = [root / n for n in ("app", "state", "target")]
        for path in (self.app, self.state, target):
            path.mkdir(mode=0o700)
        self.source = self.app / "bot.py"
        self.source.write_bytes(b"VERSION = 1\n")
        (target / "bot.py").write_bytes(b"VERSION = 2\n")
        (target / "release_check.py").write_bytes(b"VERSION = 2\n")
        (self.state / "installed-revision").write_text(BASE + "\n")
        self.db = root / "data.db"
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE payments (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO payments VALUES (1)")
        private, public = root / "private.pem", root / "public.pem"
        subprocess.run(["/usr/bin/openssl","genpkey","-algorithm","ED25519","-out",str(private)],
                       check=True,capture_output=True)
        subprocess.run(["/usr/bin/openssl","pkey","-in",str(private),"-pubout","-out",str(public)],
                       check=True,capture_output=True)
        self.package = build(self.app,target,root/"package",channel="test",base=BASE,target=TARGET,
                             files=["bot.py","release_check.py"],private_key=private)
        self.services = FakeServices()
        self.lock = root / "release.lock"
        self.engine = Engine(app=self.app,state=self.state,db=self.db,public_key=public,
                             channel="test",services=self.services,lock_path=self.lock)

    def test_install_backup_health_and_manual_rollback_preserve_new_payments(self):
        transaction = self.engine.install(self.package,TARGET)
        self.assertEqual(self.engine.revision(),TARGET)
        self.assertEqual(self.source.read_bytes(),b"VERSION = 2\n")
        self.assertEqual(self.services.events,["preflight","stop","cache","start","health"])
        self.assertEqual(tx.read_phase(transaction),"committed")
        self.assertFalse(self.engine.pending.exists())
        with contextlib.closing(sqlite3.connect(transaction/"database.before.db")) as db:
            self.assertEqual(db.execute("SELECT id FROM payments").fetchall(),[(1,)])
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO payments VALUES (2)")
        self.engine.rollback(TARGET)
        self.assertEqual(self.engine.revision(),BASE)
        self.assertEqual(self.source.read_bytes(),b"VERSION = 1\n")
        self.assertFalse((self.app/"release_check.py").exists())
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT id FROM payments ORDER BY id").fetchall(),[(1,),(2,)])

    def test_failed_health_automatically_restores_source_and_revision(self):
        self.services.fail_health = 1
        with self.assertRaisesRegex(RuntimeError,"simulated health"):
            self.engine.install(self.package,TARGET)
        self.assertEqual(self.engine.revision(),BASE)
        self.assertEqual(self.source.read_bytes(),b"VERSION = 1\n")
        self.assertEqual(self.services.events,["preflight","stop","cache","start","health",
                                                "stop","cache","start","health"])
        self.assertFalse(self.engine.pending.exists())

    def test_failed_recovery_is_durable_and_can_be_retried(self):
        self.services.fail_health = 2
        with self.assertRaises(RuntimeError):
            self.engine.install(self.package,TARGET)
        self.assertTrue(self.engine.pending.exists())
        with self.assertRaisesRegex(ValueError,"Recovery required"):
            self.engine.install(self.package,TARGET)
        transaction = self.engine.recover()
        self.assertEqual(tx.read_phase(transaction),"rolled_back")
        self.assertFalse(self.engine.pending.exists())
        self.assertEqual(self.engine.revision(),BASE)

    def test_wrong_package_does_not_stop_services(self):
        with self.assertRaises(ValueError):
            self.engine.install(self.package,"c"*40)
        self.assertEqual(self.services.events,["preflight"])
        self.assertEqual(self.source.read_bytes(),b"VERSION = 1\n")

    def test_lock_prevents_parallel_operations(self):
        with locked(self.lock):
            with self.assertRaises(BlockingIOError):
                self.engine.install(self.package,TARGET)
        self.assertEqual(self.services.events,[])

    def test_backup_failure_prevents_source_install(self):
        with patch("release_engine.backup_database",side_effect=OSError("backup failed")):
            with self.assertRaisesRegex(OSError,"backup failed"):
                self.engine.install(self.package,TARGET)
        self.assertEqual(self.source.read_bytes(),b"VERSION = 1\n")
        self.assertFalse((self.app/"release_check.py").exists())
        self.assertEqual(self.engine.revision(),BASE)
        self.assertFalse(self.engine.pending.exists())

    def test_manual_rollback_rejects_later_source_change_before_stop(self):
        self.engine.install(self.package,TARGET)
        self.source.write_bytes(b"VERSION = 3\n")
        self.services.events.clear()
        with self.assertRaisesRegex(ValueError,"Source drift"):
            self.engine.rollback(TARGET)
        self.assertEqual(self.services.events,["preflight"])
        self.assertEqual(self.source.read_bytes(),b"VERSION = 3\n")
