import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from catalog_admin import create_server,update_server,edit_server_snapshot,remove_server,CatalogConflict
from encryption import EncryptionManager


class ServerCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db.sqlite"
        self.secret=b"synthetic-signing-secret"
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE servers(id INTEGER PRIMARY KEY,name TEXT,url TEXT,api_token TEXT,
                is_active INTEGER,status TEXT,sub_url TEXT DEFAULT '');
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,server_id INTEGER);
            """)
        self.sid=create_server(self.path,"Test","https://example.invalid/panel/","Bearer synthetic-token","https://sub.invalid/")

    def snapshot(self):
        return edit_server_snapshot(self.path,self.sid,self.secret)

    def update(self,expected,**changes):
        args=dict(name="New",url="https://example.invalid/panel",token="",sub_url="https://sub.invalid/")
        args.update(changes)
        update_server(self.path,self.sid,**args,expected=expected,secret=self.secret)

    def test_shared_server_identity_excludes_credentials(self):
        from catalog_admin import server_identity
        self.assertEqual(server_identity(self.path,self.sid),{"id":self.sid,"name":"Test"})
        with self.assertRaises(CatalogConflict):
            server_identity(self.path,9999)

    def test_create_and_rotate_without_exposure(self):
        safe,rev=self.snapshot()
        self.assertNotIn("api_token",safe)
        self.assertNotIn("synthetic-token",str(safe)+rev)
        with closing(sqlite3.connect(self.path)) as db:
            before=db.execute("SELECT api_token FROM servers").fetchone()[0]
        self.assertEqual(EncryptionManager(self.path).decrypt(before),"synthetic-token")
        self.update(rev)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT api_token FROM servers").fetchone()[0],before)
        self.update(self.snapshot()[1],token="rotated")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(EncryptionManager(self.path).decrypt(db.execute("SELECT api_token FROM servers").fetchone()[0]),"rotated")

    def test_duplicates_bad_urls_and_tokens(self):
        for url in ("http://example.invalid","https://user:pass@example.invalid","https://example.invalid:99999",
                    "https://example.invalid/?","https://example.invalid/panel/"):
            with self.subTest(url=url),self.assertRaises(ValueError):
                create_server(self.path,"Other",url,"token")
        for token in ("","Bearer ","bad token"):
            with self.assertRaises(ValueError): create_server(self.path,"Other","https://other.invalid",token)
        with self.assertRaises(ValueError): create_server(self.path,"Other","https://other.invalid","token","https://sub.invalid/no-slash")

    def test_stale_edit_and_linked_server(self):
        old=self.snapshot()[1]
        self.update(old)
        with self.assertRaises(CatalogConflict): self.update(old,name="Stale")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO subscriptions VALUES(1,?)",(self.sid,))
        with self.assertRaises(ValueError): self.update(self.snapshot()[1],url="https://other.invalid")
        with self.assertRaises(ValueError): remove_server(self.path,self.sid)
        self.update(self.snapshot()[1],name="Allowed")
        self.assertEqual(self.snapshot()[0]["name"],"Allowed")

    def test_unlinked_endpoint_can_change(self):
        self.update(self.snapshot()[1],url="https://other.invalid/")
        self.assertEqual(self.snapshot()[0]["url"],"https://other.invalid")

    def test_isolated_loopback_allowed_but_remote_http_not_allowed(self):
        for url in ("http://127.0.0.1:18253/panel/","http://[::1]:18253/panel/"):
            tid=create_server(self.path,"Isolated",url,"token")
            self.assertEqual(edit_server_snapshot(self.path,tid,self.secret)[0]["url"],url.rstrip("/"))
        for url in ("http://localhost:18253/panel","http://127.0.0.2:18253/panel","http://example.invalid"):
            with self.assertRaises(ValueError):
                create_server(self.path,"Invalid",url,"token")
