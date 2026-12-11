"""End-to-end offline campaign checkout, with a fake payment provider and VPN."""
import asyncio
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
from marketing_campaigns import (create,edit,duplicate,delete_draft,source_remove,add_source,
    change_state,overview,remember_bot,broadcast_prefill,MSK)
from marketing_checkout import (visit,reserve,create_checkout,check_open,open_claim,
    CampaignBusy,CampaignConflict,metadata_for,paid_days_for)
from promo_reservations import (validate_binding,settle_verified_success,has_unbound,recover_verified_binding)
from refund_fulfillment import record_canceled,record_refund
from payment_mode import mode


class Provider:
    def __init__(self,ambiguous=False):
        self.items={}
        self.calls=0
        self.ambiguous=ambiguous
    def create(self,payload,key):
        self.calls+=1
        pid="campaign-"+str(self.calls)
        payment=SimpleNamespace(id=pid,amount=SimpleNamespace(**payload["amount"]),
            metadata=dict(payload["metadata"]),test=mode()=="test",status="pending",paid=False,
            captured_at=None,confirmation=SimpleNamespace(confirmation_url="https://example.invalid/pay"))
        self.items[pid]=payment
        if self.ambiguous:
            raise TimeoutError("Provider response lost")
        return payment
    def find_one(self,pid):
        return self.items[pid]
    def list(self,params):
        return SimpleNamespace(items=list(self.items.values()),next_cursor=None)


class CampaignCheckoutTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,referrer_id INTEGER,is_blocked INTEGER,
                    username TEXT,first_name TEXT);
                INSERT INTO users VALUES(1,2,0,'one','One'),(2,0,0,'two','Two'),(3,0,1,'blocked','Blocked'),
                    (4,0,0,'four','Four');
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO settings VALUES('bot_token','123:fixture');
                CREATE TABLE tariffs(id INTEGER PRIMARY KEY,name TEXT,price_rub REAL,duration_days INTEGER,
                    traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
                INSERT INTO tariffs VALUES(1,'Месяц',120,30,0,3,1),(2,'Admin Tariff',1,30,0,0,1);
                CREATE TABLE payments(id INTEGER PRIMARY KEY,payment_id TEXT UNIQUE,telegram_id INTEGER,
                    tariff_id INTEGER,amount_rub REAL,status TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    origin TEXT DEFAULT 'native');
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,is_legacy INTEGER DEFAULT 0,
                    payment_state TEXT DEFAULT 'pending',vpn_state TEXT DEFAULT 'not_started',
                    tax_state TEXT DEFAULT 'not_started',refund_state TEXT DEFAULT 'none',subscription_id INTEGER,
                    receipt_uuid TEXT,receipt_url TEXT,last_error TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,is_active INTEGER,end_date TEXT,xui_email TEXT);
                INSERT INTO subscriptions VALUES(7,1,1,'2099-12-01','user_campaign-key');
                CREATE TABLE tax_receipts(payment_id TEXT PRIMARY KEY,receipt_uuid TEXT,amount REAL,user_id INTEGER);
            """)
        today=datetime.now(MSK).date()
        self.fields=dict(title="Месяц в подарок",description="Новый год",start=(today-timedelta(days=1)).isoformat(),
            end=(today+timedelta(days=2)).isoformat(),tariff_id="1",bonus_days="30",audience="all",max_uses="")
        remember_bot(self.path,"fixture_bot",123,"123:fixture")

    def sql(self,q,*params):
        with closing(sqlite3.connect(self.path)) as db,db:
            return db.execute(q,params).fetchall()

    def campaign(self,**changes):
        return create(self.path,**(self.fields|changes))

    def row(self,cid):
        return next(c for c in overview(self.path)[1] if c["id"]==cid)

    def publish(self,**changes):
        cid=self.campaign(**changes)
        code=add_source(self.path,cid,"story","Истории")
        change_state(self.path,cid,self.row(cid)["revision"],"active")
        return cid,code

    def order(self,code,provider=None,owner=1,key="a"):
        provider=provider or Provider()
        q=visit(self.path,code,owner)
        self.assertTrue(q["available"],q)
        row,pid,url=create_checkout(self.path,provider,key*64,owner,code,q["tag"],"fixture_bot")
        return provider,row,pid,url

    def event(self,provider,pid):
        p=provider.find_one(pid)
        return {"id":pid,"metadata":p.metadata,"amount_rub":p.amount.value}

    def test_draft_edit_duplicate_delete_and_publish_guards(self):
        cid=self.campaign()
        code=add_source(self.path,cid,"story","История")
        old=self.row(cid)["revision"]
        self.assertFalse(visit(self.path,code,1)["available"])
        edit(self.path,cid,old,**(self.fields|{"bonus_days":"10"}))
        with self.assertRaises(ValueError):
            delete_draft(self.path,cid,old)
        self.assertEqual(self.row(cid)["bonus_days"],10)
        copy=duplicate(self.path,cid,self.row(cid)["revision"])
        self.assertEqual(self.row(copy)["sources"],[])
        delete_draft(self.path,copy,self.row(copy)["revision"])
        self.assertEqual(len(overview(self.path)[1]),1)
        source_remove(self.path,cid,self.row(cid)["revision"],code)
        with self.assertRaises(ValueError):
            change_state(self.path,cid,self.row(cid)["revision"],"active")
        code=add_source(self.path,cid,"post","Пост")
        change_state(self.path,cid,self.row(cid)["revision"],"active")
        with self.assertRaises(ValueError):
            edit(self.path,cid,self.row(cid)["revision"],**self.fields)
        self.assertTrue(visit(self.path,code,1)["available"])
        self.assertEqual(self.row(cid)["sources"][0]["link"],"https://t.me/fixture_bot?start="+code)
        self.sql("UPDATE settings SET value='456:fixture' WHERE key='bot_token'")
        self.assertIsNone(self.row(cid)["sources"][0]["link"])

    def test_sources_audience_and_read_only_broadcast_prefill(self):
        self.sql("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status) VALUES('old',2,1,120,'paid')")
        cid=self.campaign(audience="new")
        a=add_source(self.path,cid,"story","Истории")
        b=add_source(self.path,cid,"post","Пост")
        change_state(self.path,cid,self.row(cid)["revision"],"active")
        self.assertTrue(visit(self.path,a,1)["available"])
        self.assertTrue(visit(self.path,a,1)["available"])
        self.assertTrue(visit(self.path,b,1)["available"])
        self.assertFalse(visit(self.path,b,2)["available"])
        self.assertFalse(visit(self.path,b,3)["available"])
        self.assertEqual(self.row(cid)["stats"]["visitors"],2)
        self.assertEqual(self.row(cid)["sources"][0]["stats"]["visitors"],1)
        self.assertEqual(self.row(cid)["sources"][1]["stats"]["visitors"],2)
        before=self.path.read_bytes()
        initial=broadcast_prefill(self.path,a)
        self.assertEqual(initial["kind"],"never")
        self.assertEqual(initial["button"][1],"https://t.me/fixture_bot?start="+a)
        self.assertIn("30 + 30",initial["message"])
        self.assertEqual(before,self.path.read_bytes())
        change_state(self.path,cid,self.row(cid)["revision"],"paused")
        self.assertFalse(visit(self.path,a,4)["available"])
        with self.assertRaises(ValueError):
            broadcast_prefill(self.path,a)

    def test_empty_campaign_description_does_not_add_blank_block(self):
        _,code=self.publish(description="")
        msg=broadcast_prefill(self.path,code)["message"]
        self.assertNotIn("\n\n\n\n",msg)
        self.assertIn("120,00 ₽",msg)

    def test_stale_price_or_limits_refuses_new_invoice(self):
        cid,code=self.publish()
        q=visit(self.path,code,1)
        self.sql("UPDATE tariffs SET ip_limit=8 WHERE id=1")
        with self.assertRaises(CampaignConflict):
            reserve(self.path,"a"*64,1,code,q["tag"])
        self.sql("UPDATE tariffs SET price_rub=150 WHERE id=1")
        self.assertFalse(visit(self.path,code,1)["available"])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM payments"),[(0,)])

    def test_bound_terms_and_refund_safe_marker(self):
        cid,code=self.publish(max_uses="1")
        provider,row,pid,url=self.order(code)
        self.assertEqual(provider.calls,1)
        self.assertEqual(self.sql("SELECT duration_days,traffic_gb,ip_limit FROM checkout_terms"),[(60,0,3)])
        self.assertEqual(self.sql("SELECT amount_rub,status FROM payments"),[(120.0,"pending")])
        self.assertEqual(url,"https://example.invalid/pay")
        self.assertTrue(validate_binding(self.path,pid,provider.items[pid].metadata,"120.00"))
        with self.assertRaises(ValueError):
            validate_binding(self.path,pid,{"telegram_id":"1","tariff_id":"1"},"120.00")
        with self.assertRaises(ValueError):
            validate_binding(self.path,pid,provider.items[pid].metadata,"119.99")
        self.assertEqual(provider.items[pid].metadata["promo_reservation_id"],"a"*64)
        self.assertFalse(visit(self.path,code,4)["available"])
        from promo_reservations import reserve as ordinary_reserve
        with self.assertRaises(CampaignBusy):
            ordinary_reserve(self.path,"normal",1,1,120)
        from promo_first_purchase import first_purchase_reason
        with sqlite3.connect(self.path) as db:
            self.assertEqual(first_purchase_reason(db,1),"pending")
        change_state(self.path,cid,self.row(cid)["revision"],"ended")
        self.sql("UPDATE tariffs SET price_rub=150,duration_days=40 WHERE id=1")
        self.assertEqual(settle_verified_success(self.path,pid,self.event(provider,pid)),"consumed")
        self.assertEqual(settle_verified_success(self.path,pid,self.event(provider,pid)),"done")
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(paid_days_for(db,pid,60),30)
        self.assertEqual(self.row(cid)["stats"]["held"],0)
        self.assertEqual(provider.calls,1)

    def test_verified_cancellation_releases_capacity_and_can_retry(self):
        cid,code=self.publish(max_uses="1")
        provider,row,pid,url=self.order(code)
        p=provider.items[pid]
        p.status="canceled"
        self.assertEqual(check_open(self.path,provider,1)[0],"canceled")
        self.assertIsNone(open_claim(self.path,1))
        self.assertEqual(record_canceled(self.path,pid,metadata=p.metadata,amount=p.amount.value),"done")
        self.assertEqual(self.sql("SELECT state FROM marketing_claims"),[("released",)])
        self.assertTrue(visit(self.path,code,4)["available"])
        _,_,pid2,_=self.order(code,provider,owner=1,key="b")
        self.assertNotEqual(pid,pid2)
        self.assertEqual(self.row(cid)["stats"]["invoices"],2)

    def test_ambiguous_provider_request_recovered_not_replayed(self):
        cid,code=self.publish()
        q=visit(self.path,code,1)
        provider=Provider(ambiguous=True)
        with self.assertRaises(TimeoutError):
            create_checkout(self.path,provider,"a"*64,1,code,q["tag"],"fixture_bot")
        self.assertTrue(has_unbound(self.path))
        with self.assertRaises(CampaignBusy):
            create_checkout(self.path,provider,"b"*64,1,code,q["tag"],"fixture_bot")
        self.assertEqual(provider.calls,1)
        self.assertEqual(check_open(self.path,provider,1),("pending",12000,"https://example.invalid/pay"))
        self.assertFalse(has_unbound(self.path))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM payments"),[(1,)])

    def test_webhook_recovers_unbound_invoice_with_exact_marker(self):
        _,code=self.publish()
        q=visit(self.path,code,1)
        row,_=reserve(self.path,"a"*64,1,code,q["tag"])
        meta=metadata_for(row)
        with self.assertRaises(ValueError):
            recover_verified_binding(self.path,"recovered",meta|{"marketing_source":"bad"},"120.00")
        self.assertTrue(has_unbound(self.path))
        self.assertTrue(recover_verified_binding(self.path,"recovered",meta,"120.00"))
        self.assertFalse(has_unbound(self.path))
        self.assertTrue(validate_binding(self.path,"recovered",meta,"120.00"))

    def test_capacity_reserved_atomically_across_users(self):
        cid,code=self.publish(max_uses="1")
        quotes={owner:visit(self.path,code,owner)["tag"] for owner in (1,4)}
        def attempt(owner):
            try:
                reserve(self.path,("a" if owner==1 else "b")*64,owner,code,quotes[owner])
                return "reserved"
            except CampaignBusy:
                return "blocked"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(attempt,(1,4))),["reserved","blocked"])
        self.assertEqual(self.row(cid)["stats"]["held"],1)

    def test_fulfillment_and_referral_duration_and_refund_stats(self):
        from payment_fulfillment import process_verified_payment
        from test_payment_fulfillment import FakeVpn
        cid,code=self.publish()
        provider,row,pid,url=self.order(code)
        event=self.event(provider,pid)
        vpn=FakeVpn(existing_id=7)
        notice=AsyncMock()
        async def run():
            return await process_verified_payment(pid,{"object":event},db_path=self.path,vpn_api=vpn,notifier=notice)
        self.assertFalse(asyncio.run(run()))
        self.assertEqual(vpn.create_count,0)
        settle_verified_success(self.path,pid,event)
        with patch("referral_accrual.record_completed_purchase",return_value="recorded") as award:
            self.assertTrue(asyncio.run(run()))
            self.assertTrue(asyncio.run(run()))
            award.assert_called_once()
            self.assertEqual(award.call_args.args[2],30)
        self.assertEqual(vpn.create_count,1)
        self.assertEqual(vpn.create_args["days"],60)
        self.assertIn("30 + 30 дней = 60 дней",notice.await_args.args[1])
        from purchase_admin_notifications import message
        with sqlite3.connect(self.path) as db:
            card=message(db,(pid,1,1,12000,7,"new_key",60,"sent"))
        self.assertIn("Акция №",card)
        self.assertIn("30 + 30 дней = 60 дней",card)
        self.assertEqual(self.sql("SELECT duration_days FROM purchase_admin_outbox"),[(60,)])
        self.assertEqual(self.row(cid)["stats"]["fulfilled"],1)
        self.assertEqual(self.row(cid)["stats"]["revenue_kopecks"],12000)
        self.assertEqual(record_refund(self.path,pid,"120.00"),"full_done")
        self.assertEqual(self.row(cid)["stats"]["refunded"],1)
        self.assertEqual(self.row(cid)["stats"]["revenue_kopecks"],0)
        self.assertFalse(visit(self.path,code,1)["available"])


    def prepare_renewal_fixture(self):
        self.sql("ALTER TABLE subscriptions ADD COLUMN server_id INTEGER DEFAULT 1")
        self.sql("ALTER TABLE subscriptions ADD COLUMN managed_by_vpn4us INTEGER DEFAULT 1")
        self.sql("ALTER TABLE subscriptions ADD COLUMN xui_client_uid TEXT DEFAULT 'uid7'")
        self.sql("ALTER TABLE subscriptions ADD COLUMN xui_subid TEXT DEFAULT 'sub7'")
        self.sql("CREATE TABLE servers(id INTEGER PRIMARY KEY,is_active INTEGER)")
        self.sql("INSERT INTO servers VALUES(1,1)")
        return (1,1,"Месяц",30,0,3)

    def test_campaign_renewal_checkout_exact_binding_and_recovery(self):
        from marketing_checkout import verify_renewal_target
        from auto_renewal import manual_attempt_pending
        expected=self.prepare_renewal_fixture()
        cid,code=self.publish(allow_renewals="1")
        q=visit(self.path,code,1)
        self.assertTrue(q["allow_renewals"])
        provider=Provider(ambiguous=True)
        with patch("subscription_renewal.checkout_preflight",return_value=expected):
            with self.assertRaises(TimeoutError):
                create_checkout(self.path,provider,"a"*64,1,code,q["tag"],"fixture_bot",subscription_id=7)
        with sqlite3.connect(self.path) as db:
            self.assertTrue(manual_attempt_pending(db,7))
        self.assertEqual(check_open(self.path,provider,1)[0],"pending")
        pid=next(iter(provider.items))
        meta=provider.items[pid].metadata
        self.assertEqual((meta["action"],meta["subscription_id"]),("renew","7"))
        self.assertEqual(self.sql("SELECT duration_days FROM checkout_terms"),[(60,)])
        for forged in ({"subscription_id":""},{"subscription_id":"8"},{"action":"new_key"}):
            with self.assertRaises(ValueError):
                validate_binding(self.path,pid,meta|forged,"120.00")
        self.assertTrue(validate_binding(self.path,pid,meta,"120.00"))
        with sqlite3.connect(self.path) as db:
            self.assertFalse(manual_attempt_pending(db,7))
            verify_renewal_target(db,pid,1,7)
            db.execute("UPDATE subscriptions SET xui_client_uid='changed' WHERE id=7")
            with self.assertRaises(ValueError):
                verify_renewal_target(db,pid,1,7)
        self.assertEqual(provider.calls,1)

    def test_campaign_renewal_requires_admin_opt_in_and_verified_preflight(self):
        expected=self.prepare_renewal_fixture()
        _,code=self.publish()
        q=visit(self.path,code,1)
        self.assertFalse(q["allow_renewals"])
        provider=Provider()
        with patch("subscription_renewal.checkout_preflight",return_value=expected):
            with self.assertRaises(ValueError):
                create_checkout(self.path,provider,"a"*64,1,code,q["tag"],"fixture_bot",subscription_id=7)
        self.assertEqual(provider.calls,0)
        _,code=self.publish(allow_renewals="1")
        q=visit(self.path,code,1)
        with patch("subscription_renewal.checkout_preflight",side_effect=ValueError("not verified")):
            with self.assertRaises(ValueError):
                create_checkout(self.path,provider,"a"*64,1,code,q["tag"],"fixture_bot",subscription_id=7)
        self.assertEqual(provider.calls,0)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM marketing_claims"),[(0,)])

    def test_campaign_renewal_discount_and_fulfillment_once(self):
        from payment_fulfillment import process_verified_payment
        from test_payment_fulfillment import FakeVpn
        expected=self.prepare_renewal_fixture()
        cid,code=self.publish(allow_renewals="1",bonus_days="0",discount_percent="25",offer_type="discount")
        q=visit(self.path,code,1)
        provider=Provider()
        with patch("subscription_renewal.checkout_preflight",return_value=expected):
            row,pid,url=create_checkout(self.path,provider,"b"*64,1,code,q["tag"],"fixture_bot",subscription_id=7)
        self.assertEqual(row["price_kopecks"],9000)
        event=self.event(provider,pid)
        settle_verified_success(self.path,pid,event)
        vpn=FakeVpn(existing_id=7)
        notice=AsyncMock()
        async def run():
            return await process_verified_payment(pid,{"object":event},db_path=self.path,vpn_api=vpn,notifier=notice)
        with patch("referral_accrual.record_completed_purchase",return_value="recorded") as award:
            self.assertTrue(asyncio.run(run()))
            self.assertTrue(asyncio.run(run()))
            award.assert_called_once()
            self.assertEqual(award.call_args.args[2:],(30,"renew"))
        self.assertEqual(vpn.create_count,0)
        self.assertEqual(vpn.extend_count,1)
        self.assertEqual(vpn.extend_args["subscription_id"],7)
        self.assertEqual(vpn.extend_args["days_to_add"],30)
        self.assertEqual(self.row(cid)["stats"]["fulfilled_renewals"],1)
        self.assertEqual(self.row(cid)["stats"]["fulfilled_new_keys"],0)
        self.assertEqual(self.row(cid)["stats"]["revenue_kopecks"],9000)


class CampaignTelegramOfferTests(unittest.IsolatedAsyncioTestCase):
    async def test_offer_is_fresh_explicit_and_never_creates_payment(self):
        from aiogram import types
        from html import escape
        from balance_ledger import rubles
        from test_renewal_checkout import load_functions
        import screen_navigation
        offer={"available":True,"open":False,"title":"Test","description":"Bonus",
            "name":"Месяц","paid_days":30,"bonus_days":30,"price_kopecks":12000,
            "traffic_gb":0,"ip_limit":3,"source_code":"m_"+"a"*24,"tag":"b"*16}
        env=load_functions("handlers/payments.py",{"_campaign_buttons","show_campaign_offer"},
            dict(types=types,rubles=rubles,escape=escape,asyncio=asyncio,DB_PATH="unused",
            get_main_keyboard=Mock(return_value=None)))
        with patch("marketing_checkout.visit",return_value=offer),patch.object(screen_navigation,"render_command",new_callable=AsyncMock) as render:
            await env["show_campaign_offer"](SimpleNamespace(from_user=SimpleNamespace(id=1)),offer["source_code"])
        self.assertTrue(render.await_args.kwargs["force_new"])
        self.assertIn("Итого: 60 дней за 120,00 ₽",render.await_args.args[1])
        button=render.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertIn("30 + 30",button.text)
        self.assertEqual(button.callback_data,"campaign_buy_"+offer["source_code"]+"_"+offer["tag"])
        # Same-bot personal broadcast opens in the tapped text message.
        offer["description"]=""
        msg=SimpleNamespace(from_user=SimpleNamespace(id=999))
        cb=SimpleNamespace(from_user=SimpleNamespace(id=1))
        with patch("marketing_checkout.visit",return_value=offer) as visit_mock,patch.object(screen_navigation,"render_screen",new_callable=AsyncMock) as edit,patch.object(screen_navigation,"render_command",new_callable=AsyncMock) as send:
            await env["show_campaign_offer"](msg,offer["source_code"],callback=cb)
        self.assertEqual(visit_mock.call_args.args[2],1)
        self.assertIs(edit.await_args.args[0],msg)
        self.assertNotIn("\n\n\n\n",edit.await_args.args[1])
        send.assert_not_awaited()


class PreviousOrdinaryCampaignTests(unittest.TestCase):
    setUp=CampaignCheckoutTests.setUp
    sql=CampaignCheckoutTests.sql
    campaign=CampaignCheckoutTests.campaign
    row=CampaignCheckoutTests.row
    publish=CampaignCheckoutTests.publish
    order=CampaignCheckoutTests.order
    def previous(self):
        from order_terms import ensure_schema,bind
        from promo_first_purchase import begin_ordinary,finish_ordinary
        begin_ordinary(self.path,"ordinary",1,1)
        with sqlite3.connect(self.path) as db:
            ensure_schema(db)
            db.execute("INSERT INTO checkout_terms(checkout_id,telegram_id,tariff_id,name,duration_days,traffic_gb,ip_limit) VALUES('ordinary',1,1,'Месяц',30,0,3)")
            db.execute("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status) VALUES('old-pending',1,1,120,'pending')")
            bind(db,"ordinary","old-pending")
            finish_ordinary(db,"ordinary","old-pending")

    def test_existing_unpaid_order_no_longer_blocks_public_campaign(self):
        self.previous()
        _,code=self.publish()
        q=visit(self.path,code,1)
        self.assertTrue(q["available"],q)
        self.assertEqual(q["previous_count"],1)
        provider,row,pid,url=self.order(code)
        self.assertEqual(self.sql("SELECT payment_id,status FROM payments ORDER BY id"),[("old-pending","pending"),(pid,"pending")])
        self.assertEqual(self.sql("SELECT duration_days FROM checkout_terms ORDER BY checkout_id"),[(60,),(30,)])

    def test_first_purchase_and_ambiguous_orders_stay_blocked(self):
        self.previous()
        _,code=self.publish(audience="new")
        self.assertFalse(visit(self.path,code,1)["available"])
        _,public=self.publish()
        self.sql("INSERT INTO payment_processing(payment_id,payment_state,vpn_state) VALUES('old-pending','verified','processing')")
        self.assertFalse(visit(self.path,public,1)["available"])

    def test_previous_pending_added_after_offer_invalidates_quote(self):
        _,code=self.publish()
        before=visit(self.path,code,1)
        self.previous()
        with self.assertRaises(CampaignConflict):
            reserve(self.path,"a"*64,1,code,before["tag"])


class DiscountCampaignTests(unittest.TestCase):
    setUp=CampaignCheckoutTests.setUp
    sql=CampaignCheckoutTests.sql
    campaign=CampaignCheckoutTests.campaign
    row=CampaignCheckoutTests.row
    publish=CampaignCheckoutTests.publish
    order=CampaignCheckoutTests.order
    event=CampaignCheckoutTests.event

    def test_discount_draft_copy_edit_and_exclusive_type(self):
        for extra in ({"discount_percent":"25"}, {"discount_percent":"91","bonus_days":"0"},
                      {"discount_percent":"12.5","bonus_days":"0"}, {"discount_percent":"0","bonus_days":"0"},
                      {"offer_type":"discount","discount_percent":"","bonus_days":"30"},
                      {"offer_type":"bonus","discount_percent":"25","bonus_days":"0"}):
            with self.assertRaises(ValueError,msg=str(extra)):
                self.campaign(**extra)
        cid=self.campaign(discount_percent="25",bonus_days="",offer_type="discount")
        r=self.row(cid)
        self.assertEqual((r["discount_percent"],r["list_price_kopecks"],r["price_kopecks"],r["bonus_days"],r["paid_days"]),
                         (25,12000,9000,0,30))
        copy=duplicate(self.path,cid,r["revision"])
        self.assertEqual(self.row(copy)["price_kopecks"],9000)
        edit(self.path,copy,self.row(copy)["revision"],**(self.fields|{"discount_percent":"50","bonus_days":"0","offer_type":"discount"}))
        self.assertEqual(self.row(copy)["price_kopecks"],6000)
        edit(self.path,copy,self.row(copy)["revision"],**(self.fields|{"discount_percent":"","offer_type":"bonus"}))
        self.assertEqual((self.row(copy)["price_kopecks"],self.row(copy)["bonus_days"]),(12000,30))
        self.assertEqual(self.sql("SELECT price_rub FROM tariffs WHERE id=1"),[(120.0,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM payments"),[(0,)])

    def test_discount_rounding_never_free_or_unchanged(self):
        from marketing_schema import discounted_price
        self.assertEqual(discounted_price(999,25),749)
        self.assertEqual(discounted_price(105,50),53)
        for price,pct in ((1,1),(1,90),(0,20),(100,100),(100,0)):
            with self.assertRaises(ValueError):
                discounted_price(price,pct)

    def test_discount_fulfillment_referral_and_refund_use_frozen_terms(self):
        from payment_fulfillment import process_verified_payment
        from test_payment_fulfillment import FakeVpn
        cid,code=self.publish(discount_percent="25",bonus_days="0")
        q=visit(self.path,code,1)
        self.assertEqual((q["price_kopecks"],q["list_price_kopecks"],q["bonus_days"]),(9000,12000,0))
        draft=broadcast_prefill(self.path,code)
        self.assertIn("Скидка 25%",draft["message"])
        self.assertIn("90,00",draft["message"])
        self.assertIn("120,00",draft["message"])
        provider,row,pid,url=self.order(code)
        self.assertEqual(provider.items[pid].amount.value,"90.00")
        self.assertEqual(self.sql("SELECT amount_rub,status FROM payments"),[(90.0,"pending")])
        self.assertEqual(self.sql("SELECT duration_days FROM checkout_terms"),[(30,)])
        self.assertEqual(self.sql("SELECT discount_percent,list_price_kopecks FROM marketing_claims"),[(25,12000)])
        with self.assertRaises(ValueError):
            validate_binding(self.path,pid,provider.items[pid].metadata,"120.00")
        # Changes after invoice creation cannot alter its price or duration.
        change_state(self.path,cid,self.row(cid)["revision"],"ended")
        self.sql("UPDATE tariffs SET price_rub=150,duration_days=60 WHERE id=1")
        event=self.event(provider,pid)
        settle_verified_success(self.path,pid,event)
        vpn=FakeVpn(existing_id=7)
        notice=AsyncMock()
        async def run():
            return await process_verified_payment(pid,{"object":event},db_path=self.path,vpn_api=vpn,notifier=notice)
        with patch("referral_accrual.record_completed_purchase",return_value="recorded") as award:
            self.assertTrue(asyncio.run(run()))
            self.assertTrue(asyncio.run(run()))
            award.assert_called_once()
            self.assertEqual(award.call_args.args[2],30)
        self.assertEqual(vpn.create_count,1)
        self.assertEqual(vpn.create_args["days"],30)
        self.assertIn("скидка 25%",notice.await_args.args[1])
        self.assertIn("90,00 ₽ вместо 120,00 ₽",notice.await_args.args[1])
        from purchase_admin_notifications import message
        with sqlite3.connect(self.path) as db:
            card=message(db,(pid,1,1,9000,7,"new_key",30,"sent"))
        self.assertIn("скидка 25%",card)
        self.assertEqual(self.row(cid)["stats"]["revenue_kopecks"],9000)
        self.assertEqual(record_refund(self.path,pid,"90.00"),"full_done")
        self.assertEqual(self.row(cid)["stats"]["revenue_kopecks"],0)
        self.assertFalse(visit(self.path,code,1)["available"])

    def test_discount_price_change_invalidates_unaccepted_quote(self):
        _,code=self.publish(discount_percent="25",bonus_days="0")
        q=visit(self.path,code,1)
        self.sql("UPDATE tariffs SET price_rub=150 WHERE id=1")
        with self.assertRaises(CampaignBusy):
            reserve(self.path,"a"*64,1,code,q["tag"])
        self.assertFalse(visit(self.path,code,1)["available"])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM payments"),[(0,)])

    def test_discount_cancel_releases_capacity(self):
        cid,code=self.publish(discount_percent="25",bonus_days="0",max_uses="1")
        provider,row,pid,url=self.order(code)
        self.assertFalse(visit(self.path,code,4)["available"])
        provider.items[pid].status="canceled"
        self.assertEqual(check_open(self.path,provider,1)[0],"canceled")
        self.assertTrue(visit(self.path,code,4)["available"])
        self.assertEqual(self.row(cid)["stats"]["held"],0)


class MarketingSchemaMigrationTests(unittest.TestCase):
    setUp=CampaignCheckoutTests.setUp
    sql=CampaignCheckoutTests.sql
    campaign=CampaignCheckoutTests.campaign
    row=CampaignCheckoutTests.row

    def legacy_tables(self):
        # Exact pre-V36.4 table columns and constraints. Include a linked
        # pending legacy bonus-day purchase, visits, source, and terms.
        from marketing_schema import CAMPAIGNS,CLAIMS,CLAIM_INDEXES
        from marketing_campaigns import terms
        from order_terms import ensure_schema
        def old(ddl):
            ddl=ddl.replace("bonus_days BETWEEN 0 AND 365","bonus_days BETWEEN 1 AND 365")
            ddl=ddl.replace("        discount_percent INTEGER NOT NULL DEFAULT 0 CHECK(discount_percent BETWEEN 0 AND 90),\n        list_price_kopecks INTEGER,\n","")
            return ddl[:ddl.index(",\n        CHECK((discount_percent=0")]+"\n    )"
        start,end=terms(self.fields["start"],self.fields["end"])
        self.code="m_"+"a"*24
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(old(CAMPAIGNS))
            db.execute("""CREATE TABLE marketing_sources(id INTEGER PRIMARY KEY,
                campaign_id INTEGER NOT NULL REFERENCES marketing_campaigns(id),kind TEXT NOT NULL,
                label TEXT NOT NULL,code TEXT NOT NULL UNIQUE,UNIQUE(campaign_id,label))""")
            db.execute("""CREATE TABLE marketing_visits(campaign_id INTEGER NOT NULL REFERENCES marketing_campaigns(id),
                source_code TEXT NOT NULL REFERENCES marketing_sources(code),telegram_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(source_code,telegram_id))""")
            db.execute(old(CLAIMS))
            for ddl in CLAIM_INDEXES:
                db.execute(ddl)
            db.execute("""INSERT INTO marketing_campaigns(id,title,description,starts_at,ends_at,tariff_id,price_kopecks,
                paid_days,bonus_days,audience,max_uses,state) VALUES(7,'Old','Gift',?,?,1,12000,30,30,'all',10,'active')""",(start,end))
            db.execute("INSERT INTO marketing_sources VALUES(3,7,'post','Original',?)",(self.code,))
            db.execute("INSERT INTO marketing_visits(campaign_id,source_code,telegram_id) VALUES(7,?,1)",(self.code,))
            db.execute("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status) VALUES('legacy-bonus',1,1,120,'pending')")
            ensure_schema(db)
            db.execute("""INSERT INTO checkout_terms(checkout_id,payment_id,telegram_id,tariff_id,name,duration_days,traffic_gb,ip_limit)
                VALUES(?,'legacy-bonus',1,1,'Месяц',60,0,3)""",("b"*64,))
            db.execute("""INSERT INTO marketing_claims(checkout_id,campaign_id,source_code,telegram_id,tariff_id,
                price_kopecks,paid_days,bonus_days,payment_id,state) VALUES(?,7,?,1,1,12000,30,30,'legacy-bonus','attached')""",("b"*64,self.code))

    def test_migration_preserves_existing_campaign_claim_and_revision(self):
        from marketing_schema import upgrade,OLD_CAMPAIGN_COLUMNS,OLD_CLAIM_COLUMNS
        self.legacy_tables()
        before=self.row(7)
        tables=("marketing_campaigns","marketing_claims","marketing_sources","marketing_visits","payments","checkout_terms")
        fields=(",".join(OLD_CAMPAIGN_COLUMNS),",".join(OLD_CLAIM_COLUMNS),"*","*","*","*")
        snapshots=[self.sql("SELECT "+f+" FROM "+t) for f,t in zip(fields,tables)]
        self.assertEqual(before["discount_percent"],0)
        upgrade(self.path)
        upgrade(self.path)
        self.assertEqual(snapshots,[self.sql("SELECT "+f+" FROM "+t) for f,t in zip(fields,tables)])
        self.assertEqual(self.row(7)["revision"],before["revision"])
        self.assertEqual(self.row(7)["allow_renewals"],0)
        self.assertEqual(self.sql("PRAGMA foreign_key_check"),[])
        self.assertEqual(self.sql("PRAGMA quick_check"),[("ok",)])
        claim=open_claim(self.path,1)
        self.assertEqual(claim["bonus_days"],30)
        self.assertTrue(validate_binding(self.path,"legacy-bonus",metadata_for(claim),"120.00"))
        self.assertEqual(settle_verified_success(self.path,"legacy-bonus",{"id":"legacy-bonus","metadata":metadata_for(claim),"amount_rub":"120.00"}),"consumed")
        cid=self.campaign(discount_percent="20",bonus_days="0")
        self.assertEqual(self.row(cid)["price_kopecks"],9600)

    def test_migration_rolls_back_both_tables_on_unexpected_schema(self):
        from marketing_schema import upgrade
        self.legacy_tables()
        self.sql("CREATE INDEX unexpected_marketing_index ON marketing_claims(state)")
        with self.assertRaises(ValueError):
            upgrade(self.path)
        self.assertNotIn("discount_percent",{r[1] for r in self.sql("PRAGMA table_info(marketing_campaigns)")})
        self.assertNotIn("discount_percent",{r[1] for r in self.sql("PRAGMA table_info(marketing_claims)")})
        self.assertEqual(self.sql("SELECT state FROM marketing_claims"),[("attached",)])
        self.assertEqual(self.sql("PRAGMA foreign_key_check"),[])
