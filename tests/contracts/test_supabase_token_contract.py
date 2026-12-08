"""Contract: a Supabase access token signs someone in only when Supabase really issued it.

Rule (OWASP ASVS 3.5.3, verify token signatures; RFC 7519 section 7.2): identity comes from a token
whose signature checks out against Supabase's published key, never from claims anyone can write.
Escape this guards against: with TESTING=1, supabase_auth.py and both /auth/callback routes accepted
the email in any unsigned token, and skipped the exp check; tests leaned on that shortcut.
Runs with TESTING unset and no network, so the Supabase /auth/v1/user fallback cannot rescue a token.
"""
import base64
import json
import time
import unittest

from tests.contracts.harness import ContractCase
from tests.contracts.token_signer import TestSigningKey

CALLBACKS = ("/auth/callback", "/admin/auth/callback")


def _unsigned(claims: dict) -> str:
    enc = lambda obj: base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'ES256', 'typ': 'JWT'})}.{enc(claims)}.sig"


class TestSupabaseTokenContract(ContractCase):
    def setUp(self):
        self.signer = TestSigningKey().install()
        self.addCleanup(TestSigningKey.uninstall)

    def _verify(self, token):
        from core.auth.supabase_auth import verify_supabase_access_token
        return verify_supabase_access_token(token)

    def test_signed_token_is_accepted(self):
        self.assertEqual(self._verify(self.signer.sign("rahul@example.com", name="Rahul Sharma")),
                         ("rahul@example.com", "Rahul Sharma"))

    def test_refused_tokens(self):
        other_key = TestSigningKey(kid=self.signer.kid)  # same kid, different private key
        good = self.signer.sign("rahul@example.com")
        head, body, _ = good.split(".")
        cases = {
            "unsigned": _unsigned({"email": "victim@example.com", "exp": int(time.time()) + 600}),
            "wrong key": other_key.sign("victim@example.com"),
            "tampered claims": f"{head}.{self.signer.sign('victim@example.com').split('.')[1]}.{good.split('.')[2]}",
            "expired": self.signer.sign("rahul@example.com", expires_in=-3600),
            "no exp": self.signer.sign("rahul@example.com", extra_claims={"exp": None}),
            "email only in user_metadata": self.signer.sign(
                None, extra_claims={"user_metadata": {"email": "victim@example.com"}}),
            "alg none": self.signer.sign("victim@example.com", header_overrides={"alg": "none"}),
            "garbage": "not-a-token",
        }
        for label, token in cases.items():
            with self.subTest(label):
                self.assertEqual(self._verify(token), (None, None))

    def test_callbacks_refuse_unsigned_tokens(self):
        forged = _unsigned({"email": "victim@example.com", "exp": int(time.time()) + 600,
                            "user_metadata": {"full_name": "Victim"}})
        for path in CALLBACKS:
            with self.subTest(path=path):
                response = self.client.get(f"{path}?access_token={forged}")
                self.assertNotIn("set-cookie", {k.lower() for k in response.headers.keys()},
                                 response.text[:200])
                self.assertNotIn("victim@example.com", response.text)

    def test_public_callback_accepts_signed_token(self):
        response = self.client.get(f"/auth/callback?access_token={self.signer.sign('rahul@example.com')}")
        self.assertEqual(response.status_code, 200, response.text[:200])
        self.assertIn("set-cookie", {k.lower() for k in response.headers.keys()})


if __name__ == "__main__":
    unittest.main()
