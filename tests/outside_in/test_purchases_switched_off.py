"""While the purchases switch is off (core/billing/switch.py), the site sells nothing.

Covers the gaps listed in the hide-purchases brief: no price, plan, payment pop-up or buy/subscribe/top-up
prompt on any public page (L3, L10); the order endpoint refuses new orders (L1); archived pages redirect and
leave the sitemap (L2, L6); running out of credits leads to the contact form (L4, L5, L8); Morning Discovery
is open (L7). The archived parts themselves are still tested with the switch on by the billing tests.
"""
import os
os.environ["TESTING"] = "1"

import re
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from web.main import app

# Visible words that would tell a visitor we sell credits.
FORBIDDEN_TEXT = re.compile(
    r"₹\s?(299|699|1,799|999)(\.00)?(?!\d|[.,]\d)|Research Credits\s*&\s*Subscriptions|Pro Desk|Single Research Pass|"
    r"Analyst 3-Pack|Portfolio 10-Pack|\bSubscribe\b|\bTop[- ]?up\b|\bPurchase\b|\bBuy Research Credits\b|"
    r"Pricing\s*&\s*Credit Packs|Plans\s*&\s*Pricing|Razorpay|UPI/Card|payment (reconciliation|dispute)|Payment ID",
    re.I,
)
# Words about email newsletters are not about buying, so "Subscribe" there is fine.
NEWSLETTER_CONTEXT = re.compile(r"(e-?mail|newsletter|wrap|nav update|digest|unsubscribe)", re.I)

# Routes that are not public pages or need data that the empty test database cannot give.
SKIP_PREFIXES = ("/api", "/admin", "/auth", "/health", "/m/", "/docs", "/redoc", "/openapi", "/static",
                 "/v1", "/webhooks", "/robots", "/sitemap", "/llms", "/favicon", "/manifest", "/ws")


def _public_page_paths():
    paths = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or "GET" not in route.methods:
            continue
        if "{" in route.path or route.path.startswith(SKIP_PREFIXES):
            continue
        paths.append(route.path)
    return sorted(set(paths))


def _visible_offences(html: str):
    soup = BeautifulSoup(html, "html.parser")
    offences = []
    for script in soup.find_all("script", src=True):
        if "razorpay" in script["src"].lower():
            offences.append(f"script {script['src']}")
    for link in soup.find_all("a", href=True):
        if link["href"].split("?")[0] in ("/pricing", "/refund-policy", "/shipping-policy"):
            offences.append(f"link {link['href']}")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for line in soup.get_text("\n").splitlines():
        line = line.strip()
        match = FORBIDDEN_TEXT.search(line)
        if match and not (match.group(0).lower() == "subscribe" and NEWSLETTER_CONTEXT.search(line)):
            offences.append(line[:160])
    return offences


@patch.dict(os.environ, {"PURCHASES_ENABLED": "0"})
class TestPurchasesSwitchedOff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app, base_url="http://localhost", follow_redirects=False)

    def test_switch_defaults_off(self):
        from core.billing.switch import purchases_enabled
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PURCHASES_ENABLED", None)
            self.assertFalse(purchases_enabled())

    def test_no_public_page_sells_anything(self):  # L3, L10
        paths = _public_page_paths()
        self.assertGreater(len(paths), 15, paths)
        checked = 0
        for path in paths:
            response = self.client.get(path)
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                continue
            checked += 1
            with self.subTest(path=path):
                self.assertEqual(_visible_offences(response.text), [])
        self.assertGreater(checked, 15)

    def test_every_template_wraps_prices_in_the_switch(self):  # L10: templates nobody remembered
        from pathlib import Path
        price = re.compile(r"₹\s?(299|699|1,799)\b|Pro Desk|Subscribe to Pro")
        root = Path(__file__).resolve().parents[2] / "web" / "templates"
        for template in root.rglob("*.html"):
            text = template.read_text(encoding="utf-8")
            if template.name in ("pricing.html", "admin.html") or not price.search(text):
                continue
            with self.subTest(template=template.name):
                self.assertIn("purchases_enabled()", text)

    def test_order_endpoint_refuses(self):  # L1
        response = self.client.post("/api/create-order", json={"plan_id": "single_pass", "amount": 29900},
                                    headers={"origin": "http://localhost"})
        self.assertEqual(response.status_code, 410, response.text)
        self.assertEqual(self.client.get("/api/billing/currencies").status_code, 410)

    def test_archived_pages_redirect_and_leave_sitemap(self):  # L2, L6
        self.assertEqual(self.client.get("/pricing").headers.get("location"), "/")
        for path in ("/refund-policy", "/shipping-policy"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers.get("location"), "/terms")
        sitemap = self.client.get("/sitemap.xml").text
        for path in ("/pricing<", "/refund-policy<", "/shipping-policy<"):
            self.assertNotIn(path, sitemap)

    def test_terms_describe_free_credits(self):  # L6
        text = self.client.get("/terms").text
        self.assertIn("free usage allowance", text)
        self.assertIn("/contact?category=credits", text)
        self.assertNotIn("Razorpay", self.client.get("/privacy").text)

    def test_out_of_credits_message_points_to_contact(self):  # L4
        import core.db.users as users
        from pathlib import Path
        source = Path(users.__file__).read_text(encoding="utf-8")
        self.assertIn("Ask for more credits from the contact page.", source)
        from core.billing.switch import CREDITS_REQUEST_URL
        self.assertEqual(CREDITS_REQUEST_URL, "/contact?category=credits")

    def test_credit_pop_up_and_fund_page_lead_to_contact(self):  # L5
        home = self.client.get("/").text
        self.assertIn('id="preflightRequestCreditsBtn"', home)
        self.assertIn('href="/contact?category=credits"', home)
        self.assertIn('data-purchases="off"', home)
        from pathlib import Path
        fund = (Path(__file__).resolve().parents[2] / "web/templates/fund_dossier.html").read_text(encoding="utf-8")
        self.assertIn('window.location.href = "/contact?category=credits"', fund)

    def test_contact_preselects_credit_request(self):  # L8
        html = self.client.get("/contact?category=credits").text
        soup = BeautifulSoup(html, "html.parser")
        selected = soup.select_one("#contactCategory option[selected]")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["value"], "credits")
        self.assertIsNone(soup.select_one('#contactCategory option[value="billing"]'))
        fallback = BeautifulSoup(self.client.get("/contact?category=<script>").text, "html.parser")
        self.assertEqual(fallback.select_one("#contactCategory option[selected]")["value"], "general")

    def test_discovery_is_open_to_everyone(self):  # L7
        from web.common import _can_access_today_discovery
        self.assertTrue(_can_access_today_discovery(None, None))


class TestPurchasesSwitchedOn(unittest.TestCase):
    """The same switch brings the archived parts back."""

    @patch.dict(os.environ, {"PURCHASES_ENABLED": "1"})
    def test_archived_parts_return(self):
        client = TestClient(app, base_url="http://localhost", follow_redirects=False)
        self.assertEqual(client.get("/pricing").status_code, 200)
        self.assertEqual(client.get("/refund-policy").status_code, 200)
        home = client.get("/").text
        self.assertIn("checkout.razorpay.com", home)
        self.assertIn("Research Credits &amp; Subscriptions", home)
        self.assertIn("/pricing</loc>", client.get("/sitemap.xml").text)
        self.assertIn("Razorpay", client.get("/privacy").text)


if __name__ == "__main__":
    unittest.main()
