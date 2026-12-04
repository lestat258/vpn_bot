"""Explicit draft save/load/consumption, no network."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import broadcast_drafts as d
import broadcast_queue as q


class DraftTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('admin_id','42');
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,referrer_id INTEGER,is_blocked INTEGER);
                INSERT INTO users VALUES(1,0,0);
                CREATE TABLE subscriptions(telegram_id INTEGER,is_active INTEGER,end_date TEXT);
                CREATE TABLE payments(telegram_id INTEGER,status TEXT,tariff_id INTEGER,amount_rub INTEGER);
                CREATE TABLE broadcasts(id INTEGER PRIMARY KEY,message TEXT,filter TEXT,status TEXT,total_sent INTEGER DEFAULT 0,sent_at TEXT);
            """)

    def save(self,**kwargs):
        return d.save(self.path,"web",42,"hello",None,None,"all","",None,**kwargs)

    def test_explicit_save_is_not_enqueue_and_consumption_atomic(self):
        ref=self.save()
        self.assertEqual(d.load(self.path,"web",42)["draft_ref"],ref)
        self.assertIsNone(d.load(self.path,"telegram",42))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM broadcasts").fetchone()[0],0)
        with self.assertRaises(ValueError):
            q.enqueue(self.path,"hello","all","",(9,),draft_ref=ref)
        self.assertIsNotNone(d.load(self.path,"web",42))
        q.enqueue(self.path,"hello","all","",(1,),draft_ref=ref)
        self.assertIsNone(d.load(self.path,"web",42))
        with self.assertRaises(ValueError):
            q.enqueue(self.path,"hello","all","",(1,),draft_ref=ref)

    def test_stale_revision_and_owner(self):
        old=self.save()
        new=self.save(expected=old)
        self.assertNotEqual(old,new)
        with self.assertRaises(ValueError):
            self.save(expected=old)
        with self.assertRaises(ValueError):
            d.load(self.path,"web",43)

    def test_expired_schedule_requires_new_confirmation(self):
        with patch("broadcast_drafts.time.time",return_value=100):
            d.save(self.path,"telegram",42,"hello",None,None,"all","",200)
        with patch("broadcast_drafts.time.time",return_value=201):
            saved=d.load(self.path,"telegram",42)
        self.assertTrue(saved["expired_schedule"])
        self.assertIsNone(saved["due_at"])
