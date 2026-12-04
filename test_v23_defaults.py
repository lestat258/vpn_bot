import sqlite3,unittest
from v23_defaults import apply

class DefaultMigrationTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,
              traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
          INSERT INTO tariffs VALUES(1,'Месяц',120,30,0,3,1);
          INSERT INTO settings VALUES('tax_enabled','true'),('referral_accrual_enabled','true'),
              ('auto_renew_enabled','true'),('ios_icons_enabled','false'),
              ('lifecycle_sync_enabled','false'),('sync_interval_minutes','10');
        """)

    def test_idempotence_and_preservation(self):
        self.assertEqual(apply(self.db),"created")
        self.assertEqual(apply(self.db),"existing")
        self.assertEqual(self.db.execute("SELECT * FROM tariffs ORDER BY id").fetchall(),
                         [(1,'Месяц',120,30,0,3,1),(2,'Admin Tariff',0,0,0,0,0)])
        vals=dict(self.db.execute("SELECT key,value FROM settings"))
        for k,v in (("tax_enabled","true"),("referral_accrual_enabled","true"),
                    ("auto_renew_enabled","true"),("ios_icons_enabled","false"),
                    ("lifecycle_sync_enabled","false"),("sync_interval_minutes","10"),
                    ("lifecycle_repair_enabled","false"),("expired_archive_enabled","false")):
            self.assertEqual(vals[k],v)
        self.assertNotIn("website_monthly_tariff_id",vals)

    def test_missing_icons_and_auto_renew_safe_defaults(self):
        self.db.execute("DELETE FROM settings WHERE key IN ('ios_icons_enabled','auto_renew_enabled')")
        apply(self.db)
        vals=dict(self.db.execute("SELECT key,value FROM settings"))
        self.assertEqual(vals["ios_icons_enabled"],"true")
        self.assertEqual(vals["auto_renew_enabled"],"false")

    def test_existing_noncanonical_admin_tariff_not_modified(self):
        self.db.execute("INSERT INTO tariffs VALUES(10,' admin tariff ',0,12,5,3,1)")
        self.assertEqual(apply(self.db),"review")
        self.assertEqual(self.db.execute("SELECT * FROM tariffs WHERE id=10").fetchone(),
                         (10,' admin tariff ',0,12,5,3,1))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tariffs").fetchone(),(2,))
