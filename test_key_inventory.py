import unittest

from key_inventory import classify, index_snapshot

A = "12345678-1234-1234-1234-123456789abc"
B = "87654321-1234-1234-1234-123456789abc"
KEY = ("user_test", A, "sub-a")


def row(**overrides):
    data = dict(id=22, server_id=1, xui_email=KEY[0], xui_client_uid=A,
                xui_subid=KEY[2], managed_by_vpn4us=0, is_active=1, end_date="")
    data.update(overrides)
    return data


class InventoryTests(unittest.TestCase):
    def test_historical_and_unlimited_marker(self):
        rows, _ = classify([row()], {1: {KEY: [92, 100]}})
        self.assertEqual(rows[0]["status"], "MATCH_HISTORICAL")
        self.assertTrue(rows[0]["unlimited_marker"])

    def test_owned(self):
        rows, _ = classify([row(managed_by_vpn4us=1)], {1: {KEY: [92]}})
        self.assertEqual(rows[0]["status"], "MATCH_MANAGED")

    def test_missing_and_unavailable_differ(self):
        self.assertEqual(classify([row()], {1: {}})[0][0]["status"],
                         "ABSENT_ON_CHECKED_PANELS")
        self.assertEqual(classify([row()], {})[0][0]["status"], "SERVER_UNVERIFIED")

    def test_same_email_wrong_uuid(self):
        rows, panels = classify([row()], {1: {(KEY[0], B, "other"): [92]}})
        self.assertEqual(rows[0]["status"], "IDENTITY_CONFLICT")
        self.assertEqual(panels, [])

    def test_cross_server_conflict(self):
        rows, _ = classify([row()], {1: {}, 2: {KEY: [92]}})
        self.assertEqual(rows[0]["status"], "IDENTITY_CONFLICT")

    def test_duplicate_db_identity(self):
        rows, _ = classify([row(), row(id=23)], {1: {KEY: [92]}})
        self.assertTrue(all(r["status"] == "IDENTITY_CONFLICT" for r in rows))

    def test_duplicate_same_inbound(self):
        rows, _ = classify([row()], {1: {KEY: [92, 92]}})
        self.assertEqual(rows[0]["status"], "IDENTITY_CONFLICT")

    def test_manual_clients_protected_and_test_prefix_review_only(self):
        _, panels = classify([], {1: {KEY: [92], ("family", B, "other"): [92]}})
        self.assertEqual({p["status"] for p in panels},
                         {"UNLINKED_USER_PREFIX_REVIEW", "UNLINKED_OTHER_PREFIX_PROTECT"})
        self.assertNotIn(KEY[0], str(panels))
        self.assertNotIn(A, str(panels))

    def test_partial_identity_collisions_and_field_namespaces(self):
        rows, panels = classify([row(), row(id=23, xui_email="different",
            xui_client_uid="", xui_subid="sub-a")], {1: {KEY:[92]}})
        self.assertEqual([r["status"] for r in rows],
                         ["IDENTITY_CONFLICT","IDENTITY_INCOMPLETE"])
        self.assertEqual(panels, [])
        # An email equal to another client's subId is not an identity match.
        rows, panels = classify([row()], {1: {("sub-a",B,"other"):[92]}})
        self.assertEqual(rows[0]["status"],"ABSENT_ON_CHECKED_PANELS")
        self.assertEqual(len(panels),1)

    def test_exact_match_plus_partial_remote_collision(self):
        for other in ((KEY[0],B,"other"),("different",A,"other"),
                      ("different",B,KEY[2])):
            rows, panels = classify([row()], {1:{KEY:[92],other:[100]}})
            self.assertEqual(rows[0]["status"],"IDENTITY_CONFLICT")
            self.assertEqual(panels,[])

    def test_identity_normalized_once_per_local_row(self):
        import uuid
        from unittest.mock import patch
        from key_inventory import identity
        records=[row(id=i,xui_email=f"user_{i}",xui_client_uid=str(uuid.UUID(int=i)),
                     xui_subid=f"sub-{i}") for i in range(1,501)]
        keys={identity(r["xui_email"],r["xui_client_uid"],r["xui_subid"]):[92]
              for r in records}
        with patch("key_inventory.identity",wraps=identity) as normalize:
            result,panels=classify(records,{1:keys})
        self.assertEqual(normalize.call_count,len(records))
        self.assertTrue(all(r["status"]=="MATCH_HISTORICAL" for r in result))
        self.assertFalse(panels)

    def test_invalid_snapshot(self):
        for snapshot in ([], [{"id": 92, "settings": "{}"}],
                         [{"id": 92, "settings": {"clients": [{"id": A}]}}]):
            with self.assertRaises(ValueError):
                index_snapshot(snapshot)

    def test_valid_snapshot(self):
        self.assertEqual(index_snapshot([{"id": 92, "settings": {"clients": [
            {"email": KEY[0], "id": A, "subId": KEY[2]}]}}]), {KEY: [92]})


if __name__ == "__main__":
    unittest.main()
