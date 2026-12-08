import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs,urlsplit,unquote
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
        for text in ("","{monthly_price}","Hi\n{monthly_price} {other}","Hi\n{monthly_price} {monthly_price}"):
            with self.assertRaises(ValueError):
                validate_template(text)

    def test_share_percent_encoding_matches_ios_decoder(self):
        text="Попробуй VPN4US!\n\n✓ 3 дня бесплатно\n✓ 333 ₽ за 30 дней\nЦена + бонус"
        url=share_url("vpn_test_bot",123,text)
        raw=dict(pair.split("=",1) for pair in urlsplit(url).query.split("&"))
        self.assertNotIn("+",url)
        self.assertIn("%20",raw["text"])
        self.assertIn("%2B",raw["text"])
        self.assertIn("%0A",raw["text"])
        self.assertEqual(unquote(raw["text"]),text)
        self.assertEqual(unquote(raw["url"]),"https://t.me/vpn_test_bot?start=ref_123")

    def test_old_default_is_replaced_without_overwriting_custom_text(self):
        from referral_invitation import DEFAULT, LEGACY_DEFAULT, template
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"data.db")
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            save(path,LEGACY_DEFAULT)
            self.assertEqual(template(path),DEFAULT)
            custom="Свой текст\n{monthly_price} ₽"
            save(path,custom)
            self.assertEqual(template(path),custom)

    def test_general_invitation_without_price_tag(self):
        from unittest.mock import patch
        from referral_invitation import DEFAULT
        self.assertNotIn("{monthly_price}",DEFAULT)
        self.assertNotIn("₽",DEFAULT)
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"data.db")
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            with patch("referral_invitation.current_price",side_effect=AssertionError("Unnecessary lookup")):
                self.assertEqual(invitation_text(path),DEFAULT)
                save(path,"Попробуй VPN4US!\n3 дня бесплатно")
                self.assertEqual(invitation_text(path),"Попробуй VPN4US!\n3 дня бесплатно")
