"""Contract tests for the shared 3x-ui credential and HTTP boundary."""
import unittest
from unittest.mock import patch, Mock

from cryptography.fernet import Fernet, InvalidToken
import requests

from panel_transport import normalize_api_token, configure_session, request_json
from xui_client import XUIClient as RootClient
from services.xui_client import XUIClient as ServiceClient


class PanelTransportTests(unittest.TestCase):
    def test_legacy_and_bearer_credentials_have_identical_headers(self):
        for client in (RootClient, ServiceClient):
            for value in ("synthetic-token", " Bearer synthetic-token "):
                with self.subTest(client=client, value=value):
                    obj = client("https://panel.invalid/", value)
                    try:
                        self.assertEqual(obj.api_token, "synthetic-token")
                        self.assertEqual(obj.session.headers["Authorization"], "Bearer synthetic-token")
                        self.assertTrue(obj.session.verify)
                    finally:
                        obj.session.close()

    def test_encrypted_credential_is_never_used_as_bearer(self):
        ciphertext = Fernet(Fernet.generate_key()).encrypt(b"synthetic-token").decode()
        with patch("encryption.decrypt", return_value="synthetic-token"):
            self.assertEqual(normalize_api_token(ciphertext), "synthetic-token")
        with patch("encryption.decrypt", side_effect=InvalidToken):
            for client in (RootClient, ServiceClient):
                with self.subTest(client=client):
                    with self.assertRaises(ValueError) as err:
                        client("https://panel.invalid", ciphertext)
                    self.assertNotIn(ciphertext, str(err.exception))
        with patch("encryption.decrypt", return_value=ciphertext):
            with self.assertRaises(ValueError):
                normalize_api_token(ciphertext)

    def test_no_token_legacy_root_and_required_service(self):
        obj = RootClient("https://panel.invalid")
        try:
            self.assertNotIn("Authorization", obj.session.headers)
        finally:
            obj.session.close()
        for value in (None, "", " ", "Bearer ", 42, "enc:broken", "bad\r\nheader"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ServiceClient("https://panel.invalid", value)

    def test_tls_setting_remains_local_to_session(self):
        with patch("requests.packages.urllib3.disable_warnings") as disable:
            for client in (RootClient, ServiceClient):
                obj = client("https://panel.invalid", "synthetic-token", verify_ssl=False)
                try:
                    self.assertFalse(obj.session.verify)
                finally:
                    obj.session.close()
            disable.assert_not_called()

    def test_write_never_retried_and_read_may_retry(self):
        session = Mock()
        session.request.side_effect = requests.Timeout
        self.assertIsNone(request_json(session, "POST", "https://panel.invalid", {}, timeout=1, attempts=4))
        self.assertEqual(session.request.call_count, 1)
        self.assertFalse(session.request.call_args.kwargs["allow_redirects"])
        session.reset_mock()
        response = Mock(status_code=200)
        response.json.return_value = {"success": True}
        session.request.side_effect = [requests.Timeout, response]
        self.assertEqual(request_json(session, "GET", "https://panel.invalid", None, timeout=1, attempts=2), {"success": True})
        self.assertEqual(session.request.call_count, 2)


    def test_snapshot_normalization_preserves_empty_vs_error(self):
        from panel_transport import inbound_snapshot, inbound_list
        items = [{"id": 92}]
        for response in (items, {"inbounds": items}, {"success": True, "obj": items},
                         {"success": True, "obj": {"inbounds": items}}):
            self.assertEqual(inbound_snapshot(response), items)
            self.assertEqual(inbound_list(response), items)
        self.assertEqual(inbound_snapshot({"success": True, "obj": []}, require_success=True), [])
        for response in (None, {}, {"success": False, "obj": items}, {"success": "true", "obj": items},
                         {"success": True, "obj": [None]}, {"success": True, "obj": {}}):
            self.assertIsNone(inbound_snapshot(response))
        self.assertIsNone(inbound_snapshot(items, require_success=True))

    def test_root_cache_is_detached_and_fresh_failure_invalidates(self):
        obj = RootClient("https://panel.invalid", "synthetic-token")
        self.addCleanup(obj.session.close)
        payload = {"success": True, "obj": [{"id": 92, "settings": {"clients": [{"email": "test"}]}}]}
        with patch.object(obj, "_request", side_effect=[payload, None, payload]) as request:
            first = obj.get_inbounds()
            first[0]["settings"]["clients"][0]["email"] = "changed"
            self.assertEqual(obj.get_inbounds()[0]["settings"]["clients"][0]["email"], "test")
            self.assertEqual(obj.get_client_by_email("test")["inbound_id"], 92)
            self.assertNotIn("inbound_id", obj.get_inbounds()[0]["settings"]["clients"][0])
            self.assertEqual(request.call_count, 1)
            self.assertEqual(obj.get_inbounds(use_cache=False), [])
            self.assertEqual(obj.get_inbounds()[0]["id"], 92)
            self.assertEqual(request.call_count, 3)

    def test_unconfirmed_write_invalidates_root_cache(self):
        obj = RootClient("https://panel.invalid", "synthetic-token")
        self.addCleanup(obj.session.close)
        with patch("xui_client.request_json", side_effect=[
                {"success": True, "obj": [{"id": 92}]}, None,
                {"success": True, "obj": [{"id": 93}]}]) as transport:
            self.assertEqual(obj.get_inbounds()[0]["id"], 92)
            self.assertIsNone(obj._request("POST", "/test", {}))
            self.assertEqual(obj.get_inbounds()[0]["id"], 93)
            self.assertEqual(transport.call_count, 3)

    def test_compatibility_client_remains_uncached(self):
        obj = ServiceClient("https://panel.invalid", "synthetic-token")
        self.addCleanup(obj.session.close)
        with patch.object(obj, "_request", side_effect=[
                {"success": True, "obj": [{"id": 92}]},
                {"success": True, "obj": {"inbounds": [{"id": 93}]}},
                {"success": False}]) as request:
            self.assertEqual(obj.get_inbounds(), [{"id": 92}])
            self.assertEqual(obj.get_inbounds(), [{"id": 93}])
            self.assertEqual(obj.get_inbounds(), [])
            self.assertEqual(request.call_count, 3)


    def test_compatibility_profile_uses_canonical_transport(self):
        obj = ServiceClient("https://panel.invalid", "synthetic-token")
        self.addCleanup(obj.session.close)
        self.assertIsInstance(obj, RootClient)
        self.assertEqual(obj.timeout, 12)
        self.assertEqual(obj.max_retries, 1)
        with patch("xui_client.request_json", return_value={"success": True, "obj": []}) as transport:
            obj.get_inbounds()
            obj.get_inbounds()
            self.assertEqual(transport.call_count, 2)
            self.assertEqual(transport.call_args.kwargs["timeout"], 12)
            self.assertEqual(transport.call_args.kwargs["attempts"], 1)

    def test_legacy_unverified_mutation_methods_removed(self):
        for cls in (RootClient, ServiceClient):
            for name in ("add_client", "add_client_to_all_inbounds", "attach_client_to_inbounds",
                         "update_client_expiry", "delete_client", "reset_client_traffic"):
                with self.subTest(cls=cls, method=name):
                    self.assertFalse(hasattr(cls, name))
