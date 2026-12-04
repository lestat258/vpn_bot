"""Offline bonus renewal: fake panel and isolated database."""
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from referral_accrual import ensure_schema, snapshot
from referral_redemption import Redemption, process, available
from subscription_renewal import DAY_MS, renew_subscription, renewable_subscriptions
from test_subscription_renewal import FakePanel, NOW


class RedemptionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        env=patch.dict(os.environ,{"VPN4US_SAFE_REFERRAL_ACCRUAL":"1",
                                   "VPN4US_SAFE_REFERRAL_REDEEM":"1"})
        env.start()
        self.addCleanup(env.stop)
        self.end=datetime.fromtimestamp((NOW+DAY_MS)/1000,timezone.utc).isoformat()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('referral_accrual_enabled','true'),('referral_redeem_enabled','true');
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,referrer_id INTEGER,is_blocked INTEGER,balance REAL);
                INSERT INTO users VALUES(42,0,0,200),(43,42,0,100);
                CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
                INSERT INTO servers VALUES(2,'https://correct.invalid','synthetic',1);
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT);
                INSERT INTO tariffs VALUES(3,'Test');
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,
                    tariff_id INTEGER,end_date TEXT,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,
                    is_active INTEGER,managed_by_vpn4us INTEGER);
                CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
                INSERT INTO subscription_inbound_memberships VALUES(1,2,5),(1,2,8);
                CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,amount_rub REAL,status TEXT);
                INSERT INTO payments VALUES('earn',43,3,120,'paid');
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,payment_state TEXT,vpn_state TEXT,
                    refund_state TEXT,is_legacy INTEGER);
                INSERT INTO payment_processing VALUES('earn','verified','done','none',0);
            """)
            db.execute("INSERT INTO subscriptions VALUES(1,42,2,3,?,'test@example.invalid','uid','sid',1,1)",(self.end,))
            ensure_schema(db)
            db.execute("""INSERT INTO referral_purchase_awards(payment_id,payer_id,recipient_id,subscription_id,
                duration_days,qualifying_count,level_name,rate_percent,centidays,action,credited_centidays)
                VALUES('earn',43,42,2,35,1,'Новичок',10,350,'new_key',400)""")
        self.panel=FakePanel(NOW+DAY_MS)
        self.factory=Mock(return_value=self.panel)
        self.c=Redemption("a"*32,42,1,self.end,2)

    def sql(self,q,*params):
        with closing(sqlite3.connect(self.path)) as db,db:
            return db.execute(q,params).fetchall()

    def run_one(self,c=None):
        return process(self.path,c or self.c,self.factory,clock=lambda:NOW)

    def balance(self):
        with closing(sqlite3.connect(self.path)) as db:
            return available(db,42)

    def test_exact_spend_preserves_money_and_remaining_days(self):
        end=self.run_one()
        self.assertEqual(self.balance(),200)
        self.assertEqual(snapshot(self.path,42)["available_centidays"],200)
        self.assertEqual(self.sql("SELECT balance FROM users WHERE telegram_id=42"),[(200,)])
        self.assertEqual(self.sql("SELECT end_date,tariff_id FROM subscriptions"),[(end.isoformat(),3)])
        self.assertEqual(self.sql("SELECT state,centidays FROM referral_redemptions"),[("done",200)])
        self.assertEqual(self.panel.writes[0][1]["addDays"],2)
        self.assertEqual(self.panel.writes[0][2],1)

    def test_disabled_gate_no_network(self):
        with patch.dict(os.environ,{"VPN4US_SAFE_REFERRAL_REDEEM":"0"}):
            with self.assertRaises(ValueError): self.run_one()
        self.factory.assert_not_called()
        self.assertEqual(self.balance(),400)

    def test_disabled_setting_no_network(self):
        self.sql("UPDATE settings SET value='false' WHERE key='referral_redeem_enabled'")
        with self.assertRaises(ValueError): self.run_one()
        self.factory.assert_not_called()

    def test_wrong_owner_no_mutation(self):
        with self.assertRaises(ValueError): self.run_one(replace(self.c,owner=43))
        self.factory.assert_not_called()
        self.assertEqual(self.balance(),400)

    def test_insufficient_days_no_post(self):
        with self.assertRaises(ValueError): self.run_one(replace(self.c,days=5))
        self.assertEqual(self.balance(),400)
        self.assertEqual(self.panel.writes,[])

    def test_repeat_and_stale_confirmation_no_post(self):
        self.run_one()
        for c in (self.c,replace(self.c,request_id="b"*32)):
            with self.assertRaises(ValueError): self.run_one(c)
        self.assertEqual(len(self.panel.writes),1)
        self.assertEqual(self.balance(),200)

    def test_pending_payment_blocks_redemption(self):
        self.sql("INSERT INTO payments VALUES('pending',42,3,120,'pending')")
        with self.assertRaises(ValueError): self.run_one()
        self.assertEqual(self.panel.writes,[])
        self.assertEqual(self.balance(),400)

    def test_timeout_keeps_reserve_and_blocks_other_renewals(self):
        self.panel.fail=True
        with self.assertRaises(ValueError): self.run_one()
        self.assertEqual(self.balance(),200)
        self.assertEqual(self.sql("SELECT state FROM referral_redemptions"),[("needs_review",)])
        self.assertEqual(renewable_subscriptions(self.path,42),[])
        with self.assertRaises(ValueError): self.run_one(replace(self.c,request_id="b"*32))
        with self.assertRaises(ValueError): renew_subscription(self.path,1,2,3,self.factory,clock=lambda:NOW)
        self.assertEqual(len(self.panel.writes),1)

    def test_refund_after_spend_deficit_blocks_future_spend(self):
        self.run_one()
        self.sql("UPDATE payment_processing SET refund_state='full_review'")
        self.assertEqual(self.balance(),-200)
        new_end=self.sql("SELECT end_date FROM subscriptions")[0][0]
        with self.assertRaises(ValueError): self.run_one(replace(self.c,request_id="b"*32,original_end=new_end,days=1))
        self.assertEqual(len(self.panel.writes),1)

    def test_concurrent_duplicate_one_post(self):
        def attempt(_):
            try:
                self.run_one()
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(attempt,range(2))),[False,True])
        self.assertEqual(len(self.panel.writes),1)
        self.assertEqual(self.balance(),200)

    def auto_cycle(self):
        import asyncio
        from referral_application import cycle
        asyncio.run(cycle(self.path,self.factory,clock=lambda:NOW))

    def enqueue_notification(self):
        from referral_notifications import enqueue
        with closing(sqlite3.connect(self.path)) as db,db:
            enqueue(db,"earn",True)

    def test_auto_applies_full_rounded_award_and_notifies_inviter_once(self):
        from referral_notifications import claim,finish
        self.enqueue_notification()
        self.assertIsNone(claim(self.path))
        self.auto_cycle()
        self.auto_cycle()
        self.assertEqual(self.balance(),0)
        self.assertEqual(len(self.panel.writes),1)
        self.assertEqual(self.panel.writes[0][1]["addDays"],4)
        self.assertEqual(self.sql("SELECT owner,state,days FROM referral_redemptions"),[(42,"done",4)])
        pid,recipient,text=claim(self.path)
        self.assertEqual((pid,recipient),("earn",42))
        self.assertIn("+4 бонусных",text)
        self.assertIn("Новый уровень: Новичок",text)
        self.assertIn("Действует до:",text)
        finish(self.path,pid,"sent")
        self.assertIsNone(claim(self.path))

    def test_auto_no_eligible_key_holds_award(self):
        self.sql("UPDATE subscriptions SET is_active=0")
        self.enqueue_notification()
        self.auto_cycle()
        self.factory.assert_not_called()
        self.assertEqual(self.balance(),400)
        from referral_notifications import claim
        self.assertIsNone(claim(self.path))

    def test_auto_multiple_keys_holds_award(self):
        self.sql("INSERT INTO subscriptions SELECT 9,telegram_id,server_id,tariff_id,end_date,xui_email,xui_client_uid,xui_subid,is_active,managed_by_vpn4us FROM subscriptions")
        self.auto_cycle()
        self.factory.assert_not_called()
        self.assertEqual(self.balance(),400)

    def test_auto_expired_key_not_reactivated(self):
        self.sql("UPDATE subscriptions SET end_date=?",datetime.fromtimestamp(NOW/1000,timezone.utc).isoformat())
        self.auto_cycle()
        self.factory.assert_not_called()
        self.assertEqual(self.balance(),400)

    def test_auto_uncertain_remote_outcome_no_success_message_or_retry(self):
        from referral_notifications import claim
        self.enqueue_notification()
        self.panel.fail=True
        self.auto_cycle()
        self.auto_cycle()
        self.assertEqual(len(self.panel.writes),1)
        self.assertEqual(self.sql("SELECT state FROM referral_redemptions"),[("needs_review",)])
        self.assertIsNone(claim(self.path))

    def test_auto_refund_before_reservation_blocks_post(self):
        from referral_application import candidates
        item=candidates(self.path,NOW)[0]
        self.sql("UPDATE payment_processing SET refund_state='full_review'")
        with self.assertRaises(ValueError):
            self.run_one(item)
        self.assertEqual(self.panel.writes,[])

    def test_auto_second_key_after_selection_blocks_post(self):
        from referral_application import candidates
        item=candidates(self.path,NOW)[0]
        self.sql("INSERT INTO subscriptions SELECT 9,telegram_id,server_id,tariff_id,end_date,xui_email,xui_client_uid,xui_subid,is_active,managed_by_vpn4us FROM subscriptions")
        with self.assertRaises(ValueError):
            self.run_one(item)
        self.assertEqual(self.panel.writes,[])

    def test_auto_disabled_gate_does_not_touch_panel(self):
        with patch.dict(os.environ,{"VPN4US_SAFE_REFERRAL_REDEEM":"0"}):
            self.auto_cycle()
        self.factory.assert_not_called()

    def add_second_key(self):
        self.sql("INSERT INTO subscriptions SELECT 9,telegram_id,server_id,tariff_id,end_date,xui_email,xui_client_uid,xui_subid,is_active,managed_by_vpn4us FROM subscriptions")

    def test_lifetime_key_does_not_hide_finite_keys(self):
        from referral_redemption import key_choices, select_primary
        self.add_second_key()
        self.sql("UPDATE subscriptions SET end_date='' WHERE id=9")
        self.assertEqual(key_choices(self.path,42,NOW), ([(1,self.end)],None))
        with self.assertRaises(ValueError):
            select_primary(self.path,42,9,NOW)

    def test_invalid_finite_date_still_fails_closed(self):
        from referral_redemption import key_choices
        self.add_second_key()
        self.sql("UPDATE subscriptions SET end_date='broken' WHERE id=9")
        self.assertEqual(key_choices(self.path,42,NOW), ([],None))

    def test_primary_selection_enables_automatic_application_with_multiple_keys(self):
        from referral_redemption import select_primary, key_choices
        self.add_second_key()
        select_primary(self.path,42,1,NOW)
        self.assertEqual(key_choices(self.path,42,NOW),([(1,self.end),(9,self.end)],1))
        self.auto_cycle()
        self.assertEqual(self.sql("SELECT subscription_id,state FROM referral_redemptions"),[(1,"done")])
        self.assertEqual(len(self.panel.writes),1)

    def test_primary_selection_rejects_foreign_or_missing_key(self):
        from referral_redemption import select_primary, key_choices
        for owner,sid in [(43,1),(42,999)]:
            with self.assertRaises(ValueError):
                select_primary(self.path,owner,sid,NOW)
        self.assertEqual(key_choices(self.path,42,NOW)[1],None)

    def test_expired_saved_primary_never_silently_switches(self):
        from referral_redemption import select_primary
        self.add_second_key()
        select_primary(self.path,42,9,NOW)
        self.sql("UPDATE subscriptions SET is_active=0 WHERE id=9")
        self.auto_cycle()
        self.factory.assert_not_called()
        self.assertEqual(self.balance(),400)
        select_primary(self.path,42,1,NOW)
        self.auto_cycle()
        self.assertEqual(len(self.panel.writes),1)

    def test_primary_changed_after_candidate_rejects_old_target(self):
        from referral_redemption import select_primary
        from referral_application import candidates
        self.add_second_key()
        select_primary(self.path,42,1,NOW)
        item=candidates(self.path,NOW)[0]
        select_primary(self.path,42,9,NOW)
        with self.assertRaises(ValueError):
            self.run_one(item)
        self.assertEqual(self.panel.writes,[])
        self.assertEqual(self.balance(),400)

    def test_unresolved_extension_blocks_primary_change(self):
        from referral_redemption import select_primary
        self.add_second_key()
        select_primary(self.path,42,1,NOW)
        self.panel.fail=True
        self.auto_cycle()
        with self.assertRaises(ValueError):
            select_primary(self.path,42,9,NOW)
        self.assertEqual(self.sql("SELECT subscription_id FROM referral_primary_keys"),[(1,)])

    def test_primary_ui_shows_owned_keys_and_saved_selection(self):
        from referral_redemption import select_primary
        from referral_screen import screen
        self.add_second_key()
        select_primary(self.path,42,1,NOW)
        with patch("referral_screen.time.time_ns",return_value=NOW*1000000):
            text,kb=screen(self.path,42,"example_bot","spend")
            self.assertIn("Основной ключ: test@example.invalid",text)
            self.assertEqual(kb.inline_keyboard[0][0].callback_data,"referral_primary")
            text,kb=screen(self.path,42,"example_bot","primary")
            self.assertEqual([r[0].callback_data for r in kb.inline_keyboard],
                             ["referral_primary_set:1","referral_primary_set:9","referral_spend"])
            self.assertTrue(kb.inline_keyboard[0][0].text.startswith("✅"))

    def hold_for_review(self,applied=True):
        from referral_redemption_review import pending_ids
        self.sql("INSERT INTO settings VALUES('admin_id','99')")
        self.enqueue_notification()
        if applied:
            self.panel.fail=True
            self.auto_cycle()
            self.panel.fail=False
        else:
            request=self.panel._request
            def fail(method,*args,**kwargs):
                if method=="POST":
                    return None
                return request(method,*args,**kwargs)
            with patch.object(self.panel,"_request",side_effect=fail):
                self.auto_cycle()
        return pending_ids(self.path)[0]

    def decision(self,rid,outcome,actor=99,final=True):
        from referral_redemption_review import resolve
        return resolve(self.path,rid,outcome,actor,"Independent audit verified final panel outcome",
                       self.factory,verified_finality=final)

    def test_review_confirm_no_second_post_and_notification(self):
        from referral_redemption_review import inspect,pending_ids
        from referral_notifications import claim
        rid=self.hold_for_review()
        self.assertEqual(inspect(self.path,rid,self.factory)["status"],"target_observed")
        self.assertIsNone(claim(self.path))
        with patch.dict(os.environ,{"VPN4US_SAFE_REFERRAL_REDEEM":"0"}):
            self.assertEqual(self.decision(rid,"confirmed"),"confirmed")
        self.assertEqual(pending_ids(self.path),[])
        self.auto_cycle()
        self.assertEqual(len(self.panel.writes),1)
        self.assertEqual(self.balance(),0)
        self.assertEqual(claim(self.path)[1],42)
        with self.assertRaises(ValueError):
            self.decision(rid,"confirmed")

    def test_review_old_expiry_requires_independent_finality(self):
        from referral_redemption_review import inspect,pending_ids
        rid=self.hold_for_review(False)
        self.assertEqual(inspect(self.path,rid,self.factory)["status"],"original_observed")
        with self.assertRaises(ValueError):
            self.decision(rid,"retry_authorized",final=False)
        self.auto_cycle()
        self.assertEqual(self.panel.writes,[])
        self.assertEqual(pending_ids(self.path),[rid])

    def test_review_explicit_retry_releases_once_and_new_attempt_links(self):
        from referral_redemption_review import pending_ids
        from referral_notifications import claim
        rid=self.hold_for_review(False)
        self.assertEqual(self.decision(rid,"retry_authorized"),"retry_authorized")
        self.assertEqual(self.balance(),400)
        self.assertEqual(pending_ids(self.path),[])
        self.assertIsNone(claim(self.path))
        self.auto_cycle()
        self.auto_cycle()
        self.assertEqual(len(self.panel.writes),1)
        self.assertEqual(self.balance(),0)
        current=self.sql("SELECT request_id FROM referral_redemption_links")[0][0]
        self.assertNotEqual(current,rid)
        self.assertEqual(self.sql("SELECT state FROM referral_redemptions WHERE request_id=?",current),[("done",)])
        self.assertEqual(claim(self.path)[1],42)

    def test_review_wrong_actor_or_wrong_result_rejected(self):
        from referral_redemption_review import pending_ids
        rid=self.hold_for_review()
        with self.assertRaises(ValueError):
            self.decision(rid,"confirmed",actor=98)
        with self.assertRaises(ValueError):
            self.decision(rid,"retry_authorized")
        self.assertEqual(pending_ids(self.path),[rid])

    def test_review_changed_identity_or_quota_rejected(self):
        rid=self.hold_for_review()
        self.panel.client["totalGB"]=100
        with self.assertRaises(ValueError):
            self.decision(rid,"confirmed")
        self.assertEqual(self.balance(),0)
        self.assertEqual(len(self.panel.writes),1)

    def test_review_released_refunded_award_never_reapplied(self):
        rid=self.hold_for_review(False)
        self.sql("UPDATE payment_processing SET refund_state='full_review'")
        self.decision(rid,"retry_authorized")
        self.auto_cycle()
        self.assertEqual(self.panel.writes,[])
        self.assertEqual(self.balance(),0)
