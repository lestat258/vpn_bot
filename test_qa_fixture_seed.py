import ast
import runpy
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from payment_origin import ensure_schema
from vpn_issue_journal import ensure_trial_schema
from admin_user_list import load_users
from payment_admin_view import load_journal

seed=runpy.run_path("deploy/seed_test_database.py")
class FixtureTests(unittest.TestCase):
    def test_seed_on_application_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.db"
            with sqlite3.connect(path) as db:
                tree=ast.parse(Path("database.py").read_text())
                create=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="_create_tables")
                for node in ast.walk(create):
                    if isinstance(node,ast.Constant) and isinstance(node.value,str) and node.value.strip().startswith("CREATE TABLE"):
                        db.execute(node.value)
                db.execute("ALTER TABLE subscriptions ADD COLUMN server_id INTEGER REFERENCES servers(id)")
                db.execute("ALTER TABLE subscriptions ADD COLUMN managed_by_vpn4us INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE subscriptions ADD COLUMN xui_subid TEXT")
                db.execute("INSERT INTO servers(id,name,url,api_token,sub_url) VALUES(1,'lab','http://127.0.0.1:18253/vpn4us-lab','fake','https://bot-test.vpn4us.ru:8443/vpn4us-lab-sub/')")
                db.execute("INSERT INTO tariffs(name,price_rub,duration_days) VALUES('Month',120,30),('Quarter',300,90)")
                db.execute("INSERT INTO users(telegram_id,username) VALUES(100,'original')")
                ensure_schema(db)
                ensure_trial_schema(db)
                db.commit()
                now=datetime.now()
                stats,changed=seed["seed"](db,now)
                self.assertTrue(changed)
                self.assertEqual(stats["users"],96)
                db.rollback()
                self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0],1)
                stats,changed=seed["seed"](db,now)
                db.commit()
                self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0],97)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM payments WHERE origin<>'historical'").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM subscriptions WHERE managed_by_vpn4us<>0 OR auto_renew<>0 OR server_id IS NOT NULL").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM (SELECT telegram_id FROM subscriptions GROUP BY telegram_id HAVING COUNT(*)>1)").fetchone()[0],8)
                self.assertEqual(seed["seed"](db,now),(stats,False))
                self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")
            self.assertEqual(load_users(path,query="qa_v20")["count"],96)
            self.assertEqual(load_users(path,"blocked")["count"],8)
            self.assertGreater(load_users(path,"active")["count"],0)
            for k,n in [("trial",16),("pending",8),("canceled",8),("returned",8),("refund",16),("new",0),("review",0)]:
                self.assertEqual(load_journal(path,k)["count"],n,k)
            self.assertGreater(load_journal(path)["pages"],1)
            print("Fixture counts:",stats)
