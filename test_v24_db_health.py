import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch,Mock
import database
from server_manager import ServerManager

class DatabaseTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db.sqlite"
        self.pool=database.ConnectionPool()
        self.addCleanup(self.close_pool)
        for p in (patch.object(database,"DB_PATH",str(self.path)),patch.object(database,"_pool",self.pool)):
            p.start()
            self.addCleanup(p.stop)
        with database.get_db() as db:
            db.execute("CREATE TABLE sample(id INTEGER)")

    def close_pool(self):
        for db in self.pool._connections:
            db.close()

    def test_interrupted_transaction_does_not_leak(self):
        with self.assertRaises(KeyboardInterrupt):
            with database.get_db() as db:
                db.execute("INSERT INTO sample VALUES(1)")
                raise KeyboardInterrupt
        with database.get_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sample").fetchone()[0],0)
            self.assertFalse(db.in_transaction)

    def test_reused_connection_resets_row_factory_and_fk(self):
        with database.get_db() as db:
            db.row_factory=None
            db.execute("PRAGMA foreign_keys=OFF")
        with database.get_db() as db:
            self.assertIs(db.row_factory,sqlite3.Row)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0],1)

    def test_cursor_closed_after_context(self):
        with database.get_db_cursor() as c:
            c.execute("SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            c.fetchone()

class HealthTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db.sqlite"
        self.manager=ServerManager()
        self.manager.db_path=self.path
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,name TEXT,
                status TEXT,last_check TEXT,online_count INTEGER);
                INSERT INTO servers VALUES(1,'https://panel.invalid','fake','Test','unknown',NULL,12);
                CREATE TABLE server_status_history(server_id,status,online_count,load_cpu,load_memory);""")
        self.api=Mock()
        p=patch("xui_client.XUIClient",return_value=self.api)
        self.factory=p.start()
        self.addCleanup(p.stop)

    def test_verified_read_deduplicates_and_closes(self):
        self.api._request.return_value={"success":True,"obj":[{"settings":{"clients":[{"email":"a"}]}},{"settings":{"clients":[{"email":"a"},{"email":"b"}]}}]}
        result=self.manager.check_server_health(1)
        self.assertEqual(result["registered_count"],2)
        self.factory.assert_called_once_with("https://panel.invalid","fake",timeout=3,max_retries=1)
        self.api.session.close.assert_called_once()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status,online_count FROM servers").fetchone(),("online",2))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM server_status_history").fetchone()[0],1)

    def test_unverified_read_does_not_erase_count(self):
        self.api._request.return_value=None
        self.assertEqual(self.manager.check_server_health(1)["status"],"offline")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT online_count FROM servers").fetchone()[0],12)

    def test_remote_plain_http_never_probed(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE servers SET url='http://panel.invalid'")
        self.assertEqual(self.manager.check_server_health(1)["status"],"error")
        self.factory.assert_not_called()

    def test_stale_health_does_not_overwrite_new_settings(self):
        def changed(*args):
            with closing(sqlite3.connect(self.path)) as db,db:
                db.execute("UPDATE servers SET api_token='new'")
            return {"success":True,"obj":[]}
        self.api._request.side_effect=changed
        self.assertEqual(self.manager.check_server_health(1)["status"],"error")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status FROM servers").fetchone()[0],"unknown")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM server_status_history").fetchone()[0],0)
