"""Offline direct referral achievement regressions."""
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from contextlib import closing

from payment_ledger import PaymentLedger
from referral_accrual import snapshot, record_completed_purchase, levels, tier
from referral_screen import screen, days


class ReferralAccrualTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        self.ledger=PaymentLedger(self.path)
        env=patch.dict(os.environ,{"VPN4US_SAFE_REFERRAL_ACCRUAL":"1"})
        env.start()
        self.addCleanup(env.stop)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('referral_accrual_enabled','true');
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,referrer_id INTEGER,is_blocked INTEGER);
                INSERT INTO users VALUES(1,0,0),(2,1,0),(3,2,0),(4,3,0),(5,4,0);
                CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,tariff_id INTEGER,
                    amount_rub REAL,status TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER DEFAULT 0,
                    payment_state TEXT,vpn_state TEXT,tax_state TEXT,refund_state TEXT DEFAULT 'none',
                    subscription_id INTEGER,last_error TEXT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER);
                INSERT INTO subscriptions VALUES(40,4),(41,4),(50,5),(10,1);
                INSERT INTO payments VALUES('first',4,1,120,'pending'),('second',4,1,120,'pending');
            """)

    def sql(self,q,*params):
        with closing(sqlite3.connect(self.path)) as db,db:
            return db.execute(q,params).fetchall()

    def finish(self,pid="first",sid=40,duration=30,action="new_key"):
        self.assertEqual(self.ledger.claim(pid),"claimed")
        self.ledger.complete(pid,sid,duration_days=duration,action=action)

    def confirm_extension(self,pid):
        # Isolated notification fixture; remote extension is covered by redemption tests.
        from referral_redemption import ensure_schema, ensure_link_schema, award_request_id
        with closing(sqlite3.connect(self.path)) as db,db:
            ensure_schema(db)
            ensure_link_schema(db)
            owner,units=db.execute("SELECT recipient_id,credited_centidays FROM referral_purchase_awards WHERE payment_id=?",(pid,)).fetchone()
            rid=award_request_id(pid)
            db.execute("""INSERT INTO referral_redemptions(request_id,owner,subscription_id,original_end,
                original_ms,target_ms,days,centidays,server_id,email,client_uid,client_subid,server_hash,
                inbounds,total_gb,original_enabled,state)
                VALUES(?,?,99,'2030-01-01T00:00:00+00:00',1893456000000,?, ?,?,1,'example','uid','sid','hash','[5]',0,1,'done')""",
                (rid,owner,1893456000000+units//100*86400000,units//100,units))
            db.execute("INSERT INTO referral_redemption_links VALUES(?,?)",(pid,rid))

    def awards(self):
        return self.sql("SELECT recipient_id,qualifying_count,rate_percent,centidays FROM referral_purchase_awards ORDER BY payment_id")

    def review(self):
        return self.sql("SELECT payment_id,reason FROM referral_accrual_reviews")

    def add_friend(self,uid):
        self.sql("INSERT INTO users VALUES(?,3,0)",uid)
        self.sql("INSERT INTO subscriptions VALUES(?,?)",uid*10,uid)
        self.sql("INSERT INTO payments VALUES(?,?,1,120,'pending')",str(uid),uid)

    def enable_active_tiers(self):
        self.sql("CREATE TABLE tariffs(id INTEGER PRIMARY KEY, price_rub REAL)")
        self.sql("INSERT INTO tariffs VALUES(1,120),(2,0)")
        self.sql("ALTER TABLE subscriptions ADD COLUMN tariff_id INTEGER DEFAULT 1")
        self.sql("ALTER TABLE subscriptions ADD COLUMN end_date TEXT DEFAULT '2099-12-01'")
        self.sql("ALTER TABLE subscriptions ADD COLUMN is_active INTEGER DEFAULT 1")
        self.sql("INSERT INTO settings VALUES('referral_active_tiers_enabled','true')")

    def test_active_tier_drops_without_repricing_earned_days(self):
        for uid in range(11,15):
            self.add_friend(uid)
        self.enable_active_tiers()
        self.finish()
        for uid in range(11,15):
            self.finish(str(uid),uid*10)
        before=snapshot(self.path,3)
        self.assertEqual(before["current"],(5,"Партнёр",20))
        self.assertEqual(before["centidays"],1800)
        self.sql("UPDATE subscriptions SET end_date='2000-01-01' WHERE telegram_id=11")
        after=snapshot(self.path,3)
        self.assertEqual(after["paid"],4)
        self.assertEqual(after["current"],(1,"Новичок",10))
        self.assertEqual(after["centidays"],1800)
        self.finish("second",41,30,"renew")
        self.assertEqual(snapshot(self.path,3)["centidays"],2100)
        self.sql("UPDATE subscriptions SET end_date='2099-12-01' WHERE telegram_id=11")
        self.sql("INSERT INTO payments VALUES('renew11',11,1,120,'pending')")
        self.finish("renew11",110,30,"renew")
        self.assertEqual(snapshot(self.path,3)["current"],(5,"Партнёр",20))
        self.assertEqual(snapshot(self.path,3)["centidays"],2700)

    def test_active_tier_legacy_and_trial_and_blocked(self):
        self.seed_legacy()
        self.enable_active_tiers()
        self.sql("UPDATE subscriptions SET is_active=0 WHERE telegram_id=11")
        self.sql("UPDATE subscriptions SET tariff_id=2 WHERE telegram_id=12")
        s=snapshot(self.path,3)
        self.assertEqual(s["paid"],1)
        self.assertEqual(s["centidays"],0)
        self.sql("UPDATE users SET is_blocked=1 WHERE telegram_id=4")
        self.assertEqual(snapshot(self.path,3)["paid"],0)
        self.assertEqual(snapshot(self.path,3)["current"],(0,"Без уровня",0))

    def test_active_tier_modern_payment_must_match_active_key(self):
        self.enable_active_tiers()
        self.finish("first",40)
        self.assertEqual(snapshot(self.path,3)["paid"],1)
        self.sql("UPDATE subscriptions SET is_active=0 WHERE id=40")
        # A second, not yet paid key cannot qualify on the first key's payment.
        self.assertEqual(snapshot(self.path,3)["paid"],0)
        self.assertEqual(snapshot(self.path,3)["centidays"],300)
        self.finish("second",41)
        self.assertEqual(snapshot(self.path,3)["paid"],1)

    def test_only_direct_referrer_receives_reward(self):
        self.finish()
        self.assertEqual(self.awards(),[(3,1,10,300)])
        self.assertEqual(snapshot(self.path,2)["centidays"],0)
        self.assertEqual(snapshot(self.path,3)["centidays"],300)
        self.assertEqual(snapshot(self.path,4)["centidays"],0)

    def test_every_purchase_and_renewal_earns_once(self):
        self.finish()
        self.assertEqual(self.ledger.claim("first"),"done")
        self.finish("second",41,90,"renew")
        self.assertEqual(self.awards(),[(3,1,10,300),(3,1,10,900)])
        self.assertEqual(snapshot(self.path,3)["paid"],1)

    def test_fifth_friend_upgrades_that_purchase(self):
        self.finish()
        for uid in range(11,15):
            self.add_friend(uid)
            self.finish(str(uid),uid*10)
        s=snapshot(self.path,3)
        self.assertEqual(s["paid"],5)
        self.assertEqual(s["current"],(5,"Партнёр",20))
        self.assertEqual(s["centidays"],1800)
        self.finish("second",41,30,"renew")
        self.assertEqual(snapshot(self.path,3)["centidays"],2400)

    def test_fractional_award_rounds_up(self):
        self.finish(duration=365)
        self.assertEqual(snapshot(self.path,3)["centidays"],3700)
        self.assertEqual(days(3700),"37")
        self.assertEqual(self.sql("SELECT centidays,credited_centidays FROM referral_purchase_awards"),[(3650,3700)])
        from referral_notifications import claim
        self.assertIsNone(claim(self.path))
        self.confirm_extension("first")
        self.assertIn("+37 бонусных",claim(self.path)[2])
        self.assertEqual(days(1),"0,01")
        self.assertEqual(days(0),"0")

    def test_registration_and_history_do_not_earn(self):
        self.sql("INSERT INTO payments VALUES('historical',4,1,120,'paid')")
        self.sql("INSERT INTO payments VALUES('trial',4,1,0,'paid'),('deposit',4,0,120,'paid')")
        self.assertEqual(snapshot(self.path,3)["paid"],0)
        self.assertEqual(snapshot(self.path,3)["invited"],1)
        self.finish()
        self.assertEqual(self.awards(),[(3,1,10,300)])

    def seed_legacy(self):
        self.sql("""CREATE TABLE referral_legacy_qualified(
            recipient_id INTEGER NOT NULL,payer_id INTEGER NOT NULL,
            historical_payment_count INTEGER NOT NULL,source TEXT NOT NULL,
            PRIMARY KEY(recipient_id,payer_id))""")
        for uid in (11,12,13):
            self.add_friend(uid)
        self.sql("""INSERT INTO referral_legacy_qualified VALUES
            (3,4,5,'yadreno-cutover'),(3,11,1,'yadreno-cutover'),
            (3,12,1,'yadreno-cutover')""")

    def test_legacy_qualifications_only_count_toward_level(self):
        self.seed_legacy()
        before=snapshot(self.path,3)
        self.assertEqual(before["paid"],3)
        self.assertEqual(before["centidays"],0)
        self.assertEqual(before["available_centidays"],0)
        self.assertEqual(before["history"],[])
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='referral_purchase_awards'"),[])
        self.finish()
        after=snapshot(self.path,3)
        self.assertEqual(after["paid"],3)
        self.assertEqual(after["centidays"],300)
        self.assertEqual(self.awards(),[(3,3,10,300)])
        self.assertEqual(self.ledger.claim("first"),"done")
        self.finish("13",130)
        self.assertEqual(snapshot(self.path,3)["paid"],4)
        self.add_friend(14)
        self.finish("14",140)
        self.assertEqual(snapshot(self.path,3)["paid"],5)
        self.assertEqual(snapshot(self.path,3)["current"],(5,"Партнёр",20))
        self.assertEqual(snapshot(self.path,3)["centidays"],1200)
        self.assertEqual(self.sql("SELECT qualifying_count,rate_percent FROM referral_purchase_awards WHERE payment_id='14'"),[(5,20)])

    def test_legacy_remains_after_new_purchase_refund_and_checks_parent(self):
        self.seed_legacy()
        self.finish("first",40)
        self.sql("UPDATE payment_processing SET refund_state='full_review' WHERE payment_id='first'")
        self.assertEqual(snapshot(self.path,3)["paid"],3)
        self.assertEqual(snapshot(self.path,3)["centidays"],0)
        self.sql("UPDATE users SET referrer_id=0 WHERE telegram_id=11")
        self.assertEqual(snapshot(self.path,3)["paid"],2)
        self.sql("INSERT INTO referral_legacy_qualified VALUES(3,13,1,'unverified')")
        self.assertEqual(snapshot(self.path,3)["paid"],2)


    def test_no_referrer_no_award(self):
        self.sql("UPDATE users SET referrer_id=0 WHERE telegram_id=4")
        self.finish()
        self.assertEqual(self.awards(),[])

    def test_gate_requires_both_switches(self):
        with patch.dict(os.environ,{"VPN4US_SAFE_REFERRAL_ACCRUAL":"0"}):
            self.finish()
        self.sql("UPDATE settings SET value='false'")
        self.finish("second",41)
        self.assertEqual(snapshot(self.path,3)["centidays"],0)
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='referral_purchase_awards'"),[])

    def test_refund_before_completion_held(self):
        self.assertEqual(self.ledger.claim("first"),"claimed")
        self.sql("UPDATE payment_processing SET refund_state='partial_review'")
        self.ledger.complete("first",40,duration_days=30,action="new_key")
        self.assertEqual(self.review(),[("first","refund_present")])
        self.assertEqual(self.awards(),[])

    def test_refund_after_award_excludes_only_affected_purchase(self):
        self.finish()
        self.finish("second",41,90,"renew")
        self.sql("UPDATE payment_processing SET refund_state='full_review' WHERE payment_id='first'")
        self.assertEqual(snapshot(self.path,3)["centidays"],900)
        self.assertEqual(snapshot(self.path,3)["paid"],1)
        self.sql("UPDATE payment_processing SET refund_state='full_review' WHERE payment_id='second'")
        self.assertEqual(snapshot(self.path,3)["paid"],0)
        self.assertEqual(len(self.awards()),2)

    def test_parallel_distinct_purchases_each_awarded(self):
        self.assertEqual(self.ledger.claim("first"),"claimed")
        self.assertEqual(self.ledger.claim("second"),"claimed")
        def complete(pair):
            self.ledger.complete(*pair,duration_days=30,action="new_key")
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(complete,[("first",40),("second",41)]))
        self.assertEqual(self.awards(),[(3,1,10,300),(3,1,10,300)])

    def test_corrupt_chain_held(self):
        self.sql("UPDATE users SET referrer_id=4 WHERE telegram_id=1")
        self.finish()
        self.assertEqual(self.review(),[("first","invalid_referral_chain")])

    def test_blocked_recipient_held(self):
        self.sql("UPDATE users SET is_blocked=1 WHERE telegram_id=3")
        self.finish()
        self.assertEqual(self.review(),[("first","recipient_unavailable")])

    def test_wrong_subscription_owner_held(self):
        self.finish(sid=10)
        self.assertEqual(self.review(),[("first","subscription_ownership_unconfirmed")])

    def test_invalid_duration_held(self):
        self.finish(duration=0)
        self.assertEqual(self.review(),[("first","invalid_purchase_duration_or_action")])

    def test_invalid_policy_held(self):
        self.sql("INSERT INTO settings VALUES('referral_levels','[[2,\"Bad\",10]]')")
        self.finish()
        self.assertEqual(self.review(),[("first","invalid_level_policy")])

    def test_policy_change_does_not_reprice_awards(self):
        self.finish()
        self.sql("INSERT INTO settings VALUES('referral_levels','[[1,\"New\",25]]')")
        self.finish("second",41,30,"renew")
        self.assertEqual(self.awards(),[(3,1,10,300),(3,1,25,750)])

    def test_default_tier_boundaries(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows=levels(db)
        self.assertEqual([tier(rows,n)[2] for n in (0,1,4,5,9,10,24,25,49,50)],[0,10,10,20,20,30,30,40,40,50])

    def test_unverified_payment_is_ineligible(self):
        with self.ledger._tx() as db:
            self.assertEqual(record_completed_purchase(db,"first",30,"new_key"),"ineligible")

    def test_referral_friend_count_uses_russian_plural_forms(self):
        from referral_screen import paying_friends
        for n,expected in ((1,"1 платящий друг"),(2,"2 платящих друга"),
                           (5,"5 платящих друзей"),(11,"11 платящих друзей"),
                           (21,"21 платящий друг"),(24,"24 платящих друга")):
            self.assertEqual(paying_friends(n),expected)

    def test_main_screen_progress_and_navigation(self):
        self.finish()
        text,kb=screen(self.path,3,"example_bot","main")
        self.assertIn("Новичок",text)
        self.assertIn("1/5",text)
        self.assertIn("Ещё 4",text)
        self.assertIn("ref_3",text)
        from urllib.parse import parse_qs,urlsplit
        share=kb.inline_keyboard[0][0]
        self.assertEqual(share.text,"Поделиться с другом")
        self.assertEqual(urlsplit(share.url).netloc,"t.me")
        self.assertEqual(parse_qs(urlsplit(share.url).query)["url"],["https://t.me/example_bot?start=ref_3"])
        self.assertEqual([r[0].callback_data for r in kb.inline_keyboard[1:]],
                         ["referral_levels","referral_spend","referral_history","back_to_main"])

    def test_levels_history_spend_are_read_only(self):
        self.finish()
        for page,expected in (("levels","Легенда"),("history","+3 дн."),("spend","не активировано")):
            text,kb=screen(self.path,3,"example_bot",page)
            self.assertIn(expected,text)
            self.assertEqual(kb.inline_keyboard[0][0].callback_data,"referral_main")
        self.assertEqual(self.awards(),[(3,1,10,300)])

    def test_notification_first_purchase_and_renewal(self):
        from referral_notifications import claim, finish
        self.finish()
        self.finish("second",41,90,"renew")
        self.assertIsNone(claim(self.path))
        self.confirm_extension("first")
        self.confirm_extension("second")
        pid,recipient,text=claim(self.path)
        self.assertEqual((pid,recipient),("first",3))
        self.assertIn("Действует до:",text)
        self.assertIn("+3 бонусных",text)
        self.assertIn("Новый уровень: Новичок",text)
        finish(self.path,pid,"sent")
        pid,recipient,text=claim(self.path)
        self.assertEqual((pid,recipient),("second",3))
        self.assertIn("+9 бонусных",text)
        self.assertIn("продлил",text)
        self.assertNotIn("Новый уровень",text)
        finish(self.path,pid,"sent")
        self.assertIsNone(claim(self.path))
        self.assertEqual(self.awards(),[(3,1,10,300),(3,1,10,900)])

    def test_notification_fifth_friend_promoted(self):
        self.finish()
        for uid in range(11,15):
            self.add_friend(uid)
            self.finish(str(uid),uid*10)
        self.assertEqual(self.sql("SELECT payment_id,promoted FROM referral_notification_outbox ORDER BY payment_id"),
            [("11",0),("12",0),("13",0),("14",1),("first",1)])

    def test_notification_no_backfill_or_duplicate(self):
        self.finish()
        self.assertEqual(self.ledger.claim("first"),"done")
        self.sql("INSERT INTO payments VALUES('historical',4,1,120,'paid')")
        self.assertEqual(self.sql("SELECT payment_id FROM referral_notification_outbox"),[("first",)])

    def test_notification_refund_and_block_skip(self):
        from referral_notifications import claim
        self.finish()
        self.finish("second",41)
        self.confirm_extension("first")
        self.confirm_extension("second")
        self.sql("UPDATE payment_processing SET refund_state='full_review' WHERE payment_id='first'")
        self.assertEqual(claim(self.path),("first",None,None))
        self.sql("UPDATE users SET is_blocked=1 WHERE telegram_id=3")
        self.assertEqual(claim(self.path),("second",None,None))
        self.assertEqual(self.sql("SELECT state FROM referral_notification_outbox"),[("skipped",),("skipped",)])

    def test_notification_gate_pauses_delivery(self):
        from referral_notifications import claim
        self.finish()
        with patch.dict(os.environ,{"VPN4US_SAFE_REFERRAL_ACCRUAL":"0"}):
            self.assertIsNone(claim(self.path))
        self.assertEqual(self.sql("SELECT state FROM referral_notification_outbox"),[("queued",)])
        self.confirm_extension("first")
        self.assertEqual(claim(self.path)[1],3)

    def test_notification_concurrent_claim_and_interrupted_no_replay(self):
        from referral_notifications import claim
        self.finish()
        self.confirm_extension("first")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:claim(self.path),range(2)))
        self.assertEqual(sum(x is not None for x in results),1)
        self.assertIsNone(claim(self.path))
        self.assertEqual(self.sql("SELECT state FROM referral_notification_outbox"),[("attempting",)])

    def test_notification_send_timeout_does_not_repeat_or_change_award(self):
        import asyncio
        from unittest.mock import AsyncMock
        from referral_notifications import drain
        self.finish()
        self.confirm_extension("first")
        sender=AsyncMock(side_effect=TimeoutError)
        asyncio.run(drain(self.path,sender=sender))
        asyncio.run(drain(self.path,sender=sender))
        self.assertEqual(sender.await_count,1)
        self.assertEqual(self.sql("SELECT state FROM referral_notification_outbox"),[("unconfirmed",)])
        self.assertEqual(self.awards(),[(3,1,10,300)])

    def test_notification_delivery_success(self):
        import asyncio
        from unittest.mock import AsyncMock
        from referral_notifications import drain
        self.finish()
        self.confirm_extension("first")
        sender=AsyncMock()
        asyncio.run(drain(self.path,sender=sender))
        asyncio.run(drain(self.path,sender=sender))
        self.assertEqual(sender.await_count,1)
        self.assertEqual(sender.await_args.args[0],3)
        self.assertEqual(self.sql("SELECT state FROM referral_notification_outbox"),[("sent",)])

    def test_notification_escapes_custom_level_name(self):
        from referral_notifications import message
        text=message("<b>Тест</b>",15,45,"new_key",True,1893456000000)
        self.assertIn("&lt;b&gt;Тест&lt;/b&gt;",text)
        self.assertIn("+0,45",text)

    def test_notification_award_and_outbox_rollback_together(self):
        self.assertEqual(self.ledger.claim("first"),"claimed")
        with patch("referral_notifications.enqueue",side_effect=sqlite3.OperationalError):
            self.ledger.complete("first",40,duration_days=30,action="new_key")
        self.assertEqual(self.sql("SELECT status FROM payments WHERE payment_id='first'"),[("paid",)])
        self.assertEqual(self.sql("SELECT vpn_state FROM payment_processing WHERE payment_id='first'"),[("done",)])
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name IN ('referral_purchase_awards','referral_notification_outbox')"),[])
        self.assertEqual(self.sql("SELECT event_id,phase,error_type FROM referral_accrual_failures"),[("first","accrual","OperationalError")])
        self.assertEqual(self.ledger.claim("first"),"done")

    def test_rounding_per_payment_and_legacy_awards_unchanged(self):
        self.finish(duration=1)
        self.finish("second",41,1,"renew")
        self.assertEqual(snapshot(self.path,3)["centidays"],200)
        self.sql("UPDATE referral_purchase_awards SET credited_centidays=NULL WHERE payment_id='first'")
        self.assertEqual(snapshot(self.path,3)["centidays"],110)

    def test_rounding_all_tiers_and_exact_values(self):
        from referral_accrual import rounded_centidays
        self.assertEqual([rounded_centidays(31,r) for r in (10,20,30,40,50)],
                         [400,700,1000,1300,1600])
        self.assertEqual(rounded_centidays(30,10),300)
        self.assertEqual(rounded_centidays(1,1),100)

    def test_outbox_failure_does_not_undo_paid_subscription(self):
        from referral_accrual import record_safely
        from referral_accrual import record_completed_purchase
        from referral_notifications import enqueue
        def fail(db,pid,promoted):
            enqueue(db,pid,promoted)
            raise RuntimeError("synthetic outbox failure")
        with patch("referral_notifications.enqueue",side_effect=fail):
            self.finish()
        self.assertEqual(self.sql("SELECT status FROM payments WHERE payment_id='first'"),[("paid",)])
        self.assertEqual(self.sql("SELECT vpn_state FROM payment_processing WHERE payment_id='first'"),[("done",)])
        self.assertEqual(snapshot(self.path,3)["centidays"],0)
        self.assertEqual(self.sql("SELECT event_id,phase,error_type FROM referral_accrual_failures"),[("first","accrual","RuntimeError")])
        self.assertEqual(self.ledger.claim("first"),"done")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(record_safely(db,"first","accrual",record_completed_purchase,30,"new_key"),"needs_review")
        self.assertEqual(snapshot(self.path,3)["centidays"],0)

    def test_referral_failure_preserves_other_awards(self):
        self.finish()
        with patch("referral_notifications.enqueue",side_effect=sqlite3.OperationalError("synthetic")):
            self.finish("second",41,90,"renew")
        self.assertEqual(self.awards(),[(3,1,10,300)])
        self.assertEqual(self.sql("SELECT status FROM payments WHERE payment_id='second'"),[("paid",)])
        self.assertEqual(self.sql("SELECT event_id,phase,error_type FROM referral_accrual_failures"),[("second","accrual","OperationalError")])

    def frozen_failure(self):
        self.sql("INSERT INTO settings VALUES('admin_id','99')")
        with patch("referral_notifications.enqueue",side_effect=sqlite3.OperationalError("synthetic")):
            self.finish(duration=31)
        from referral_accrual_review import inspect
        return inspect(self.path,"first")

    def restore_frozen(self,actor=99,verified=True):
        from referral_accrual_review import restore
        return restore(self.path,"first",actor,"Independent payment and original award evidence checked",verified=verified)

    def test_restore_frozen_award_uses_original_policy_only(self):
        from referral_accrual_review import pending
        original=self.frozen_failure()
        self.assertEqual(original["credited_centidays"],400)
        self.sql("INSERT INTO settings VALUES('referral_levels','[[1,\"Changed\",50]]')")
        self.assertEqual(self.restore_frozen(),"restored")
        self.assertEqual(self.awards(),[(3,1,10,310)])
        self.assertEqual(self.sql("SELECT credited_centidays,created_at FROM referral_purchase_awards"),[(400,original["created_at"])])
        self.assertEqual(self.sql("SELECT promoted,state FROM referral_notification_outbox"),[(1,"queued")])
        self.assertEqual(pending(self.path),[])
        self.assertEqual(self.ledger.claim("first"),"done")
        with self.assertRaises(ValueError):
            self.restore_frozen()

    def test_restore_rejects_refunded_source(self):
        self.frozen_failure()
        self.sql("UPDATE payment_processing SET refund_state='full_review' WHERE payment_id='first'")
        with self.assertRaises(ValueError):
            self.restore_frozen()
        self.assertEqual(snapshot(self.path,3)["centidays"],0)

    def test_restore_requires_operator_and_evidence(self):
        self.frozen_failure()
        for actor,verified in ((98,True),(99,False)):
            with self.assertRaises(ValueError):
                self.restore_frozen(actor,verified)
        self.assertEqual(snapshot(self.path,3)["centidays"],0)

    def test_restore_rejects_changed_referrer(self):
        self.frozen_failure()
        self.sql("UPDATE users SET referrer_id=2 WHERE telegram_id=4")
        with self.assertRaises(ValueError):
            self.restore_frozen()

    def test_failure_before_award_has_no_recoverable_snapshot(self):
        from referral_accrual_review import pending,inspect
        self.sql("INSERT INTO settings VALUES('admin_id','99')")
        with patch("referral_accrual.record_award",side_effect=RuntimeError("synthetic")):
            self.finish()
        self.assertFalse(inspect(self.path,"first")["frozen"])
        self.assertFalse(pending(self.path)[0]["frozen"])
        with self.assertRaises(ValueError):
            self.restore_frozen()
        self.assertEqual(self.ledger.claim("first"),"done")

    def test_restore_failure_rolls_back_award_and_resolution(self):
        from referral_accrual_review import pending
        self.frozen_failure()
        with patch("referral_notifications.enqueue",side_effect=sqlite3.OperationalError("synthetic")):
            with self.assertRaises(sqlite3.OperationalError):
                self.restore_frozen()
        self.assertEqual(snapshot(self.path,3)["centidays"],0)
        self.assertEqual(len(pending(self.path)),1)
        self.assertEqual(self.restore_frozen(),"restored")
