import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from vpn_issue_journal import DDL
from subscription_expiry_evidence import record
from vpn4us_next.legacy_inventory import audit_snapshot, SnapshotError


NOW = 1797200000000
FUTURE = "2027-01-01T00:00:00+00:00"


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "snapshot.db"
        self.sql("""
            CREATE TABLE subscriptions(id INTEGER PRIMARY KEY, telegram_id INTEGER, tariff_id INTEGER,
                server_id INTEGER, xui_email TEXT, xui_client_uid TEXT, xui_subid TEXT,
                sub_url TEXT, end_date TEXT, is_active INTEGER, managed_by_vpn4us INTEGER,
                traffic_used_gb REAL);
            CREATE TABLE users(telegram_id INTEGER PRIMARY KEY, is_blocked INTEGER);
            CREATE TABLE servers(id INTEGER PRIMARY KEY, is_active INTEGER, api_token TEXT);
            CREATE TABLE tariffs(id INTEGER PRIMARY KEY, traffic_gb REAL, ip_limit INTEGER);
            CREATE TABLE subscription_inbound_memberships(subscription_id INTEGER,server_id INTEGER,inbound_id INTEGER,
                PRIMARY KEY(subscription_id,server_id,inbound_id));
            CREATE TABLE payment_processing(subscription_id INTEGER, refund_state TEXT,
                payment_state TEXT, vpn_state TEXT, tax_state TEXT);
            INSERT INTO users VALUES(123,0);
            INSERT INTO servers VALUES(1,1,'synthetic-secret-api');
            INSERT INTO tariffs VALUES(1,0,3);
        """ + DDL)
        self.add_key(1)

    def sql(self, script):
        db = sqlite3.connect(self.path)
        try:
            db.executescript(script)
            db.commit()
        finally:
            db.close()

    def add_key(self, sid, end=FUTURE, active=1, managed=1):
        db = sqlite3.connect(self.path)
        try:
            db.execute("INSERT INTO subscriptions VALUES(?,123,1,1,?,?,?,?,?,?,?,0)",
                       (sid, f"secret-email-{sid}", f"secret-uuid-{sid}", f"secret-subid-{sid}",
                        f"https://example.invalid/s/secret-link-{sid}", end, active, managed))
            db.execute("INSERT INTO subscription_inbound_memberships VALUES(?,1,100)", (sid,))
            db.execute("""INSERT INTO vpn4us_issue_journal(telegram_id,server_id,email,tariff_id,
                state,subscription_id,client_uuid,subid) VALUES(123,1,?,1,'verified',?,?,?)""",
                       (f"secret-email-{sid}", sid, f"secret-uuid-{sid}", f"secret-subid-{sid}"))
            db.commit()
        finally:
            db.close()

    def audit(self):
        return audit_snapshot(self.path, now_ms=NOW)

    def item(self, sid=1):
        return next(x for x in self.audit().items if x.subscription_id == sid)

    def test_candidate_is_not_restore_authorization_and_no_secret_export(self):
        report = self.audit()
        self.assertEqual(report.mode, "OFFLINE_AUDIT")
        self.assertEqual(report.items[0].status, "LOCAL_CANDIDATE")
        self.assertEqual(report.items[0].inbound_ids, (100,))
        self.assertNotIn("secret", repr(report))
        self.assertNotIn("123", repr(report))
        self.assertEqual(report.counts, (("LOCAL_CANDIDATE", 1),))

    def test_audit_leaves_source_unchanged(self):
        before = hashlib.sha256(self.path.read_bytes()).digest()
        self.assertEqual(self.audit(), self.audit())
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), before)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["snapshot.db"])

    def test_expired_inactive_and_unmanaged_not_candidates(self):
        self.add_key(2, "2025-01-01T00:00:00+00:00")
        self.add_key(3, active=0)
        self.add_key(4, managed=0)
        self.assertEqual([x.status for x in self.audit().items],
                         ["LOCAL_CANDIDATE", "EXPIRED", "INACTIVE", "UNMANAGED"])

    def test_archive_not_reactivated(self):
        self.sql("CREATE TABLE expired_key_archives(subscription_id INTEGER,state TEXT);"
                 "INSERT INTO expired_key_archives VALUES(1,'archived');")
        self.assertEqual(self.item().status, "ARCHIVED")

    def test_unresolved_archive_is_held(self):
        self.sql("CREATE TABLE expired_key_archives(subscription_id INTEGER,state TEXT);"
                 "INSERT INTO expired_key_archives VALUES(1,'restoring');")
        self.assertIn("ARCHIVE_OPERATION_UNRESOLVED", self.item().issues)
        self.assertEqual(self.item().status, "REVIEW")

    def test_removal_not_reactivated(self):
        self.sql("CREATE TABLE admin_key_removals(subscription_id INTEGER);"
                 "INSERT INTO admin_key_removals VALUES(1);")
        self.assertEqual(self.item().status, "REMOVED_OR_REVIEW")

    def test_legacy_naive_expiry_held_without_evidence(self):
        self.sql("UPDATE subscriptions SET end_date='2027-01-01 03:00:00';")
        self.assertIn("EXPIRY_UNVERIFIED", self.item().issues)

    def test_verified_naive_expiry_accepted(self):
        from datetime import datetime
        end = "2027-01-01 03:00:00"
        self.sql(f"UPDATE subscriptions SET end_date='{end}';")
        db = sqlite3.connect(self.path)
        try:
            epoch = int(datetime.fromisoformat(FUTURE).timestamp() * 1000)
            record(db, 1, end, epoch, "synthetic")
            db.commit()
        finally:
            db.close()
        self.assertEqual(self.item().expiry_ms, epoch)
        self.assertEqual(self.item().status, "LOCAL_CANDIDATE")

    def test_duplicate_identity_holds_both_rows(self):
        self.add_key(2)
        self.sql("UPDATE subscriptions SET xui_client_uid='secret-uuid-1' WHERE id=2;")
        self.assertTrue(all("IDENTITY_COLLISION" in x.issues for x in self.audit().items))

    def test_wrong_journal_identity(self):
        self.sql("UPDATE vpn4us_issue_journal SET subid='different';")
        self.assertIn("ISSUANCE_UNVERIFIED", self.item().issues)

    def test_missing_and_cross_server_membership(self):
        self.sql("DELETE FROM subscription_inbound_memberships;")
        self.assertIn("MEMBERSHIP_UNVERIFIED", self.item().issues)
        self.sql("INSERT INTO subscription_inbound_memberships VALUES(1,2,100);")
        self.assertIn("MEMBERSHIP_UNVERIFIED", self.item().issues)

    def test_inactive_panel_and_blocked_owner(self):
        self.sql("UPDATE servers SET is_active=0; UPDATE users SET is_blocked=1;")
        self.assertEqual(self.item().status, "REVIEW")
        self.assertIn("SERVER_INACTIVE", self.item().issues)
        self.assertIn("OWNER_BLOCKED_OR_MISSING", self.item().issues)

    def test_finite_quota_requires_reconciliation_even_at_zero_usage(self):
        self.sql("UPDATE tariffs SET traffic_gb=20;")
        self.assertIn("FINITE_QUOTA_RECONCILIATION_REQUIRED", self.item().issues)
        self.assertEqual(self.item().status, "REVIEW")

    def test_individual_terms_override_tariff(self):
        self.sql("CREATE TABLE manual_subscription_terms(subscription_id INTEGER,traffic_gb REAL,ip_limit INTEGER);"
                 "INSERT INTO manual_subscription_terms VALUES(1,20,3);")
        self.assertIn("FINITE_QUOTA_RECONCILIATION_REQUIRED", self.item().issues)

    def test_refund_and_unfinished_payment_held(self):
        self.sql("INSERT INTO payment_processing VALUES(1,'full_done','paid','not_started','done');")
        self.assertIn("REFUND_RECONCILIATION_REQUIRED", self.item().issues)
        self.assertIn("PAYMENT_RECONCILIATION_REQUIRED", self.item().issues)

    def test_unresolved_renewal_held(self):
        self.sql("CREATE TABLE manual_renewal_attempts(subscription_id INTEGER,state TEXT);"
                 "INSERT INTO manual_renewal_attempts VALUES(1,'reserved');")
        self.assertIn("OPERATION_RECONCILIATION_REQUIRED", self.item().issues)

    def test_missing_schema_fails_closed(self):
        self.sql("DROP TABLE vpn4us_issue_journal;")
        with self.assertRaises(SnapshotError):
            self.audit()

    def test_sidecar_is_rejected(self):
        Path(str(self.path) + "-wal").touch()
        with self.assertRaises(SnapshotError):
            self.audit()

    def test_invalid_time_rejected(self):
        for value in (0, True, None, -1):
            with self.subTest(value=value), self.assertRaises(SnapshotError):
                audit_snapshot(self.path, now_ms=value)


if __name__ == "__main__":
    unittest.main()
