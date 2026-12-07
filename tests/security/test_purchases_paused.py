"""
tests/security/test_purchases_paused.py
=======================================
Beta purchase pause (PURCHASES_ENABLED, off by default):
1. With the flag unset or off, /api/create-order refuses before auth or Razorpay are touched.
2. /pricing and / show no buy buttons and no direct UPI link, and say purchases are paused.
3. With PURCHASES_ENABLED=1 the buy buttons and UPI link come back.
4. Payment verification stays reachable while paused, so in-flight checkouts are still fulfilled.
"""
import os
os.environ["TESTING"] = "1"

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.config import purchases_enabled
from web.main import app


def _env_without_flag():
    env = dict(os.environ)
    env.pop("PURCHASES_ENABLED", None)
    return env


class TestPurchasesEnabledFlag(unittest.TestCase):
    def test_default_is_off(self):
        with patch.dict(os.environ, _env_without_flag(), clear=True), \
             patch("core.config._load_local_secrets", return_value={}):
            self.assertFalse(purchases_enabled())

    def test_explicit_values(self):
        for raw, expected in (("1", True), ("true", True), ("ON", True), ("0", False), ("false", False), ("", False)):
            with patch.dict(os.environ, {"PURCHASES_ENABLED": raw}):
                self.assertEqual(purchases_enabled(), expected, raw)


class TestPurchasesPausedRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_create_order_refused_when_paused(self):
        with patch.dict(os.environ, {"PURCHASES_ENABLED": "0"}), \
             patch("web.routers.auth_billing.create_razorpay_order") as create_order:
            resp = self.client.post("/api/create-order", json={"plan_id": "single_pass"})
        self.assertEqual(resp.status_code, 503)
        self.assertIn("paused", resp.json()["detail"].lower())
        create_order.assert_not_called()

    def test_pages_hide_purchase_options_when_paused(self):
        with patch.dict(os.environ, {"PURCHASES_ENABLED": "0"}):
            pricing = self.client.get("/pricing")
            home = self.client.get("/")
        self.assertEqual(pricing.status_code, 200)
        self.assertNotIn('onclick="openCheckout(', pricing.text)
        self.assertNotIn("razorpay.me/@moatnomics", pricing.text)
        self.assertIn("Purchases are paused during the beta.", pricing.text)
        self.assertEqual(home.status_code, 200)
        self.assertNotIn('onclick="openCheckout(', home.text)
        self.assertNotIn("razorpay.me/@moatnomics", home.text)

    def test_pages_show_purchase_options_when_enabled(self):
        with patch.dict(os.environ, {"PURCHASES_ENABLED": "1"}):
            pricing = self.client.get("/pricing")
        self.assertEqual(pricing.status_code, 200)
        self.assertEqual(pricing.text.count('onclick="openCheckout('), 6)
        self.assertIn("razorpay.me/@moatnomics", pricing.text)
        self.assertNotIn("Purchases are paused during the beta.", pricing.text)

    def test_verify_payment_still_reachable_when_paused(self):
        with patch.dict(os.environ, {"PURCHASES_ENABLED": "0"}):
            resp = self.client.post("/api/verify-payment", json={})
        # Rejected for missing fields, not for the pause.
        self.assertEqual(resp.status_code, 400)
        self.assertNotIn("paused", resp.text.lower())


if __name__ == "__main__":
    unittest.main()
