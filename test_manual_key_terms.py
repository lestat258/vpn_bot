import sqlite3
import tempfile
import unittest
from pathlib import Path
from manual_key_terms import (admin_tariffs, admin_tariff, ensure_schema, record_terms,
                              effective_limits, validate_terms, parse_term, ip_limit_label)
from vpn_client_verify import inspect_vless_client, VerificationError


class TermsTests(unittest.TestCase):
    def test_admin_only_tariff_and_active_paid(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""CREATE TABLE tariffs(id INTEGER,name TEXT,price_rub REAL,
                duration_days INTEGER,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
                INSERT INTO tariffs VALUES(1,'Admin Tariff',0,0,0,0,0),
                (2,'Paid',120,30,50,3,1),(3,'Old',120,30,50,3,0);""")
            self.assertEqual([r[0] for r in admin_tariffs(db)], [1,2])
            self.assertIsNotNone(admin_tariff(db,1))
            self.assertIsNone(admin_tariff(db,3))

    def test_zero_and_defaults(self):
        self.assertEqual(validate_terms(0,0,0),(0,0.0,0))
        self.assertEqual(parse_term("/skip",0,"days"),0)
        self.assertEqual(parse_term("1,5",0,"traffic"),1.5)
        self.assertEqual(parse_term("/skip",3,"ip"),3)

    def test_invalid_values_rejected(self):
        for value in (None,True,-1,"NaN","Infinity","", "0.5", 36501):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_term(value,None,"days")
        with self.assertRaises(ValueError):
            parse_term("0.00000000001",None,"traffic")

    def test_individual_terms_persist_and_do_not_change_tariff(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE subscriptions(id INTEGER PRIMARY KEY)")
                db.execute("INSERT INTO subscriptions VALUES(1)")
                ensure_schema(db)
                record_terms(db,1,0,0,0)
            self.assertEqual(effective_limits(path,1,50,3),(0.0,0))
            self.assertEqual(effective_limits(path,2,50,3),(50,3))

    def test_ip_limit_labels(self):
        for value, expected in ((0,"Без ограничений"),(3,"3"),(12,"12"),(None,"Не указан"),(-1,"Не указан"),(True,"Не указан")):
            with self.subTest(value=value):
                self.assertEqual(ip_limit_label(value), expected)

    def test_exact_zero_limits_verified(self):
        client=dict(email="user_test",id="12345678-1234-4234-8234-123456789abc",
                    subId="test",enable=True,expiryTime=0,totalGB=0,limitIp=0)
        inbounds=[dict(id=1,enable=True,protocol="vless",settings={"clients":[client]})]
        wanted=dict(expiryTime=0,totalGB=0,limitIp=0)
        self.assertEqual(inspect_vless_client(inbounds,[1],"user_test",expected_terms=wanted)["subid"],"test")
        for field in wanted:
            client[field]=1
            with self.assertRaises(VerificationError):
                inspect_vless_client(inbounds,[1],"user_test",expected_terms=wanted)
            client[field]=0


if __name__=="__main__":
    unittest.main()
