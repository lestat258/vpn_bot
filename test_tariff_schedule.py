import sqlite3,tempfile,unittest
from pathlib import Path
from datetime import datetime
import tariff_schedule as p
from broadcast_schedule import MSK

class TariffScheduleTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
              CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,is_active INTEGER);
              INSERT INTO tariffs VALUES(1,'Месяц',120,30,1),(2,'Trial',0,3,1),(3,'Admin Tariff',0,0,1);
              CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
              CREATE TABLE payments(id INTEGER,amount_rub REAL);
              INSERT INTO payments VALUES(1,120);
            """)
        self.due=int(datetime(2027,1,1,0,0,tzinfo=MSK).timestamp())
        self.when="2027-01-01T00:00"

    def schedule(self):
        return p.schedule(self.path,1,"120","150",self.when,now=self.due-3600)

    def test_exact_boundary_and_existing_orders_untouched(self):
        self.schedule()
        self.assertEqual(p.apply_due(self.path,now=self.due-1),0)
        with sqlite3.connect(self.path) as db:
            p.check_checkout(db,1,12000,now=self.due-1)
            with self.assertRaises(p.PriceChanged):
                p.check_checkout(db,1,12000,now=self.due)
        self.assertEqual(p.apply_due(self.path,now=self.due),1)
        self.assertEqual(p.apply_due(self.path,now=self.due+1),0)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT amount_rub FROM payments").fetchone(),(120,))
            self.assertEqual(db.execute("SELECT price_rub FROM tariffs WHERE id=1").fetchone(),(150,))
            p.check_checkout(db,1,15000,now=self.due+1)
            with self.assertRaises(p.PriceChanged):
                p.check_checkout(db,1,12000,now=self.due+1)

    def test_manual_price_change_not_overwritten(self):
        self.schedule()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE tariffs SET price_rub=130 WHERE id=1")
        self.assertEqual(p.apply_due(self.path,now=self.due),0)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT price_rub FROM tariffs WHERE id=1").fetchone(),(130,))
            self.assertEqual(db.execute("SELECT state FROM tariff_price_schedule_v23").fetchone(),("review",))

    def test_cancellation(self):
        jid=self.schedule()
        p.cancel(self.path,jid)
        self.assertEqual(p.apply_due(self.path,now=self.due),0)

    def test_public_price_only_selected_tariff(self):
        self.assertIsNone(p.public_price(self.path,now=self.due-1))
        with self.assertRaises(ValueError):
            p.select_public(self.path,2)
        p.select_public(self.path,1)
        self.schedule()
        self.assertEqual(p.public_price(self.path,now=self.due-1)["price_kopecks"],12000)
        self.assertIsNone(p.public_price(self.path,now=self.due))
        p.apply_due(self.path,now=self.due)
        result=p.public_price(self.path,now=self.due+1)
        self.assertEqual(result["price_kopecks"],15000)
        self.assertEqual(set(result),{"currency","price_kopecks","duration_days","as_of"})
