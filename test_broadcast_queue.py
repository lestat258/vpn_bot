"""Durable broadcast queue regression tests: isolated SQLite only."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
import broadcast_queue as q
import broadcast_guard as guard


class BroadcastQueueTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,referrer_id INTEGER,is_blocked INTEGER);
                INSERT INTO users VALUES(1,0,0),(2,0,0),(3,0,1);
                CREATE TABLE subscriptions(telegram_id INTEGER,is_active INTEGER,end_date TEXT);
                INSERT INTO subscriptions VALUES(1,1,'');
                CREATE TABLE payments(telegram_id INTEGER,status TEXT,tariff_id INTEGER,amount_rub INTEGER);
                CREATE TABLE broadcasts(id INTEGER PRIMARY KEY,message TEXT,filter TEXT,status TEXT,
                    total_sent INTEGER DEFAULT 0,sent_at TEXT);
                INSERT INTO broadcasts(message,filter,status) VALUES('legacy','all','pending');
            """)

    def enqueue(self,**kwargs):
        return q.enqueue(self.path,"hello","all","",(1,2),now=100,**kwargs)

    def states(self,bid):
        with sqlite3.connect(self.path) as db:
            return dict(db.execute("SELECT telegram_id,state FROM broadcast_recipients_v23 WHERE broadcast_id=?",(bid,)))

    def test_schedule_and_legacy_rows_ignored(self):
        bid=self.enqueue(due_at=200)
        self.assertIsNone(q.next_job(self.path,199))
        self.assertEqual(q.next_job(self.path,200)[0],bid)
        self.assertEqual(self.states(bid),{1:"pending",2:"pending"})

    def test_crash_recovery_does_not_repeat_claimed_recipient(self):
        bid=self.enqueue()
        q.next_job(self.path,100)
        self.assertEqual(q.claim_recipient(self.path,bid,101),1)
        q.recover_interrupted(self.path,102)
        q.next_job(self.path,102)
        self.assertEqual(q.claim_recipient(self.path,bid,103),2)
        q.record(self.path,bid,2,"sent",None,104)
        self.assertIsNone(q.claim_recipient(self.path,bid,104))
        self.assertEqual(q.finish(self.path,bid,104),{"unknown":1,"sent":1})
        self.assertIsNone(q.next_job(self.path,105))

    def test_blocked_recipient_is_skipped(self):
        bid=self.enqueue()
        q.next_job(self.path,100)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=1")
        self.assertEqual(q.claim_recipient(self.path,bid,101),2)
        self.assertEqual(self.states(bid)[1],"skipped")

    def test_cancel_only_pending(self):
        bid=self.enqueue(due_at=200)
        q.cancel(self.path,bid,110)
        self.assertIsNone(q.next_job(self.path,200))
        self.assertEqual(self.states(bid),{1:"skipped",2:"skipped"})
        with self.assertRaises(ValueError):
            q.cancel(self.path,bid,120)
        bid=self.enqueue()
        q.next_job(self.path,100)
        with self.assertRaises(ValueError):
            q.cancel(self.path,bid,101)

    def test_expired_schedule_does_not_send(self):
        bid=self.enqueue()
        job=q.next_job(self.path,100+q.MAX_LATENESS+1)
        self.assertEqual(job[0],bid)
        self.assertIsNone(q.claim_recipient(self.path,bid,100+q.MAX_LATENESS+1))
        self.assertEqual(self.states(bid),{1:"skipped",2:"skipped"})

    def test_enqueue_rechecks_snapshot(self):
        with self.assertRaises(ValueError):
            q.enqueue(self.path,"hello","all","",(1,),now=100)

    def test_audience_does_not_expand_after_confirmation(self):
        bid=self.enqueue()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO users VALUES(4,0,0)")
        q.next_job(self.path,100)
        self.assertEqual(self.states(bid),{1:"pending",2:"pending"})

    def test_database_restore_cannot_repeat_an_attempt(self):
        bid=self.enqueue()
        snapshot=self.path.with_name("snapshot.db")
        with sqlite3.connect(self.path) as source, sqlite3.connect(snapshot) as destination:
            source.backup(destination)
        job=q.next_job(self.path,100)
        uid=q.claim_recipient(self.path,bid,101)
        self.assertTrue(guard.claim(self.path,job[4],job[5],uid))
        q.record(self.path,bid,uid,"sent",None,102)
        with sqlite3.connect(snapshot) as source, sqlite3.connect(self.path) as destination:
            source.backup(destination)
        restored=q.next_job(self.path,103)
        uid=q.claim_recipient(self.path,bid,104)
        self.assertEqual(uid,1)
        self.assertFalse(guard.claim(self.path,restored[4],restored[5],uid))
        q.record(self.path,bid,uid,"unknown","attempt_guard",105)
        uid=q.claim_recipient(self.path,bid,106)
        self.assertEqual(uid,2)
        self.assertTrue(guard.claim(self.path,restored[4],restored[5],uid))

    def test_guard_lost_after_migration_invalidates_old_queue(self):
        bid=self.enqueue()
        guard.guard_path(self.path).unlink()
        q.next_job(self.path,100)
        self.assertIsNone(q.claim_recipient(self.path,bid,101))
        self.assertEqual(self.states(bid),{1:"skipped",2:"skipped"})

    def test_journal_pages_and_counts(self):
        bid=self.enqueue()
        q.next_job(self.path,100)
        uid=q.claim_recipient(self.path,bid,101)
        q.record(self.path,bid,uid,"sent",None,102)
        data=q.delivery_page(self.path,bid,1,1)
        self.assertEqual(data["counts"],{"pending":1,"sent":1})
        self.assertEqual(data["pages"],2)
        self.assertEqual(data["rows"][0][0],1)
        self.assertIsNone(q.delivery_page(self.path,1))
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE users ADD COLUMN username TEXT")
            db.execute("ALTER TABLE users ADD COLUMN first_name TEXT")
            db.execute("UPDATE users SET username='test',first_name='Test' WHERE telegram_id=1")
        filtered=q.delivery_page(self.path,bid,state="sent")
        self.assertEqual(filtered["total"],2)
        self.assertEqual(filtered["counts"],{"pending":1,"sent":1})
        self.assertEqual(len(filtered["rows"]),1)
        self.assertEqual(filtered["rows"][0][4:],("Test","test"))
        with self.assertRaises(ValueError):
            q.delivery_page(self.path,bid,state="bad")

    def test_past_schedule_rejected(self):
        with self.assertRaises(ValueError):
            self.enqueue(due_at=99)

    def test_duplicate_delivery_result_rejected(self):
        bid=self.enqueue()
        q.next_job(self.path,100)
        uid=q.claim_recipient(self.path,bid,101)
        q.record(self.path,bid,uid,"sent",None,102)
        with self.assertRaises(RuntimeError):
            q.record(self.path,bid,uid,"sent",None,103)

    def test_cancelled_template_preserves_all_fields_and_new_job_is_independent(self):
        message="<b>Новость</b> {referral_link}"
        photo=b"jpeg"
        button=("Поделиться","{referral_share}")
        ids="1, 2"
        bid=q.enqueue(self.path,message,"individual",ids,(1,2),photo,button,due_at=200,now=100)
        q.cancel(self.path,bid,110)
        before=self.path.read_bytes()
        saved=q.repeat_content(self.path,bid)
        self.assertEqual(saved,dict(message=message,photo=photo,button=button,kind="individual",ids=ids,legacy=False))
        self.assertEqual(self.path.read_bytes(),before)
        self.assertIsNone(q.next_job(self.path,200))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=2")
        with self.assertRaises(ValueError):
            q.enqueue(self.path,message,"individual",ids,(1,2),photo,button,now=201)
        fresh=q.enqueue(self.path,message,"individual",ids,(1,),photo,button,now=201)
        self.assertNotEqual(bid,fresh)
        self.assertEqual(self.states(bid),{1:"skipped",2:"skipped"})
        self.assertEqual(self.states(fresh),{1:"pending"})
        self.assertEqual(q.next_job(self.path,201)[0],fresh)

    def test_cancelled_photo_only_and_legacy_erased_media(self):
        bid=q.enqueue(self.path,"","individual","1",(1,),photo=b"jpeg",now=100)
        q.cancel(self.path,bid,110)
        self.assertEqual(q.repeat_content(self.path,bid)["photo"],b"jpeg")
        self.assertEqual(q.repeat_content(self.path,bid)["message"],"")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE broadcast_queue_v23 SET photo=NULL,button_json=NULL,message='' WHERE broadcast_id=?",(bid,))
            db.execute("UPDATE broadcasts SET message='[Фото] Старая подпись' WHERE id=?",(bid,))
        saved=q.repeat_content(self.path,bid)
        self.assertEqual(saved,dict(message="Старая подпись",photo=None,button=None,kind="individual",ids="1",legacy=True))
        self.assertIsNone(q.next_job(self.path,200))

    def test_repeat_refuses_pending_or_running(self):
        bid=self.enqueue()
        with self.assertRaises(ValueError):
            q.repeat_content(self.path,bid)
        q.next_job(self.path,100)
        with self.assertRaises(ValueError):
            q.repeat_content(self.path,bid)


if __name__=="__main__":
    unittest.main()
