"""Compatibility renewal must not bypass the verified business operation."""
import unittest
from unittest.mock import patch
from test_renewal_checkout import load_functions
from types import SimpleNamespace
import logging


class LegacyRenewalTests(unittest.TestCase):
    def setUp(self):
        self.factory = object()
        self.path = "synthetic.db"
        self.fn = load_functions("utils/helpers.py", {"extend_subscription"}, dict(
            DB_PATH=self.path, XUIClient=self.factory, logging=logging))["extend_subscription"]

    def test_delegates_to_owned_subscription_renewal(self):
        with patch("subscription_renewal.renew_subscription", return_value="2099-01-01") as renew:
            self.assertEqual(self.fn(7, 30), {"success": True, "new_end_date": "2099-01-01"})
            renew.assert_called_once_with(self.path, 7, 30, None, self.factory)

    def test_no_success_when_verified_renewal_fails(self):
        with patch("subscription_renewal.renew_subscription", side_effect=ValueError("not confirmed")) as renew:
            self.assertFalse(self.fn(7, 30)["success"])
            renew.assert_called_once()
