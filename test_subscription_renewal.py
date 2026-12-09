import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime,timedelta,timezone
from pathlib import Path
from subscription_renewal import DAY_MS,renewal_days,renew_subscription,expiry_presentation

NOW=1800000000000
EMAIL="test@example.invalid"


class FakePanel:
    def __init__(self,expiry,enabled=True,total=0,used=0):
        self.client={"email":EMAIL,"uuid":"uid","subId":"sid","enable":enabled,"expiryTime":expiry,"totalGB":total}
        self.client["limitIp"]=10
        self.ids=[5,8]
        self.used=used
        self.writes=[]
        self.fail=False
        self.reenable=True

    def _request(self,method,path,data=None,retries=None):
        if path.endswith("/server/status"):
            return {"success":True,"obj":{"panelVersion":"3.12.0"}}
        if method=="GET":
            return {"success":True,"obj":{"client":dict(self.client),"inboundIds":list(self.ids),"usedTraffic":self.used}}
        self.writes.append((path,data,retries))
        if "/clients/update/" in path:
            self.client.update(data)
            return None if self.fail else {"success":True}
        self.client["expiryTime"]+=data["addDays"]*DAY_MS
        if self.reenable:
            self.client["enable"]=True
        return None if self.fail else {"success":True,"obj":{"adjusted":1}}


    def get_inbounds(self,**kwargs):
        return [{"id":i,"protocol":"vless","settings":{"clients":[dict(self.client)]}} for i in self.ids]


class RenewalTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executescript("""
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER);
                CREATE TABLE servers(id INTEGER PRIMARY KEY,url TEXT,api_token TEXT,is_active INTEGER);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER,server_id INTEGER,
                    tariff_id INTEGER,end_date TEXT,xui_email TEXT,xui_client_uid TEXT,xui_subid TEXT,
                    is_active INTEGER,managed_by_vpn4us INTEGER);
                CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER);
                INSERT INTO users VALUES(42,0);
                INSERT INTO servers VALUES(2,'https://example.invalid','synthetic',1);
                INSERT INTO subscription_inbound_memberships VALUES(1,2,5),(1,2,8);
            """)

    def setup_client(self,expiry,**kwargs):
        self.panel=FakePanel(expiry,**kwargs)
        self.original=datetime.fromtimestamp(expiry/1000,timezone.utc).isoformat()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO subscriptions VALUES(1,42,2,3,?,'test@example.invalid','uid','sid',1,1)",(self.original,))

    def renew(self):
        return renew_subscription(self.path,1,3,4,lambda **kw:self.panel,clock=lambda:NOW)

    def end(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT end_date,tariff_id FROM subscriptions WHERE id=1").fetchone()

    def test_active_exact_extension(self):
        self.setup_client(NOW+DAY_MS)
        self.assertEqual(int(self.renew().timestamp()*1000),NOW+4*DAY_MS)
        self.assertEqual(self.panel.writes,[("/panel/api/clients/bulkAdjust",{"emails":[EMAIL],"addDays":3},1)])
        self.assertEqual(self.end()[1],4)

    def test_expired_rounding_and_reactivation(self):
        self.setup_client(NOW-2*DAY_MS-1000,enabled=False)
        target=int(self.renew().timestamp()*1000)
        self.assertGreaterEqual(target,NOW+3*DAY_MS)
        self.assertLess(target,NOW+4*DAY_MS)
        self.assertTrue(self.panel.client["enable"])
        self.assertEqual(self.panel.writes[0][1]["addDays"],6)

    def setup_paid(self,expiry,*,enabled=True,total=5*1024**3,used=2*1024**3,traffic=0,ip=3):
        self.setup_client(expiry,enabled=enabled,total=total,used=used)
        from manual_key_terms import ensure_schema
        from order_terms import ensure_schema as order_schema
        with sqlite3.connect(self.path) as db:
            ensure_schema(db)
            order_schema(db)
            db.executescript("""
                CREATE TABLE payments(payment_id TEXT PRIMARY KEY,telegram_id INTEGER,
                    tariff_id INTEGER,amount_rub REAL,status TEXT,origin TEXT);
                CREATE TABLE payment_processing(payment_id TEXT PRIMARY KEY,payment_state TEXT,
                    vpn_state TEXT,refund_state TEXT,is_legacy INTEGER,subscription_id INTEGER);
                INSERT INTO payments VALUES('pay',42,4,120,'pending','native');
                INSERT INTO payment_processing VALUES('pay','verified','processing','none',0,NULL);
                INSERT INTO manual_subscription_terms VALUES(1,5,10,3);
            """)
            db.execute("INSERT INTO checkout_terms VALUES('checkout','pay',42,4,'Month',3,?,?)",(traffic,ip))

    def paid_renew(self):
        return renew_subscription(self.path,1,3,4,lambda **kw:self.panel,
                                  clock=lambda:NOW,payment_id="pay")

    def test_paid_trial_conversion_uses_order_terms_and_keeps_identity(self):
        self.setup_paid(NOW+DAY_MS,ip=0)
        self.assertEqual(int(self.paid_renew().timestamp()*1000),NOW+4*DAY_MS)
        self.assertEqual(self.panel.writes,[
            ("/panel/api/clients/update/test%40example.invalid?inboundIds=5,8",
             {"expiryTime":NOW+4*DAY_MS,"totalGB":0,"limitIp":0},1)])
        self.assertEqual((self.panel.client["uuid"],self.panel.client["subId"],self.panel.used),("uid","sid",2*1024**3))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT traffic_gb,ip_limit FROM manual_subscription_terms").fetchone(),(0,0))
        self.assertEqual(self.end()[1],4)

    def test_paid_expired_trial_preserves_reactivation_and_applies_limits(self):
        self.setup_paid(NOW-DAY_MS,enabled=False)
        self.paid_renew()
        self.assertTrue(self.panel.client["enable"])
        self.assertEqual((self.panel.client["totalGB"],self.panel.client["limitIp"]),(0,3))
        self.assertEqual(len(self.panel.writes),2)
        self.assertIn("addDays",self.panel.writes[0][1])
        self.assertNotIn("expiryTime",self.panel.writes[1][1])

    def test_paid_ambiguous_write_does_not_commit_or_extend_again(self):
        self.setup_paid(NOW+DAY_MS)
        self.panel.fail=True
        with self.assertRaises(ValueError): self.paid_renew()
        self.assertEqual(self.end(),(self.original,3))
        with self.assertRaises(ValueError): self.paid_renew()
        self.assertEqual(len(self.panel.writes),1)

    def test_paid_cap_cannot_be_below_retained_usage(self):
        self.setup_paid(NOW+DAY_MS,traffic=1)
        with self.assertRaises(ValueError): self.paid_renew()
        self.assertFalse(self.panel.writes)

    def test_paid_order_requires_processing_claim(self):
        self.setup_paid(NOW+DAY_MS)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE payment_processing SET vpn_state='done'")
        with self.assertRaises(ValueError): self.paid_renew()
        self.assertFalse(self.panel.writes)

    def test_restricted_paid_renewal_updates_expiry_only(self):
        from unittest.mock import patch
        self.setup_paid(NOW+DAY_MS,total=0,traffic=0,ip=10)
        self.panel.client["group"]="GLOBAL_ONLY"
        proof=({},(5,8),{"group":"GLOBAL_ONLY"},{},self.panel.used)
        with patch("inbound_policy.dynamic_enabled",return_value=True), \
             patch("historical_key_attestation.traffic_only",return_value=True), \
             patch("subscription_renewal.restricted_paid_snapshot",return_value=proof) as snap, \
             patch("dynamic_memberships.reconcile_locked") as reconcile:
            self.assertEqual(int(self.paid_renew().timestamp()*1000),NOW+4*DAY_MS)
            reconcile.assert_not_called()
            self.assertEqual(snap.call_count,3)
        self.assertEqual(self.panel.writes,[
            ("/panel/api/clients/update/test%40example.invalid?inboundIds=5,8",
             {"expiryTime":NOW+4*DAY_MS},1)])
        self.assertEqual(self.panel.client["group"],"GLOBAL_ONLY")

    def test_restricted_paid_preflight_failure_never_writes(self):
        from unittest.mock import patch
        self.setup_paid(NOW+DAY_MS,total=0,traffic=0,ip=10)
        with patch("inbound_policy.dynamic_enabled",return_value=True), \
             patch("historical_key_attestation.traffic_only",return_value=True), \
             patch("subscription_renewal.restricted_paid_snapshot",side_effect=ValueError("proof failed")):
            with self.assertRaises(ValueError):
                self.paid_renew()
        self.assertFalse(self.panel.writes)

    def test_restricted_paid_expired_key_never_writes(self):
        from unittest.mock import patch
        self.setup_paid(NOW-DAY_MS,enabled=False,total=0,traffic=0,ip=10)
        with patch("inbound_policy.dynamic_enabled",return_value=True), \
             patch("historical_key_attestation.traffic_only",return_value=True), \
             patch("subscription_renewal.restricted_paid_snapshot") as snap:
            with self.assertRaises(ValueError):
                self.paid_renew()
            snap.assert_not_called()
        self.assertFalse(self.panel.writes)

    def test_restricted_lost_ack_and_stale_read_only_retries(self):
        from unittest.mock import patch
        self.setup_paid(NOW+DAY_MS,total=0,traffic=0,ip=10)
        self.panel.client["group"]="GLOBAL_ONLY"
        self.panel.fail=True
        proof=({},(5,8),{"group":"GLOBAL_ONLY"},{},self.panel.used)
        import subscription_renewal as renewal
        original=renewal.verify_paid_update
        calls=[]
        def delayed(*args,**kwargs):
            calls.append(1)
            if len(calls)==1:
                raise ValueError("stale panel read")
            return original(*args,**kwargs)
        with patch("inbound_policy.dynamic_enabled",return_value=True), \
             patch("historical_key_attestation.traffic_only",return_value=True), \
             patch("subscription_renewal.restricted_paid_snapshot",return_value=proof), \
             patch("subscription_renewal.verify_paid_update",side_effect=delayed), \
             patch("subscription_renewal.time.sleep"):
            self.assertEqual(int(self.paid_renew().timestamp()*1000),NOW+4*DAY_MS)
            self.assertEqual(len(calls),2)
        self.assertEqual(len(self.panel.writes),1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("""SELECT original_expiry_ms,target_expiry_ms,state
                FROM restricted_paid_renewal_ops""").fetchone(),(NOW+DAY_MS,NOW+4*DAY_MS,"local_done"))

    def test_restricted_unconfirmed_write_is_durably_held(self):
        from unittest.mock import patch
        self.setup_paid(NOW+DAY_MS,total=0,traffic=0,ip=10)
        proof=({},(5,8),{}, {},self.panel.used)
        with patch("inbound_policy.dynamic_enabled",return_value=True), \
             patch("historical_key_attestation.traffic_only",return_value=True), \
             patch("subscription_renewal.restricted_paid_snapshot",return_value=proof), \
             patch("subscription_renewal.verify_paid_update",side_effect=ValueError("no confirmed readback")) as read, \
             patch("subscription_renewal.time.sleep"):
            with self.assertRaises(ValueError):
                self.paid_renew()
            self.assertEqual(read.call_count,4)
            self.assertEqual(self.end(),(self.original,3))
            with self.assertRaisesRegex(ValueError,"awaits reconciliation"):
                self.paid_renew()
        self.assertEqual(len(self.panel.writes),1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM restricted_paid_renewal_ops").fetchone(),("prepared",))

    def test_paid_snapshot_never_accepts_checkout_preview(self):
        from subscription_renewal import restricted_paid_snapshot
        with self.assertRaisesRegex(ValueError,"Explicit paid renewal binding"):
            restricted_paid_snapshot(self.path,1,42,None,(0,10,0),"2099-01-01",NOW,None,None)

    def test_exact_day_and_boundary(self):
        self.assertEqual(renewal_days(NOW,NOW,3),3)
        self.assertEqual(renewal_days(NOW-DAY_MS,NOW,3),4)
        self.assertEqual(renewal_days(NOW-1,NOW,3),4)

    def test_blocked_user_and_local_subscription(self):
        self.setup_client(NOW-1000,enabled=False)
        for sql in ("UPDATE users SET is_blocked=1","UPDATE users SET is_blocked=0; UPDATE subscriptions SET is_active=0"):
            with closing(sqlite3.connect(self.path)) as db,db:
                db.executescript(sql)
            with self.assertRaises(ValueError):
                self.renew()
            self.assertEqual(self.panel.writes,[])

    def test_disabled_unexpired(self):
        self.setup_client(NOW+1000,enabled=False)
        with self.assertRaises(ValueError):
            self.renew()
        self.assertEqual(self.panel.writes,[])

    def test_traffic_depletion_not_reactivated(self):
        self.setup_client(NOW-1000,enabled=False,total=100,used=100)
        with self.assertRaises(ValueError):
            self.renew()
        self.assertEqual(self.panel.writes,[])

    def test_wrong_identity_or_membership(self):
        self.setup_client(NOW-1000,enabled=False)
        self.panel.client["subId"]="wrong"
        with self.assertRaises(ValueError):
            self.renew()
        self.panel.client["subId"]="sid"
        self.panel.ids=[5,9]
        with self.assertRaises(ValueError):
            self.renew()
        self.assertEqual(self.panel.writes,[])

    def test_ambiguous_write_never_commits_or_replays(self):
        self.setup_client(NOW-1000,enabled=False)
        self.panel.fail=True
        with self.assertRaises(ValueError):
            self.renew()
        self.assertEqual(len(self.panel.writes),1)
        self.assertEqual(self.end(),(self.original,3))
        with self.assertRaises(ValueError):
            self.renew()
        self.assertEqual(len(self.panel.writes),1)

    def test_still_disabled_after_update(self):
        self.setup_client(NOW-1000,enabled=False)
        self.panel.reenable=False
        with self.assertRaises(ValueError):
            self.renew()
        self.assertEqual(self.end(),(self.original,3))
        self.assertEqual(len(self.panel.writes),1)

    def test_compact_key_display_keeps_panel_identity(self):
        from subscription_renewal import display_key_name,key_button_label
        self.assertEqual(display_key_name("user_alex_a1b2"),"alex_a1b2")
        self.assertEqual(display_key_name("legacy_user_alex"),"legacy_user_alex")
        self.assertEqual(key_button_label("user_alex_a1b2","2099-12-31"),"✅ alex_a1b2 · до 31.12.2099")
        self.assertEqual(key_button_label("user_alex_a1b2",""),"✅ alex_a1b2 · Бессрочно")
        self.assertIn("истёк 01.01.2000",key_button_label("user_alex_a1b2","2000-01-01"))
        self.assertTrue(key_button_label("user_alex_a1b2","2099-12-31",active=False).startswith("❌"))

    def test_expiry_display(self):
        now=datetime(2026,11,27,12,0,tzinfo=timezone.utc)
        self.assertEqual(expiry_presentation((now-timedelta(minutes=1)).isoformat(),now=now),
                         (False,"27.11.2026","Срок действия истёк"))
        self.assertEqual(expiry_presentation((now+timedelta(minutes=1)).isoformat(),now=now),
                         (True,"27.11.2026","Менее суток"))
