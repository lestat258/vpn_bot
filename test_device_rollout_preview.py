import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from device_rollout_preview import report,inventory


class RolloutPreviewTests(unittest.TestCase):
    def test_only_active_managed_and_exempt_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"data.db"
            with sqlite3.connect(p) as db:
                db.executescript("""
                    CREATE TABLE settings(key TEXT,value TEXT);
                    CREATE TABLE tariffs(id INTEGER,name TEXT);
                    INSERT INTO tariffs VALUES(1,'Month'),(2,'Admin Tariff'),(3,'Manual'),(4,'Campaign');
                    CREATE TABLE tariff_visibility(tariff_id INTEGER,scope TEXT,enabled INTEGER);
                    INSERT INTO tariff_visibility VALUES(3,'manual',0),(4,'campaign',1);
                    CREATE TABLE subscriptions(id INTEGER,telegram_id INTEGER,tariff_id INTEGER,
                         managed_by_vpn4us INTEGER,is_active INTEGER);
                    INSERT INTO subscriptions VALUES(1,111,1,1,1),(2,222,2,1,1),
                         (3,333,3,1,1),(4,444,4,1,1),(5,555,1,0,1),
                         (6,666,1,1,0),(7,777,9,1,1);
                """)
            before=p.read_bytes()
            emit=Mock()
            read=Mock(side_effect=[{"decision":"candidate","limit":0,"registered":2},ValueError("private")])
            counts=report(p,read=read,emit=emit)
            self.assertEqual(counts,{"candidate":1,"exempt":2,"held":2})
            self.assertEqual([x.args[1:] for x in read.call_args_list],[(1,111),(4,444)])
            self.assertNotIn("private",str(emit.call_args_list))
            self.assertEqual(before,p.read_bytes())

    def test_hold_reason_never_echoes_exception_details(self):
        from device_rollout_preview import hold_reason
        self.assertEqual(hold_reason(ValueError("Expiry mismatch")),"expiry")
        self.assertEqual(hold_reason(ValueError("secret URL")),"other_verification")
        self.assertEqual(hold_reason(RuntimeError("secret token")),"verification_error")
