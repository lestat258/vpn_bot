"""Offline tests of special tariff sales scopes. No actual payments or panels."""
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from catalog_admin import (create_tariff, update_tariff, archive_tariff,
                           tariff_snapshot, list_tariffs, CatalogConflict)
from order_terms import catalog_terms
from tariff_schedule import PriceChanged, select_public, public_price, monthly
from tariff_visibility import disable_special_auto_renew, special
from manual_key_terms import admin_tariffs, admin_tariff
from marketing_campaigns import overview, change_state
from marketing_checkout import visit, create_checkout, paid_days_for
from promo_reservations import reserve as ordinary_reserve, settle_verified_success
from subscription_renewal import renewal_tariff, checkout_preflight
import test_marketing_checkout as fixtures
import test_expired_key_archive as archives
import test_auto_renewal as auto_fixture


class ScopedTariffTests(unittest.TestCase):
    setUp = fixtures.CampaignCheckoutTests.setUp
    sql = fixtures.CampaignCheckoutTests.sql
    campaign = fixtures.CampaignCheckoutTests.campaign
    row = fixtures.CampaignCheckoutTests.row
    publish = fixtures.CampaignCheckoutTests.publish
    order = fixtures.CampaignCheckoutTests.order
    event = fixtures.CampaignCheckoutTests.event
    prepare_renewal_fixture = fixtures.CampaignCheckoutTests.prepare_renewal_fixture

    def hidden(self, scope="campaign", days=60):
        return create_tariff(self.path,"Holiday",240,days,0,3,scope=scope)

    def test_scopes_and_rollback_safe_public_flag(self):
        cid=self.hidden()
        mid=self.hidden("manual")
        self.assertEqual(self.sql("SELECT is_active FROM tariffs WHERE id=?",cid),[(0,)])
        self.assertEqual(tariff_snapshot(self.path,cid,include_visibility=True)[6:],(1,"campaign"))
        self.assertEqual(tariff_snapshot(self.path,mid,include_visibility=True)[6:],(1,"manual"))
        self.assertNotIn(cid,[r[0] for r in list_tariffs(self.path,editable=True)])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(catalog_terms(db,1,cid,24000,campaign=True),(1,cid,"Holiday",60,0,3))
            for tid in (cid,mid):
                with self.assertRaises(PriceChanged):
                    catalog_terms(db,1,tid,24000)
            with self.assertRaises(PriceChanged):
                catalog_terms(db,1,mid,24000,campaign=True)
            self.assertIsNone(admin_tariff(db,cid))
            self.assertIsNotNone(admin_tariff(db,mid))
            self.assertNotIn(cid,[r[0] for r in admin_tariffs(db)])
            self.assertNotIn(mid,[r["id"] for r in overview(self.path)[0]])
            self.assertIn(cid,[r["id"] for r in overview(self.path)[0]])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE tariffs SET is_active=1 WHERE id=?",(cid,))
        self.assertIsNone(renewal_tariff(self.path,cid))
        self.assertIsNone(renewal_tariff(self.path,mid))

    def test_hidden_monthly_not_listed_or_used_as_website_price(self):
        from keyboards import keyboards
        from utils import helpers
        tid=self.hidden(days=30)
        with patch.object(keyboards,"DB_PATH",self.path):
            for sid in (None,7):
                keyboard=keyboards.get_tariffs_keyboard(subscription_id=sid)
                buttons=[b.callback_data for row in keyboard.inline_keyboard for b in row]
                self.assertNotIn("tariff_"+str(tid),buttons)
                self.assertNotIn("extend_tariff_"+str(tid)+"_7",buttons)
        with patch.object(helpers,"DB_PATH",self.path):
            self.assertIsNone(helpers.get_tariff_by_id(tid,public_only=True))
            self.assertIsNotNone(helpers.get_tariff_by_id(tid))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertNotIn(tid,[r[0] for r in monthly(db)])
        with self.assertRaises(ValueError):
            select_public(self.path,tid)
        select_public(self.path,1)
        self.assertEqual(public_price(self.path)["price_kopecks"],12000)

    def test_ordinary_checkout_denied_before_provider(self):
        tid=self.hidden()
        with self.assertRaises(PriceChanged):
            ordinary_reserve(self.path,"ordinary",1,tid,240)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM payments"),[(0,)])

    def test_campaign_purchase_90_days_240_rubles_and_immutable_order(self):
        tid=self.hidden()
        cid,code=self.publish(tariff_id=str(tid),allow_renewals="1")
        provider,row,pid,url=self.order(code)
        self.assertEqual(provider.calls,1)
        self.assertEqual(self.sql("SELECT duration_days,traffic_gb,ip_limit FROM checkout_terms"),[(90,0,3)])
        self.assertEqual(self.sql("SELECT amount_rub,status FROM payments"),[(240.0,"pending")])
        self.assertEqual(self.sql("SELECT paid_days,bonus_days,price_kopecks FROM marketing_claims"),[(60,30,24000)])
        archive_tariff(self.path,tid)
        self.assertFalse(visit(self.path,code,4)["available"])
        self.assertEqual(settle_verified_success(self.path,pid,self.event(provider,pid)),"consumed")
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(paid_days_for(db,pid,90),60)
        self.assertEqual(self.sql("SELECT duration_days FROM checkout_terms"),[(90,)])

    def test_campaign_renewal_calls_scoped_preflight_and_saves_exact_terms(self):
        self.prepare_renewal_fixture()
        tid=self.hidden()
        cid,code=self.publish(tariff_id=str(tid),allow_renewals="1")
        q=visit(self.path,code,1)
        provider=fixtures.Provider()
        expected=(1,tid,"Holiday",60,0,3)
        with patch("subscription_renewal.checkout_preflight",return_value=expected) as preflight:
            _,pid,_=create_checkout(self.path,provider,"a"*64,1,code,q["tag"],"fixture_bot",subscription_id=7)
        preflight.assert_called_once_with(self.path,7,1,tid,240.0,campaign=True)
        self.assertEqual(provider.calls,1)
        self.assertEqual(provider.items[pid].metadata["subscription_id"],"7")
        self.assertEqual(self.sql("SELECT duration_days FROM checkout_terms"),[(90,)])
        self.assertEqual(self.sql("SELECT amount_rub FROM payments"),[(240.0,)])

    def test_manual_only_cannot_be_used_in_campaign(self):
        tid=self.hidden("manual")
        with self.assertRaises(ValueError):
            self.campaign(tariff_id=str(tid))
        archive_tariff(self.path,tid)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(admin_tariff(db,tid))

    def test_scope_edit_and_archive_are_consistent(self):
        tid=self.hidden()
        snap=tariff_snapshot(self.path,tid,include_visibility=True)
        update_tariff(self.path,tid,"Holiday",240,60,0,3,expected=snap,is_active=False,scope="campaign")
        self.assertEqual(tariff_snapshot(self.path,tid,include_visibility=True)[6:],(0,"campaign"))
        with self.assertRaises(CatalogConflict):
            update_tariff(self.path,tid,"Holiday",240,60,0,3,expected=snap,is_active=True,scope="campaign")
        raw=tariff_snapshot(self.path,tid)
        with self.assertRaises(CatalogConflict):
            update_tariff(self.path,tid,"Holiday",240,60,0,3,expected=raw,is_active=True)
        self.assertEqual(raw[6],0)

    def test_unused_scope_change_requires_fresh_snapshot(self):
        self.sql("ALTER TABLE subscriptions ADD COLUMN tariff_id INTEGER")
        tid=self.hidden()
        snap=tariff_snapshot(self.path,tid,include_visibility=True)
        update_tariff(self.path,tid,"Holiday",240,60,0,3,expected=snap,is_active=True,scope="public")
        self.assertEqual(tariff_snapshot(self.path,tid,include_visibility=True)[6:],(1,"public"))
        with self.assertRaises(CatalogConflict):
            update_tariff(self.path,tid,"Holiday",240,60,0,3,expected=snap,is_active=True,scope="campaign")
        self.assertIsNotNone(renewal_tariff(self.path,tid))

    def test_used_tariff_cannot_be_reclassified(self):
        self.sql("ALTER TABLE subscriptions ADD COLUMN tariff_id INTEGER")
        tid=self.hidden()
        self.campaign(tariff_id=str(tid))
        snap=tariff_snapshot(self.path,tid,include_visibility=True)
        with self.assertRaises(ValueError):
            update_tariff(self.path,tid,"Holiday",240,60,0,3,expected=snap,is_active=True,scope="public")
        self.assertEqual(tariff_snapshot(self.path,tid,include_visibility=True),snap)

    def test_invalid_scope_and_free_campaign_tariff(self):
        with self.assertRaises(ValueError):
            self.hidden("invalid")
        with self.assertRaises(ValueError):
            create_tariff(self.path,"Free",0,60,0,3,scope="campaign")


class ScopedPreflightTests(unittest.TestCase):
    setUp = archives.ArchiveTests.setUp
    request = archives.ArchiveTests.request
    inventory = archives.ArchiveTests.inventory
    posts = archives.ArchiveTests.posts

    def test_actual_preflight_accepts_campaign_only_and_refuses_ordinary(self):
        # The older archive fixture omits the real tariffs primary key.
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                ALTER TABLE tariffs RENAME TO old_tariffs;
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,duration_days INTEGER,
                    price_rub REAL,traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
                INSERT INTO tariffs SELECT * FROM old_tariffs;
                DROP TABLE old_tariffs;
            """)
        tid=create_tariff(self.path,"Holiday",240,60,0,3,scope="campaign")
        args=(self.path,1,10,tid,240)
        with patch("inbound_policy.dynamic_enabled",return_value=False):
            with self.assertRaises(ValueError):
                checkout_preflight(*args,api_factory=self.factory,clock=lambda:archives.NOW)
            self.assertEqual(checkout_preflight(*args,api_factory=self.factory,clock=lambda:archives.NOW,campaign=True),
                             (10,tid,"Holiday",60,0,3))
        self.assertFalse(self.posts())


class ScopedAutoRenewTests(unittest.TestCase):
    setUp = auto_fixture.AutoRenewalTests.setUp

    def test_campaign_tariff_excluded_from_autorenew_and_clears_old_flag(self):
        from auto_renewal import candidates
        tid=create_tariff(self.path,"Holiday",240,60,0,3,scope="campaign")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE subscriptions SET tariff_id=?,auto_renew=1 WHERE id=1",(tid,))
        self.assertEqual(candidates(self.path,auto_fixture.NOW),[])
        with closing(sqlite3.connect(self.path)) as db,db:
            disable_special_auto_renew(db,1,tid)
            self.assertEqual(db.execute("SELECT auto_renew FROM subscriptions WHERE id=1").fetchone(),(0,))


if __name__=="__main__":
    unittest.main()
