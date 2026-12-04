import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from jinja2 import Environment, FileSystemLoader, select_autoescape
from admin_number_format import display_number, display_money, register_number_filters
from admin_user_list import load_users
from date_display import display_date, display_utc_msk


class PresentationTests(unittest.TestCase):
    def env(self):
        env = Environment(loader=FileSystemLoader("templates"), autoescape=select_autoescape())
        register_number_filters(env)
        env.filters["display_date"] = display_date
        env.filters["display_utc_msk"] = display_utc_msk
        from server_telemetry import time_label,metric_label,traffic_label
        from broadcast_schedule import schedule_label
        env.filters.update(telemetry_time=time_label,telemetry_metric=metric_label,
                           telemetry_traffic=traffic_label,schedule_label=schedule_label)
        return env

    def test_money_and_number(self):
        self.assertEqual(display_money("11060.00"), "11\u00a0060,00")
        self.assertEqual(display_money(-1234.125), "-1\u00a0234,13")
        self.assertEqual(display_money(0), "0,00")
        self.assertEqual(display_number(1234567), "1\u00a0234\u00a0567")
        self.assertEqual(display_number("1234.50"), "1\u00a0234,5")
        for value in (None, float("nan"), "inf", "unknown", True):
            self.assertEqual(display_money(value), "—")

    def test_broadcast_and_promo_moscow_time(self):
        self.assertEqual(display_utc_msk("2026-12-03 18:13:00"),"03.12.2026 21:13 МСК")
        self.assertEqual(display_utc_msk("2026-12-31T21:00:00+00:00"),"01.01.2027 00:00 МСК")
        self.assertEqual(display_utc_msk("invalid"),"—")

    def test_all_changed_templates_compile(self):
        env = self.env()
        for name in ("users","user_detail","dashboard","analytics","payments","tariffs",
                     "promocodes","edit_promocode","servers","backup","add_key",
                     "achievements","admin_logs","broadcast","broadcast_delivery"):
            env.get_template(name + ".html")

    def test_page_keys_are_owned_and_all_shown_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"test.db"
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE users(id INTEGER,telegram_id INTEGER,username TEXT,first_name TEXT,created_at TEXT,is_blocked INTEGER);
                    CREATE TABLE subscriptions(id INTEGER,telegram_id INTEGER,is_active INTEGER,end_date TEXT,xui_email TEXT,sub_url TEXT);
                    INSERT INTO users VALUES(1,1111111111,'a','A','2026-11-03',0),(2,2222222222,'b','B','2026-11-02',0),(3,3333333333,'c','C','2026-11-01',0);
                    INSERT INTO subscriptions VALUES
                        (1,1111111111,1,'2099-12-31','user_first<key>','PRIVATE-LINK'),
                        (2,1111111111,1,'2000-01-02','expired-key','PRIVATE-LINK'),
                        (3,1111111111,0,'2099-01-01','disabled-key','PRIVATE-LINK'),
                        (4,2222222222,1,'','other-key','PRIVATE-LINK');
                """)
            context = load_users(path, page_size=1, include_keys=True)
            self.assertEqual(list(context["keys_by_user"]), [1111111111])
            self.assertEqual([k["state"] for k in context["keys_by_user"][1111111111]], ["active","expired","inactive"])
            self.assertEqual(len(context["users"][0]), 8)
            self.assertEqual(load_users(path)["keys_by_user"], {})
            html = self.env().get_template("users.html").render(
                request=SimpleNamespace(url=SimpleNamespace(path="/users")), **context)
            for expected in ("1111111111","first&lt;key&gt;","31.12.2099","expired-key","Истёк","disabled-key","Неактивен"):
                self.assertIn(expected,html)
            self.assertNotIn("user_first&lt;key&gt;",html)
            for needle in ("first<key>","user_first<key>"):
                self.assertEqual([r[1] for r in load_users(path,query=needle)["users"]],[1111111111])
            self.assertNotIn("other-key",html)
            self.assertNotIn("PRIVATE-LINK",html)
            second = load_users(path,page=2,page_size=1,include_keys=True)
            self.assertEqual(second["keys_by_user"][2222222222][0]["end_date"], "")
            self.assertEqual(load_users(path,page=3,page_size=1,include_keys=True)["keys_by_user"], {})
            from admin_key_removal import ensure_removal_schema
            with sqlite3.connect(path) as db:
                ensure_removal_schema(db)
                db.execute("INSERT INTO admin_key_removals(subscription_id,telegram_id,server_id,state) VALUES(2,1111111111,1,'done')")
            filtered=load_users(path,include_keys=True)
            self.assertEqual([k["name"] for k in filtered["keys_by_user"][1111111111]],["user_first<key>","disabled-key"])
            self.assertEqual(load_users(path,query="expired-key")["count"],0)

    def test_analytics_renders_currency_and_counts(self):
        html = self.env().get_template("analytics.html").render(
            request=SimpleNamespace(url=SimpleNamespace(path="/analytics")),
            total_users=10000, active_users=9999, total_payments=1234,
            free_activations=17, total_revenue=11060,
            payments_daily=[("2026-11-30",1234.5)], top_tariffs=[("Test",1234)])
        self.assertIn("11\u00a0060,00 ₽",html)
        self.assertIn("10\u00a0000",html)
        self.assertIn("1\u00a0234,50 ₽",html)
