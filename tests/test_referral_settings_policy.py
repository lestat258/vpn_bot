import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from referral_settings_policy import status, save, StalePolicy

class ReferralPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.db"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.executemany("INSERT INTO settings VALUES(?,?)", [
                ("referral_accrual_enabled","true"),
                ("referral_redeem_enabled","true")])
            db.execute("CREATE TABLE referral_purchase_awards(payment_id TEXT,centidays INTEGER)")
            db.execute("INSERT INTO referral_purchase_awards VALUES('test',300)")

    def form(self):
        return dict(revision=status(self.path)["revision"],
                    threshold_0="1",name_0="Test",rate_0="15",
                    threshold_1="5",name_1="Partner",rate_1="25")

    def test_save_preserves_flags_and_awards(self):
        self.assertTrue(save(self.path,self.form()))
        view = status(self.path)
        self.assertEqual(view["rows"][0],(1,"Test",15))
        self.assertTrue(view["requested"])
        self.assertTrue(view["redemption_requested"])
        self.assertEqual(len(view["history"]),1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT * FROM referral_purchase_awards").fetchall(),[("test",300)])

    def test_invalid_policy(self):
        form = self.form()
        form["rate_1"]="101"
        before = status(self.path)
        with self.assertRaises(ValueError):
            save(self.path,form)
        self.assertEqual(status(self.path),before)

    def test_stale_revision(self):
        form = self.form()
        save(self.path,form)
        with self.assertRaises(StalePolicy):
            save(self.path,form)

    def test_noop(self):
        save(self.path,self.form())
        self.assertFalse(save(self.path,self.form()))
        self.assertEqual(len(status(self.path)["history"]),1)

if __name__ == "__main__":
    unittest.main()
