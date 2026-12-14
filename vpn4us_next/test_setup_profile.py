import copy
import unittest

from vpn4us_next.setup_profile import preview_setup, SetupError


def fixture():
    return {
        "mode": "new",
        "service": {
            "name": "Example VPN",
            "admin_origin": "https://admin.example.invalid",
            "subscription_origin": "https://sub.example.invalid",
            "environment": "live",
        },
        "telegram": {"admin_id": 123456},
        "payments": {"provider": "yookassa", "shop_id": "12345"},
        "tax": {"provider": "moy_nalog"},
        "infrastructure": {
            "panels": [{"instance_id": "central-1", "api_url": "https://panel.example.invalid/base"}],
            "routes": [
                {"route_id": "de", "panel_instance_id": "central-1", "inbound_id": 100,
                 "node_instance_id": "de-node-1"},
                {"route_id": "nl", "panel_instance_id": "central-1", "inbound_id": 102,
                 "node_instance_id": "nl-node-1"},
            ],
        },
        "tariffs": [
            {"tariff_id": "month", "name": "Month", "price_rub": "150.01",
             "duration_days": 30, "traffic_gb": 0, "ip_limit": 3},
        ],
        "backup": {"destination": "telegram_encrypted", "interval_hours": 24},
    }


class SetupProfileTests(unittest.TestCase):
    def setUp(self):
        self.raw = fixture()

    def check(self, code):
        with self.assertRaises(SetupError) as ctx:
            preview_setup(self.raw)
        self.assertEqual(str(ctx.exception), code)

    def test_new_central_profile(self):
        before = copy.deepcopy(self.raw)
        draft = preview_setup(self.raw)
        self.assertEqual(draft.status, "DRAFT_VALID")
        self.assertFalse(draft.activation_allowed)
        self.assertEqual(draft.tariffs[0].price_kopecks, 15001)
        self.assertEqual(len(draft.topology.placements), 2)
        self.assertIn("panel.central-1.api_token", draft.secret_slots)
        self.assertIn("tax.inn", draft.secret_slots)
        self.assertIn("tax.password", draft.secret_slots)
        self.assertIn("payment_webhook", draft.pending_checks)
        self.assertIn("backup_encryption_and_restore", draft.pending_checks)
        self.assertEqual(self.raw, before)
        self.assertEqual(draft, preview_setup(self.raw))

    def test_independent_panels_can_share_inbound_number(self):
        self.raw["infrastructure"] = {
            "panels": [
                {"instance_id": "de-1", "api_url": "https://de.example.invalid"},
                {"instance_id": "nl-1", "api_url": "https://nl.example.invalid"},
            ],
            "routes": [
                {"route_id": "de", "panel_instance_id": "de-1", "inbound_id": 1},
                {"route_id": "nl", "panel_instance_id": "nl-1", "inbound_id": 1},
            ],
        }
        draft = preview_setup(self.raw)
        self.assertEqual(len(draft.panels), 2)
        self.assertIn("panel.nl-1.api_token", draft.secret_slots)

    def test_mixed_architecture(self):
        self.raw["infrastructure"]["panels"].append(
            {"instance_id": "direct-1", "api_url": "https://direct.example.invalid"})
        self.raw["infrastructure"]["routes"].append(
            {"route_id": "direct", "panel_instance_id": "direct-1", "inbound_id": 1})
        self.assertEqual(len(preview_setup(self.raw).topology.placements), 3)

    def test_no_live_tax_in_test_environment(self):
        self.raw["service"]["environment"] = "test"
        self.check("TAX_REQUIRES_LIVE_PAYMENTS")
        self.raw["tax"]["provider"] = "disabled"
        draft = preview_setup(self.raw)
        self.assertEqual(draft.environment, "test")
        self.assertNotIn("tax.password", draft.secret_slots)

    def test_free_only_profile(self):
        self.raw["payments"] = {"provider": "disabled"}
        self.raw["tax"] = {"provider": "disabled"}
        self.raw["tariffs"][0]["price_rub"] = "0.00"
        draft = preview_setup(self.raw)
        self.assertNotIn("payments.yookassa_secret_key", draft.secret_slots)
        self.assertEqual(draft.tariffs[0].price_kopecks, 0)
        self.assertFalse(draft.activation_allowed)

    def test_paid_tariff_needs_payments(self):
        self.raw["payments"] = {"provider": "disabled"}
        self.raw["tax"] = {"provider": "disabled"}
        self.check("PAID_TARIFF_REQUIRES_PAYMENTS")

    def test_disabled_payment_rejects_shop(self):
        self.raw["payments"]["provider"] = "disabled"
        self.check("DISABLED_PAYMENT_CONFIGURATION")

    def test_tax_needs_payment_provider(self):
        self.raw["payments"] = {"provider": "disabled"}
        self.check("TAX_REQUIRES_LIVE_PAYMENTS")

    def test_wrong_shop_id(self):
        self.raw["payments"]["shop_id"] = "x"
        self.check("INVALID_SHOP_ID")

    def test_no_secret_fields_in_profile_or_diagnostics(self):
        self.raw["telegram"]["bot_token"] = "do-not-echo"
        with self.assertRaises(SetupError) as ctx:
            preview_setup(self.raw)
        self.assertEqual(str(ctx.exception), "UNKNOWN_FIELD")
        self.assertNotIn("do-not-echo", str(ctx.exception))

    def test_url_credentials_queries_http_and_paths_rejected(self):
        for value in ("http://example.invalid", "https://x:secret@example.invalid",
                      "https://example.invalid?q=secret", "https://example.invalid/#x",
                      "https://example.invalid/path", "https://example.invalid:99999",
                      "https://exa mple.invalid", "https://example.invalid\\@evil.invalid"):
            with self.subTest(value=value):
                self.raw["service"]["admin_origin"] = value
                self.check("INVALID_HTTPS_URL")

    def test_panel_custom_path_preserved(self):
        self.assertEqual(preview_setup(self.raw).panels[0].api_url,
                         "https://panel.example.invalid/base")

    def test_invalid_admin_id(self):
        for value in (0, True, "123", -1):
            with self.subTest(value=value):
                self.raw["telegram"]["admin_id"] = value
                self.check("INVALID_INTEGER")

    def test_duplicate_panels_rejected(self):
        self.raw["infrastructure"]["panels"].append(
            {"instance_id": "another", "api_url": "https://panel.example.invalid/base/"})
        self.check("DUPLICATE_PANEL")

    def test_unknown_panel_rejected(self):
        self.raw["infrastructure"]["routes"][0]["panel_instance_id"] = "other"
        self.check("UNKNOWN_PANEL")

    def test_duplicate_physical_route_rejected(self):
        self.raw["infrastructure"]["routes"][1]["inbound_id"] = 100
        self.check("AMBIGUOUS_TOPOLOGY")

    def test_panel_without_route_rejected(self):
        self.raw["infrastructure"]["panels"].append(
            {"instance_id": "unused", "api_url": "https://unused.example.invalid"})
        self.check("PANEL_WITHOUT_ROUTE")

    def test_bad_price_rejected(self):
        for value in (1.01, "-1", "1.001", "NaN", "1e3"):
            with self.subTest(value=value):
                self.raw["tariffs"][0]["price_rub"] = value
                self.check("INVALID_PRICE")

    def test_duplicate_tariff_rejected(self):
        self.raw["tariffs"].append(copy.deepcopy(self.raw["tariffs"][0]))
        self.check("DUPLICATE_TARIFF")

    def test_bad_limits(self):
        self.raw["tariffs"][0]["duration_days"] = 0
        self.check("INVALID_INTEGER")

    def test_backup_cannot_be_local_only(self):
        self.raw["backup"]["destination"] = "local"
        self.check("INVALID_CHOICE")

    def test_restore_cannot_activate_or_override_archived_settings(self):
        draft = preview_setup({"mode": "restore"})
        self.assertEqual(draft.status, "ARCHIVE_REQUIRED")
        self.assertEqual(draft.secret_slots, ("backup.decryption_key",))
        self.assertFalse(draft.activation_allowed)
        self.raw = {"mode": "restore", "service": {"name": "overwrite"}}
        self.check("UNKNOWN_FIELD")

    def test_missing_field_rejected(self):
        del self.raw["backup"]
        self.check("MISSING_FIELD")


if __name__ == "__main__":
    unittest.main()
