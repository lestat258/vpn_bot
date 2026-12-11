import sqlite3,tempfile,unittest,os
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from datetime import datetime,timezone
from operations_audit import queues,observations
from backup_verification import verify,latest_evidence
from worker_observation import Workers
from system_monitor import record_cycle,history


class OperationsTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.path=self.root/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,amount_rub REAL,status TEXT,tariff_id INTEGER,origin TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER,payment_state TEXT,vpn_state TEXT,tax_state TEXT,refund_state TEXT,updated_at TEXT);
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);""")

    def add(self,i,*,status="pending",origin="native",payment="verified",vpn="not_started",tax="skipped",refund="none",stamp="1970-01-01 00:01:40"):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO payments VALUES(?,?,100,?,1,?)",(i,str(i),status,origin))
            db.execute("INSERT INTO payment_processing VALUES(?,0,?,?,?,?,?)",(str(i),payment,vpn,tax,refund,stamp))

    def test_queue_scope_age_review_and_no_mutation(self):
        self.add(1)
        self.add(2,payment="not_verified")
        self.add(3,origin="historical")
        self.add(4,vpn="needs_review")
        self.add(5,vpn="done",tax="queued",status="paid")
        self.add(6,vpn="done",refund="full_processing",status="paid")
        self.add(7,stamp="invalid")
        before=self.path.read_bytes()
        result={r["key"]:r for r in queues(self.path,now=2000)}
        self.assertEqual((result["fulfillment"]["pending"],result["fulfillment"]["review"],result["fulfillment"]["overdue"]),(2,1,1))
        self.assertEqual(result["fiscal"]["overdue"],1)
        self.assertEqual(result["refund"]["overdue"],1)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertNotIn(2,[r["id"] for r in result["fulfillment"]["orders"]])
        self.assertNotIn(3,[r["id"] for r in result["fulfillment"]["orders"]])

    def test_unknown_age_and_incident_recovery(self):
        self.add(1,stamp="invalid")
        self.assertEqual(queues(self.path,now=2000)[0]["state"],"unknown")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET updated_at='1970-01-01 00:01:40'")
        for t in (2000,2060,2120):
            record_cycle(self.path,observations(self.path,now=t),now=t)
        self.assertEqual(history(self.path)["events"][0]["kind"],"opened")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET vpn_state='done'")
        for t in (2180,2240):
            record_cycle(self.path,observations(self.path,now=t),now=t)
        self.assertEqual(history(self.path)["events"][0]["kind"],"recovered")

    def archive(self,wal=False):
        from cryptography.fernet import Fernet
        from db_snapshot import create_snapshot
        from backup_crypto import encrypt_snapshot
        self.key=self.root/"backup.key"
        self.key.write_bytes(Fernet.generate_key())
        self.key.chmod(0o600)
        folder=self.root/"backups"/"secure"
        folder.mkdir(parents=True)
        if wal:
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                snap=create_snapshot(self.path,self.root/"snapshot")
        else:
            snap=create_snapshot(self.path,self.root/"snapshot")
        self.archive_path=encrypt_snapshot(snap,folder/"db-20261211T010000Z-test.enc",self.key)
        return self.archive_path

    def test_backup_verification_no_plaintext_and_key_rotation(self):
        self.archive(wal=True)
        self.assertTrue(verify(self.path,now=100,keyfile=self.key))
        self.assertEqual(latest_evidence(self.path,now=100,keyfile=self.key)["state"],"ok")
        self.assertEqual(latest_evidence(self.path,now=100+27*3600,keyfile=self.key)["state"],"stale")
        self.assertEqual(list(self.archive_path.parent.glob("*")),[self.archive_path])
        from cryptography.fernet import Fernet
        self.key.write_bytes(Fernet.generate_key())
        self.assertEqual(latest_evidence(self.path,now=101,keyfile=self.key)["state"],"unknown")
        self.assertTrue(verify(self.path,now=102,keyfile=self.key))
        self.assertEqual(latest_evidence(self.path,now=102,keyfile=self.key)["state"],"bad")

    def test_backup_modified_missing_and_no_false_success(self):
        p=self.archive()
        self.assertTrue(verify(self.path,now=100,keyfile=self.key))
        p.write_bytes(b"invalid")
        self.assertEqual(latest_evidence(self.path,now=101,keyfile=self.key)["state"],"unknown")
        self.assertTrue(verify(self.path,now=102,keyfile=self.key))
        self.assertEqual(latest_evidence(self.path,now=102,keyfile=self.key)["state"],"bad")
        p.unlink()
        self.assertEqual(latest_evidence(self.path,now=103,keyfile=self.key)["state"],"missing")

    def test_worker_stale_and_done_do_not_restart(self):
        t=[0]
        workers=Workers(clock=lambda:t[0])
        task=Mock()
        task.done.return_value=False
        workers.attach("fiscal",task)
        self.assertEqual(workers.observe()["opsworker:fiscal"][1],"Ожидается первый цикл")
        workers.success("fiscal")
        self.assertEqual(workers.observe()["opsworker:fiscal"][1],"Цикл завершён")
        t[0]=601
        self.assertEqual(workers.observe()["opsworker:fiscal"][1],"Цикл не завершён")
        task.done.return_value=True
        self.assertEqual(workers.observe()["opsworker:fiscal"][1],"Задача остановлена")
        task.cancel.assert_not_called()
