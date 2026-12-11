"""Offline regression: real ownership/journal/renewal DB, simulated 3X-UI."""
import os
import sqlite3
import unittest
from unittest.mock import patch
from datetime import datetime,timezone

import test_lifecycle_sync as fixtures
from dynamic_memberships import reconcile_locked, MembershipReview
from inbound_policy import dynamic_routes,select_for_server,InboundPolicyError
from subscription_renewal import renewal_lock,renew_subscription,DAY_MS
from lifecycle_sync import blocked,run_cycle


class DynamicTests(unittest.TestCase):
    def setUp(self):
        f=fixtures.SyncTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f=f
        self.path=f.path
        self.client=f.client
        self.ids=[4]  # 3 physically deleted; 4 still exists
        self.catalog={4:(True,False),5:(True,False),6:(True,True),7:(False,False)}
        self.fail=False
        self.lost=False
        self.writes=[]
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE subscriptions ADD COLUMN sub_url TEXT")
            db.execute("UPDATE subscriptions SET sub_url='https://sub.invalid/original'")
        f.api.get_inbounds.side_effect=lambda **kw:self.rows()
        f.api._request.side_effect=self.request

    def rows(self):
        return [dict(id=i,protocol="vless",tag="arbitrary",enable=enabled,
                     excludeFromSub=hidden,settings={"clients":
                      ([dict(self.client)] if i in self.ids else [])+
                      ([dict(self.f.other)] if i==4 else [])})
                for i,(enabled,hidden) in self.catalog.items()]

    def request(self,method,endpoint,data=None,**kw):
        if method=="GET":
            if endpoint.endswith("/status"):
                return {"success":True,"obj":{"panelVersion":"3.12.0"}}
            if endpoint.endswith("/inbounds/list"):
                return {"success":True,"obj":self.rows()}
            return {"success":True,"obj":{"client":dict(self.client),
                    "inboundIds":list(self.ids),"usedTraffic":self.f.used}}
        self.writes.append((endpoint,data,kw))
        if endpoint.endswith("/attach"):
            self.assertEqual(kw,{"retries":1})
            with sqlite3.connect(self.path) as db:
                self.assertTrue(blocked(db,1))
            if not self.fail:
                self.ids=sorted(set(self.ids)|set(data["inboundIds"]))
            if self.lost:
                raise TimeoutError("simulated lost response")
            return {"success":not self.fail}
        if endpoint.endswith("/bulkAdjust"):
            self.client["expiryTime"]+=data["addDays"]*DAY_MS
            self.client["enable"]=True
            return {"success":True,"obj":{"adjusted":1}}
        raise AssertionError("Unexpected write")

    def sync(self,renewing=False):
        with renewal_lock(self.path,1):
            return reconcile_locked(self.path,1,10,self.f.api,self.f.factory,fixtures.NOW,renewing=renewing)

    def tracked(self):
        with sqlite3.connect(self.path) as db:
            return [r[0] for r in db.execute("SELECT inbound_id FROM subscription_inbound_memberships ORDER BY inbound_id")]

    def test_dynamic_selector_and_no_visible_routes(self):
        self.assertEqual(dynamic_routes(self.rows()),[4,5])
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            self.assertEqual(select_for_server(self.path,2,self.rows()),[4,5])
            self.catalog[4]=(True,True)
            self.catalog[5]=(False,False)
            with self.assertRaises(InboundPolicyError):
                select_for_server(self.path,2,self.rows())

    def test_deleted_id_pruned_new_id_attached_preserving_identity(self):
        before=dict(self.client)
        personal=dict(self.f.other)
        self.assertEqual(self.sync(),(4,5))
        self.assertEqual(self.tracked(),[4,5])
        self.assertEqual(self.client,before)
        self.assertEqual(self.f.other,personal)
        self.assertEqual(len(self.writes),1)
        self.assertEqual(self.writes[0][1],{"inboundIds":[5]})
        self.assertEqual(self.sync(),(4,5))
        self.assertEqual(len(self.writes),1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT traffic_used_gb,sub_url FROM subscriptions").fetchone(),
                             (2.0,"https://sub.invalid/original"))
            self.assertFalse(blocked(db,1))

    def test_hidden_and_disabled_existing_memberships_retained(self):
        self.catalog[3]=(True,True)
        self.ids=[3,4]
        self.assertEqual(self.sync(),(3,4,5))
        self.catalog[3]=(False,False)
        self.assertEqual(self.sync(),(3,4,5))
        self.assertEqual(self.tracked(),[3,4,5])
        self.assertEqual(len(self.writes),1)

    def test_expired_key_not_attached_by_background_sync(self):
        expiry=fixtures.NOW-1000
        self.client.update(expiryTime=expiry,enable=False)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET end_date=?",
                       (datetime.fromtimestamp(expiry/1000,timezone.utc).isoformat(),))
        with self.assertRaises(MembershipReview):
            self.sync()
        self.assertFalse(self.writes)
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            result=renew_subscription(self.path,1,3,1,self.f.factory,clock=lambda:fixtures.NOW)
        self.assertGreaterEqual(int(result.timestamp()*1000),fixtures.NOW+3*DAY_MS)
        self.assertEqual(self.tracked(),[4,5])
        self.assertTrue(self.client["enable"])
        self.assertEqual([x[0].split("/")[-1] for x in self.writes],["attach","bulkAdjust"])

    def test_dynamic_checkout_preflight_read_only_with_route_changes(self):
        from subscription_renewal import checkout_preflight
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                ALTER TABLE tariffs ADD COLUMN duration_days INTEGER DEFAULT 30;
                ALTER TABLE tariffs ADD COLUMN price_rub REAL DEFAULT 120;
                ALTER TABLE tariffs ADD COLUMN is_active INTEGER DEFAULT 1;
            """)
        before=dict(self.client)
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            args=(self.path,1,10,1,120)
            kwargs=dict(api_factory=self.f.factory,clock=lambda:fixtures.NOW)
            self.assertEqual(checkout_preflight(*args,**kwargs),(10,1,"Paid",30,5.0,3))
            self.assertEqual(self.tracked(),[3,4])
            with self.assertRaises(ValueError):
                checkout_preflight(self.path,1,11,1,120,**kwargs)
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE tariffs SET traffic_gb=1 WHERE id=1")
            with self.assertRaises(ValueError):
                checkout_preflight(*args,**kwargs)
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE tariffs SET traffic_gb=5 WHERE id=1")
            self.catalog[4]=(True,True)
            self.catalog[5]=(False,False)
            with self.assertRaises(ValueError):
                checkout_preflight(*args,**kwargs)
        self.assertFalse(self.writes)
        self.assertEqual(self.client,before)
        self.assertEqual(self.tracked(),[3,4])

    def test_paid_active_renewal_after_route_removal(self):
        before=dict(self.client)
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            result=renew_subscription(self.path,1,3,1,self.f.factory,clock=lambda:fixtures.NOW)
        self.assertEqual(int(result.timestamp()*1000),fixtures.END+3*DAY_MS)
        self.assertEqual(self.tracked(),[4,5])
        self.assertEqual({k:v for k,v in self.client.items() if k!="expiryTime"},
                         {k:v for k,v in before.items() if k!="expiryTime"})

    def test_targeted_refresh_only_selected_route_and_no_other_repairs(self):
        self.catalog[8]=(True,False)
        before=dict(self.client)
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1",
                                   "VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}),patch("lifecycle_sync.time.time_ns",return_value=fixtures.NOW*1000000):
            report=run_cycle(self.path,self.f.factory,membership_target=(2,5))
            self.assertEqual(report,dict(status="OK",added=1,already=0,skipped=0,review=0))
            again=run_cycle(self.path,self.f.factory,membership_target=(2,5))
            self.assertEqual(again["already"],1)
            self.assertEqual(again["added"],0)
            self.assertEqual(run_cycle(self.path,self.f.factory,membership_target=(2,6))["status"],"NOT_VISIBLE")
        self.assertEqual(self.tracked(),[4,5])
        self.assertEqual(self.client,before)
        self.assertEqual([x[1] for x in self.writes],[{"inboundIds":[5]}])

    def test_targeted_refresh_disabled_or_busy_does_not_write(self):
        import fcntl
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            with self.path.with_name(".lifecycle-sync.lock").open("a") as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                self.assertEqual(run_cycle(self.path,self.f.factory,membership_target=(2,5))["status"],"BUSY")
            with sqlite3.connect(self.path) as db:
                db.execute("INSERT INTO settings VALUES('lifecycle_sync_enabled','false')")
            self.assertEqual(run_cycle(self.path,self.f.factory,membership_target=(2,5))["status"],"DISABLED")
        self.assertFalse(self.writes)

    def test_scheduler_attaches_without_enabling_other_repairs(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE settings SET value='false' WHERE key='lifecycle_repair_enabled'")
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1",
                                   "VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"0"}),patch("lifecycle_sync.time.time_ns",return_value=fixtures.NOW*1000000):
            report=run_cycle(self.path,self.f.factory,repair_cycle=False)
            self.assertTrue(report["membership_repair_enabled"])
            self.assertFalse(report["repair_enabled"])
            self.assertEqual(report["membership_synced"],1)
            again=run_cycle(self.path,self.f.factory,repair_cycle=False)
        self.assertEqual(again["membership_synced"],0)
        self.assertEqual(self.tracked(),[4,5])
        self.assertEqual([x[0].split("/")[-1] for x in self.writes],["attach"])

    def test_manual_scan_and_disabled_dynamic_never_attach(self):
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1",
                                   "VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"0"}),patch("lifecycle_sync.time.time_ns",return_value=fixtures.NOW*1000000):
            report=run_cycle(self.path,self.f.factory,manual=True)
            self.assertFalse(report["membership_repair_enabled"])
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"0",
                                   "VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"0"}):
            self.assertFalse(run_cycle(self.path,self.f.factory)["membership_repair_enabled"])
        self.assertFalse(self.writes)

    def test_disabled_scheduler_never_attaches(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('lifecycle_sync_enabled','false')")
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            self.assertEqual(run_cycle(self.path,self.f.factory)["status"],"DISABLED")
        self.assertFalse(self.writes)

    def test_traffic_only_historical_proof_without_complete_memberships_does_not_attach(self):
        from historical_key_attestation import ensure_schema,candidate,identity_digest
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            db.execute("DELETE FROM vpn4us_issue_journal")
            ensure_schema(db)
            key,ids=candidate(db,1,10)
            db.execute("INSERT INTO historical_traffic_attestations(subscription_id,identity_digest,confirmed_end,confirmed_expiry_ms) VALUES(?,?,?,?)",
                       (1,identity_digest(db,key,ids),key["end_date"],self.client["expiryTime"]))
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1",
                                   "VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"0"}),patch("lifecycle_sync.time.time_ns",return_value=fixtures.NOW*1000000):
            report=run_cycle(self.path,self.f.factory)
        self.assertTrue(report["membership_repair_enabled"])
        self.assertEqual(report["membership_synced"],0)
        self.assertFalse(self.writes)

    def shared_options_setup(self):
        self.catalog[3]=(True,True)
        self.ids=[3,4]
        self.client.update(flow="xtls-rprx-vision",security="",tgId=0,comment="",group="",reset=0,limitHwid=0,
                           auth="legacy-auth",password="legacy-password")
        original=self.rows
        def rows():
            return [dict(row,disableFlow=False,streamSettings={"network":"tcp","security":"reality"}) for row in original()]
        self.rows=rows
        original_request=self.request
        def request(method,endpoint,data=None,**kw):
            result=original_request(method,endpoint,data,**kw)
            if method=="GET" and "/clients/get/" in endpoint:
                result["obj"].update(externalLinks=[],tunnelAllowedIPs={})
            return result
        self.f.api._request.side_effect=request
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE vpn4us_issue_journal ADD COLUMN issue_code TEXT")
            db.execute("UPDATE vpn4us_issue_journal SET issue_code='adopted_yadrenovpn'")

    def test_adopted_attach_preserves_options_and_registry(self):
        from admin_key_removal import target
        self.shared_options_setup()
        before=dict(self.client)
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            self.assertEqual(self.sync(),(3,4,5))
        self.assertEqual(self.client,before)
        self.assertEqual(len(self.writes),1)
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(target(db,1,10)[1],(3,4,5))
            self.assertEqual(tuple(db.execute("SELECT issue_code FROM vpn4us_issue_journal").fetchone()),("adopted_yadrenovpn",))

    def group_only_setup(self):
        self.shared_options_setup()
        self.client.update(group="Historical",auth="",password="")
        original=self.rows
        def rows():
            result=original()
            for row in result:
                if row["id"] in (3,4):
                    for client in row["settings"]["clients"]:
                        if client["email"]==self.client["email"]:
                            client.pop("group",None)
            return result
        self.rows=rows

    def test_global_group_only_attaches_without_rewriting_old_routes(self):
        from admin_key_removal import target
        self.group_only_setup()
        before=dict(self.client)
        old={r["id"]:r["settings"] for r in self.rows() if r["id"] in (3,4)}
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            self.assertEqual(self.sync(),(3,4,5))
            self.assertEqual(self.sync(),(3,4,5))
        self.assertEqual(self.client,before)
        self.assertEqual({r["id"]:r["settings"] for r in self.rows() if r["id"] in (3,4)},old)
        self.assertEqual(len(self.writes),1)
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(target(db,1,10)[1],(3,4,5))

    def test_group_only_exception_does_not_allow_explicit_group_or_credential_conflicts(self):
        self.group_only_setup()
        original=self.rows
        for field,value in (("group","Other"),("auth","different"),("password","different")):
            with self.subTest(field=field):
                def rows():
                    result=original()
                    for row in result:
                        if row["id"]==3:
                            row["settings"]["clients"][0][field]=value
                    return result
                self.rows=rows
                with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
                    with self.assertRaises(MembershipReview):
                        self.sync()
                self.assertFalse(self.writes)

    def test_group_only_exception_still_rejects_changes_to_old_records(self):
        self.group_only_setup()
        original=self.rows
        def rows():
            result=original()
            if 5 in self.ids:
                for row in result:
                    if row["id"]==3:
                        row["settings"]["clients"][0]["group"]="Historical"
            return result
        self.rows=rows
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            with self.assertRaises(MembershipReview):
                self.sync()
        self.assertEqual(len(self.writes),1)
        self.assertEqual(self.tracked(),[3,4])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM lifecycle_sync_edits WHERE operation='membership'").fetchone(),("review",))

    def test_restricted_attach_blocks_incompatible_flow_and_renewal(self):
        self.shared_options_setup()
        original=self.rows
        self.rows=lambda:[dict(row,disableFlow=True) if row["id"]==5 else row for row in original()]
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            with self.assertRaises(ValueError):
                self.sync()
            with self.assertRaises(ValueError):
                self.sync(renewing=True)
        self.assertFalse(self.writes)

    def test_ambiguous_failed_attach_blocks_retries(self):
        self.fail=True
        with self.assertRaises(MembershipReview):
            self.sync()
        self.assertEqual(self.tracked(),[3,4])
        with sqlite3.connect(self.path) as db:
            self.assertTrue(blocked(db,1))
        with self.assertRaises(MembershipReview):
            self.sync()
        self.assertEqual(len(self.writes),1)

    def test_lost_ack_verified_by_read_after_write(self):
        self.lost=True
        self.assertEqual(self.sync(),(4,5))
        self.assertEqual(len(self.writes),1)

    def test_unavailable_catalog_and_unrecognized_hidden_route_are_protected(self):
        self.catalog[4]=(False,False)
        self.catalog[5]=(True,True)
        with self.assertRaises(MembershipReview):
            self.sync()
        self.catalog[5]=(True,False)
        self.ids=[4,6]
        with self.assertRaises(MembershipReview):
            self.sync()
        self.assertFalse(self.writes)

    def test_blocked_owner_or_removed_key_never_written(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=10")
        with self.assertRaises(MembershipReview):
            self.sync()
        self.assertFalse(self.writes)


    def test_last_original_inbound_deleted_renewal_uses_surviving_global_client(self):
        self.ids=[]
        del self.catalog[4]
        before=dict(self.client)
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            result=renew_subscription(self.path,1,3,1,self.f.factory,clock=lambda:fixtures.NOW)
        self.assertEqual(int(result.timestamp()*1000),fixtures.END+3*DAY_MS)
        self.assertEqual(self.tracked(),[5])
        self.assertEqual(self.ids,[5])
        self.assertEqual(self.client["id"],before["id"])
        self.assertEqual(self.client["subId"],before["subId"])
        self.assertEqual([x[0].split("/")[-1] for x in self.writes],["attach","bulkAdjust"])

    def test_scheduler_reattaches_orphan_instead_of_creating_client(self):
        self.ids=[]
        del self.catalog[4]
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1",
                                   "VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}),patch("lifecycle_sync.time.time_ns",return_value=fixtures.NOW*1000000):
            report=run_cycle(self.path,self.f.factory,repair_cycle=True)
        self.assertEqual(self.tracked(),[5])
        self.assertEqual(self.ids,[5])
        self.assertEqual([x[0].split("/")[-1] for x in self.writes],["attach"])
        self.assertEqual(report["counts"].get("MATCH"),1)


    def test_unadopted_historical_proof_cannot_authorize_write(self):
        from historical_key_attestation import ensure_schema,candidate,identity_digest,confirmed_target
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            db.execute("DELETE FROM vpn4us_issue_journal")
            ensure_schema(db)
            key,ids=candidate(db,1,10)
            db.execute("INSERT INTO historical_key_attestations(subscription_id,identity_digest,confirmed_end,confirmed_expiry_ms) VALUES(?,?,?,?)",
                       (1,identity_digest(db,key,ids),key["end_date"],self.client["expiryTime"]))
        with self.assertRaises(ValueError):
            self.sync()
        self.assertFalse(self.writes)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vpn4us_issue_journal").fetchone()[0],0)

    def test_unconfirmed_imported_identity_not_adopted(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM vpn4us_issue_journal")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertFalse(self.writes)

    def test_paid_renewal_no_routes_defers_before_any_write(self):
        from inbound_policy import RenewalDeferred
        self.catalog={4:(True,True)}
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            with self.assertRaises(RenewalDeferred):
                renew_subscription(self.path,1,3,1,self.f.factory,clock=lambda:fixtures.NOW)
        self.assertFalse(self.writes)
        self.assertEqual(self.tracked(),[3,4])
        with sqlite3.connect(self.path) as db:
            self.assertFalse(blocked(db,1))

    def test_verified_empty_catalog_defers_unattached_renewal(self):
        from inbound_policy import RenewalDeferred
        self.catalog={}
        self.ids=[]
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            with self.assertRaises(RenewalDeferred):
                renew_subscription(self.path,1,3,1,self.f.factory,clock=lambda:fixtures.NOW)
        self.assertFalse(self.writes)


    def test_isolated_test_default_activation_and_production_rollback(self):
        from inbound_policy import dynamic_enabled
        from pathlib import Path
        with patch.dict(os.environ,{},clear=True):
            with patch("runtime_config.DATA_DIR",Path("/var/lib/vpn4us-test/data")):
                self.assertFalse(dynamic_enabled())
                with patch.dict(os.environ,{"VPN4US_PAYMENT_MODE":"test"}):
                    self.assertTrue(dynamic_enabled())
                    with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"0"}):
                        self.assertFalse(dynamic_enabled())
            with patch("runtime_config.DATA_DIR",Path("/var/lib/vpn4us/data")):
                with patch.dict(os.environ,{"VPN4US_PAYMENT_MODE":"test"}):
                    self.assertFalse(dynamic_enabled())


    def _insert_legacy(self,server_id=None,managed=0,duplicate=False):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions(id,telegram_id,server_id,xui_email,xui_client_uid,xui_subid,end_date,tariff_id,is_active,auto_renew,managed_by_vpn4us,traffic_used_gb,sub_url) VALUES(2,11,?,?,?,?,?,1,1,0,?,0,?)",
                       (server_id,"user_test" if duplicate else "old_unassigned",
                        fixtures.UID if duplicate else "12345678-4321-4234-8234-123456789abc",
                        "sub" if duplicate else "old-sub",self.f.end,managed,"https://sub.invalid/old"))

    def _dynamic_cycle(self):
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1",
                                   "VPN4US_LIFECYCLE_REPAIR_ACTIVATED":"1"}),patch("lifecycle_sync.time.time_ns",return_value=fixtures.NOW*1000000):
            return run_cycle(self.path,self.f.factory,repair_cycle=True)

    def test_unassigned_legacy_does_not_block_membership_repair(self):
        self._insert_legacy()
        report=self._dynamic_cycle()
        self.assertEqual(report["status"],"OK")
        self.assertTrue(report["repair_enabled"])
        self.assertTrue(report["membership_repair_enabled"])
        self.assertEqual(report["unconfigured_server_ids"],[])
        self.assertNotIn("SERVER_UNVERIFIED",report["counts"])
        self.assertEqual(self.tracked(),[4,5])
        self.assertEqual([x[0].split("/")[-1] for x in self.writes],["attach"])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT server_id,managed_by_vpn4us FROM subscriptions WHERE id=2").fetchone(),(None,0))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscription_inbound_memberships WHERE subscription_id=2").fetchone()[0],0)

    def test_unassigned_legacy_duplicate_still_blocks_key(self):
        self._insert_legacy(duplicate=True)
        report=self._dynamic_cycle()
        self.assertTrue(report["membership_repair_enabled"])
        self.assertEqual(report["counts"].get("IDENTITY_CONFLICT"),1)
        self.assertFalse(self.writes)

    def test_managed_unassigned_or_removed_server_blocks_membership_repair(self):
        self._insert_legacy(managed=1)
        self.assertFalse(self._dynamic_cycle()["membership_repair_enabled"])
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE subscriptions SET server_id=99,managed_by_vpn4us=1 WHERE id=2")
        self.assertFalse(self._dynamic_cycle()["membership_repair_enabled"])
        self.assertFalse(self.writes)

    def test_unavailable_configured_panel_still_blocks_membership_repair(self):
        self._insert_legacy()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO servers VALUES(3,'https://other.invalid','fake',0)")
        self.assertFalse(self._dynamic_cycle()["membership_repair_enabled"])
        self.assertFalse(self.writes)
