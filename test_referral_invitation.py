import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from referral_invitation import invitation_text,save,share_url,validate_template


class InvitationTests(unittest.TestCase):
    def test_public_price_updates_and_unavailable_omits_line(self):
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"data.db")
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
                db.execute("CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,is_active INTEGER)")
                db.executemany("INSERT INTO tariffs VALUES(?,?,?,?,?)",[(1,"1 месяц",120,30,1),(2,"Other",50,30,1)])
                db.execute("INSERT INTO settings VALUES('website_monthly_tariff_id','1')")
            save(path,"Попробуй VPN4US!\nЦена: {monthly_price} ₽ за 30 дней")
            self.assertIn("120 ₽",invitation_text(path))
            with sqlite3.connect(path) as db:
                db.execute("UPDATE tariffs SET price_rub=149.90 WHERE id=1")
            text=invitation_text(path)
            self.assertIn("149,90 ₽",text)
            query=parse_qs(urlsplit(share_url("vpn_test_bot",123,text)).query)
            self.assertEqual(query["text"],[text])
            self.assertEqual(query["url"],["https://t.me/vpn_test_bot?start=ref_123"])
            with sqlite3.connect(path) as db:
                db.execute("UPDATE tariffs SET is_active=0 WHERE id=1")
            self.assertEqual(invitation_text(path),"Попробуй VPN4US!")

    def test_invalid_templates(self):
        for text in ("120 ₽","{monthly_price}","Hi\n{monthly_price} {other}","Hi\n{monthly_price} {monthly_price}"):
            with self.assertRaises(ValueError):
                validate_template(text)
