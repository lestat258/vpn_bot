"""Referral policy editor: local isolated DB, no external effects."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from jinja2 import Environment, FileSystemLoader, select_autoescape
from types import SimpleNamespace
from referral_settings_policy import status, save, StalePolicy
from referral_accrual import DEFAULT_LEVELS, levels


class ReferralSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
            INSERT INTO settings VALUES('tax_enabled','false'),('auto_renew_enabled','false'),
                 ('referral_accrual_enabled','false');
            CREATE TABLE referral_purchase_awards(payment_id TEXT PRIMARY KEY,centidays INTEGER);
            INSERT INTO referral_purchase_awards VALUES('old',300);
            """)

    def query(self,q,*args):
        with closing(sqlite3.connect(self.path)) as db,db:
            return db.execute(q,args).fetchall()

    def form(self,rows=None,revision=None):
        f={"revision":revision if revision is not None else status(self.path)["revision"]}
        for i,(threshold,name,rate) in enumerate(rows if rows is not None else DEFAULT_LEVELS):
            f.update({f"threshold_{i}":str(threshold),f"name_{i}":name,f"rate_{i}":str(rate)})
        return f

    def test_defaults_are_read_only(self):
        s=status(self.path)
        self.assertEqual(s["rows"],DEFAULT_LEVELS)
        self.assertFalse(s["requested"])
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='referral_policy_history'"),[])

    def test_edit_and_worker_read_same_policy(self):
        rows=((1,"Начало",15),(8,"Партнёр",30))
        self.assertTrue(save(self.path,self.form(rows)))
        self.assertEqual(status(self.path)["rows"],rows)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(levels(db),rows)
        self.assertEqual(len(status(self.path)["history"]),1)

    def test_noop_no_history(self):
        self.assertFalse(save(self.path,self.form()))
        self.assertEqual(status(self.path)["history"],[])

    def test_awards_and_activation_not_changed(self):
        f=self.form(((1,"Новый",25),))
        f.update(referral_accrual_enabled="true",tax_enabled="true",auto_renew_enabled="true")
        save(self.path,f)
        self.assertEqual(self.query("SELECT * FROM referral_purchase_awards"),[("old",300)])
        self.assertEqual(self.query("SELECT value FROM settings WHERE key IN ('tax_enabled','auto_renew_enabled','referral_accrual_enabled')"),[("false",)]*3)

    def test_stale_revision_rejected(self):
        f=self.form(((1,"Старая",20),))
        save(self.path,self.form(((1,"Новая",30),)))
        with self.assertRaises(StalePolicy):
            save(self.path,f)
        self.assertEqual(status(self.path)["rows"],((1,"Новая",30),))

    def test_revision_changes_even_when_policy_restored(self):
        old=status(self.path)["revision"]
        save(self.path,self.form(((1,"Новая",30),)))
        save(self.path,self.form())
        self.assertNotEqual(status(self.path)["revision"],old)

    def test_invalid_rows_atomic(self):
        for rows in ((),((2,"A",10),),((1,"A",10),(1,"B",20)),
                ((1,"A",20),(5,"B",10)),((1,"A",101),),((1,"",10),),
                ((1,"A",0),),((1,"A"*41,10),),((1,"A",2.5),)):
            with self.subTest(rows=rows):
                with self.assertRaises(ValueError):
                    save(self.path,self.form(rows))
        self.assertEqual(status(self.path)["rows"],DEFAULT_LEVELS)
        self.assertEqual(status(self.path)["history"],[])

    def test_add_and_remove_levels(self):
        rows=tuple((i+1,"Level "+str(i),10+i) for i in range(10))
        save(self.path,self.form(rows))
        self.assertEqual(status(self.path)["rows"],rows)
        save(self.path,self.form(((1,"Only",10),)))
        self.assertEqual(status(self.path)["rows"],((1,"Only",10),))

    def test_invalid_stored_policy_can_be_repaired(self):
        self.query("INSERT INTO settings VALUES('referral_levels','bad')")
        self.assertTrue(status(self.path)["invalid"])
        save(self.path,self.form())
        self.assertFalse(status(self.path)["invalid"])
        self.assertEqual(status(self.path)["history"][0][2],"bad")

    def test_template_escapes_names_and_includes_csrf_and_revision(self):
        save(self.path,self.form(((1,"<script>alert(1)</script>",10),)))
        for root in ("templates","templates/templates"):
            env=Environment(loader=FileSystemLoader(root),autoescape=select_autoescape(["html"]))
            html=env.get_template("referral_settings.html").render(
                policy=status(self.path),csrf="test-token",
                request=SimpleNamespace(query_params={},url=SimpleNamespace(path="/referral-settings")))
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",html)
            self.assertNotIn("<script>alert(1)</script>",html)
            self.assertIn('name="csrf" value="test-token"',html)
            self.assertIn('name="revision"',html)
            self.assertIn('name="threshold_9"',html)
