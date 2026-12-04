import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch,Mock
from sync_admin import current,change,validate,overview,intervals,preview,apply,DEFAULTS
from admin_broadcast import Previews

class SyncAdminTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        with sqlite3.connect(self.path) as db:
            db.executescript("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,xui_email TEXT);INSERT INTO subscriptions VALUES(1,42,'user_demo');")

    def test_defaults_and_settings_cas(self):
        before=current(self.path)
        self.assertEqual(intervals(self.path),(5,30,24))
        self.assertFalse(overview(self.path)["repair_active"])
        self.assertEqual(change(self.path,{**before,"sync_interval_minutes":"15"},before),"SETTINGS_SAVED")
        self.assertEqual(intervals(self.path),(15,30,24))
        with self.assertRaises(ValueError):change(self.path,before,before)

    def test_invalid_interval(self):
        for bad in ({"sync_interval_minutes":"0"},{"repair_interval_minutes":"1"},{"expired_archive_delay_days":"999"},{"archive_interval_hours":"nan"},{"sync_interval_minutes":"60"}):
            with self.assertRaises(ValueError):validate({**DEFAULTS,**bad})

    def test_repair_uses_exact_receipt(self):
        factory=Mock()
        receipt={"fingerprint":"test","subscription_id":1,"before_ms":100,"desired_ms":200}
        with patch("lifecycle_sync.reconcile_one",return_value=receipt) as fn:
            plan=preview(self.path,"repair",1,factory)
            self.assertEqual(plan["email"],"user_demo")
            fn.assert_called_once_with(self.path,1,42,factory,preview=True)
        with patch("lifecycle_sync.reconcile_one",return_value="EXPIRY_REPAIRED") as fn:
            self.assertEqual(apply(self.path,plan,factory),"EXPIRY_REPAIRED")
            fn.assert_called_once_with(self.path,1,42,factory,allow_repair=True,expected_preview=receipt)

    def test_archive_uses_exact_receipt(self):
        factory=Mock()
        receipt={"fingerprint":"test"}
        with patch("expired_key_archive.archive_one",return_value=receipt):
            plan=preview(self.path,"archive",1,factory)
        with patch("expired_key_archive.archive_one",return_value="ARCHIVED") as fn:
            self.assertEqual(apply(self.path,plan,factory),"ARCHIVED")
            fn.assert_called_once_with(self.path,1,42,factory,apply=True,expected_preview=receipt)
        with sqlite3.connect(self.path) as db:db.execute("UPDATE subscriptions SET telegram_id=43")
        with self.assertRaises(ValueError):apply(self.path,plan,factory)

    def test_preview_session_single_use(self):
        p=Previews()
        token=p.create("one",{"action":"repair"},None,None,None)
        self.assertLessEqual(len("admin_sync_apply_"+token),64)
        with self.assertRaises(ValueError):p.take("two",token)
        p.take("one",token)
        with self.assertRaises(ValueError):p.take("one",token)

    def test_template_renders(self):
        from jinja2 import Environment,FileSystemLoader
        from sync_admin import label
        env=Environment(loader=FileSystemLoader("templates"))
        env.filters["sync_label"]=label
        env.globals["url_for"]=lambda *args,**kwargs:"/"
        from types import SimpleNamespace
        request=SimpleNamespace(url=SimpleNamespace(path="/synchronization"))
        html=env.get_template("synchronization.html").render(request=request,data=overview(self.path),csrf="test",message=None,confirmation=None)
        self.assertIn("Синхронизация",html)
        self.assertIn("Предпросмотр архивирования",html)

if __name__=="__main__":
    unittest.main()
