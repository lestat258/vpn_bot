"""Shared tariff mutations must enforce identical rules for both admin surfaces."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from catalog_admin import create_tariff, update_tariff, archive_tariff, CatalogConflict


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"catalog.db"
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,
                    duration_days INTEGER,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
                INSERT INTO tariffs VALUES(1,'Month',150,30,0,3,1),(2,'Admin Tariff',0,0,0,0,0);
                CREATE TABLE checkout_terms(id INTEGER PRIMARY KEY,tariff_id INTEGER,price INTEGER,days INTEGER);
                INSERT INTO checkout_terms VALUES(1,1,15000,30);
            """)

    def row(self,tid):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT * FROM tariffs WHERE id=?",(tid,)).fetchone()

    def test_shared_tariff_reads_keep_archive_and_admin_filters(self):
        from catalog_admin import list_tariffs,tariff_snapshot
        self.assertEqual([r[0] for r in list_tariffs(self.path)],[1,2])
        self.assertEqual([r[0] for r in list_tariffs(self.path,editable=True)],[1])
        self.assertEqual(tariff_snapshot(self.path,1),(1,"Month",150,30,0,3,1))
        self.assertIsNone(tariff_snapshot(self.path,999))
        archive_tariff(self.path,1)
        self.assertFalse(list_tariffs(self.path,editable=True,active_only=True))
        self.assertEqual(tariff_snapshot(self.path,1)[6],0)

    def test_same_field_rules_and_decimal_comma(self):
        from catalog_admin import tariff_field
        self.assertEqual(tariff_field("price","120,25"),120.25)
        self.assertEqual(tariff_field("traffic","1,5"),1.5)
        for field,value in (("price","1.001"),("price","100001"),("days","36501"),
                            ("days","0"),("ip","100001"),("traffic","0.000000000001"),
                            ("name","Admin Tariff")):
            with self.subTest(field=field,value=value),self.assertRaises(ValueError):
                tariff_field(field,value)
        tid=create_tariff(self.path,"Week","120,25","7","1,5","3")
        self.assertEqual(self.row(tid),(tid,"Week",120.25,7,1.5,3,1))

    def test_create_and_update(self):
        tid=create_tariff(self.path," Week ",120.25,7,0,0)
        self.assertEqual(self.row(tid),(tid,"Week",120.25,7,0,0,1))
        update_tariff(self.path,tid,"Week",99,7,1,3,expected=self.row(tid),is_active=False)
        self.assertEqual(self.row(tid),(tid,"Week",99,7,1,3,0))

    def test_invalid_values_rejected_for_create_and_update(self):
        for values in (("",120,30,0,3),("Month",-1,30,0,3),("Month",1.001,30,0,3),
                       ("Month",float("inf"),30,0,3),("Month",120,0,0,3),
                       ("Month",120,1.5,0,3),("Month",120,30,-1,3),
                       ("Month",120,30,0,1.5),("Month",120,30,0,True),
                       ("Month",120,30,0.000000000001,3),("Month",120,36501,0,3)):
            with self.subTest(values=values):
                with self.assertRaises(ValueError): create_tariff(self.path,*values)
                with self.assertRaises(ValueError): update_tariff(self.path,1,*values,expected=self.row(1))
        self.assertEqual(self.row(1),(1,"Month",150,30,0,3,1))

    def test_admin_tariff_is_reserved(self):
        with self.assertRaises(ValueError): create_tariff(self.path," ADMIN TARIFF ",0,30,0,0)
        with self.assertRaises(ValueError): update_tariff(self.path,1,"Admin Tariff",0,30,0,0,expected=self.row(1))
        with self.assertRaises(ValueError): update_tariff(self.path,2,"Renamed",1,30,0,0,expected=self.row(2),is_active=True)
        with self.assertRaises(ValueError): archive_tariff(self.path,2)
        self.assertEqual(self.row(2),(2,"Admin Tariff",0,0,0,0,0))

    def test_stale_form_and_existing_order_terms_preserved(self):
        old=self.row(1)
        update_tariff(self.path,1,"Month",170,30,0,3,expected=old)
        with self.assertRaises(CatalogConflict):
            update_tariff(self.path,1,"Month",99,30,0,3,expected=old)
        self.assertEqual(self.row(1)[2],170)
        archive_tariff(self.path,1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT price,days FROM checkout_terms").fetchone(),(15000,30))

    def test_missing_tariff_does_not_report_success(self):
        with self.assertRaises(CatalogConflict):
            update_tariff(self.path,999,"Month",150,30,0,3,expected=(999,"Month",150,30,0,3,1))
