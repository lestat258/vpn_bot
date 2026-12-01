import sqlite3
import tempfile
import unittest
from pathlib import Path
from web_admin_sessions import credentials,create,authenticated,revoke,revoke_all,digest,REMEMBER_TTL,NORMAL_TTL

class PersistentSessions(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.executemany("INSERT INTO settings VALUES(?,?)",[("admin_username","admin"),("admin_password","test-password"),("2fa_enabled","false")])
    def test_persistent_session_and_expiry(self):
        values=credentials(self.path)
        token,ttl=create(self.path,values,True,now=100)
        self.assertEqual(ttl,REMEMBER_TTL)
        self.assertTrue(authenticated(self.path,token,now=101))
        self.assertFalse(authenticated(self.path,token,now=100+ttl))
        self.assertFalse(authenticated(self.path,"bad",now=101))
        with sqlite3.connect(self.path) as db:
            row=db.execute("SELECT * FROM web_admin_sessions").fetchone()
            self.assertEqual(row[0],digest(token))
            self.assertNotIn(token,row)
            self.assertNotIn("test-password",row)
    def test_normal_logout_and_credential_change(self):
        values=credentials(self.path)
        token,ttl=create(self.path,values,False,now=100)
        self.assertEqual(ttl,NORMAL_TTL)
        other,_=create(self.path,values,True,now=100)
        revoke(self.path,token)
        self.assertFalse(authenticated(self.path,token,now=101))
        self.assertTrue(authenticated(self.path,other,now=101))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='true' WHERE key='2fa_enabled'")
        self.assertFalse(authenticated(self.path,other,now=101))
        with self.assertRaises(ValueError):
            create(self.path,values,True,now=100)
        fresh,_=create(self.path,credentials(self.path),True,now=101)
        revoke_all(self.path)
        self.assertFalse(authenticated(self.path,fresh,now=102))
