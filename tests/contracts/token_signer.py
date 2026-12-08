"""Signs real ES256 access tokens for tests, the way Supabase does, with a throwaway key.

install() puts the key's public half into the app's JWKS cache for the configured Supabase URL, so
core/auth/supabase_auth.py verifies these tokens with its production code path (Tier 1 signature
check) and never needs a test-mode shortcut. Anything not signed by an installed key is refused.
"""
import base64
import json
import time
import uuid

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


class TestSigningKey:
    __test__ = False  # not a test case, despite the name

    def __init__(self, kid: str = None):
        self.kid = kid or f"test-{uuid.uuid4().hex[:12]}"
        self._key = ec.generate_private_key(ec.SECP256R1())

    @property
    def jwk(self) -> dict:
        nums = self._key.public_key().public_numbers()
        return {"kty": "EC", "crv": "P-256", "alg": "ES256", "use": "sig", "kid": self.kid,
                "x": _b64(nums.x.to_bytes(32, "big")), "y": _b64(nums.y.to_bytes(32, "big"))}

    def install(self) -> "TestSigningKey":
        """Trust this key for the Supabase URL the app is configured with right now."""
        from core.auth import supabase_auth as sb
        sb._JWKS_CACHE["keys"] = [self.jwk]
        sb._JWKS_CACHE["fetched_at"] = time.time()
        sb._JWKS_CACHE["url"] = sb.get_supabase_auth_config()["url"]
        return self

    @staticmethod
    def uninstall() -> None:
        from core.auth import supabase_auth as sb
        sb._JWKS_CACHE.update({"keys": [], "fetched_at": 0.0, "url": ""})

    def sign(self, email, name=None, expires_in: int = 3600, extra_claims: dict = None,
             header_overrides: dict = None) -> str:
        """A token for `email`. expires_in may be negative; extra_claims may override or drop (None) any claim."""
        now = int(time.time())
        claims = {"sub": str(uuid.uuid5(uuid.NAMESPACE_URL, str(email))), "aud": "authenticated",
                  "role": "authenticated", "iat": now, "exp": now + expires_in}
        if email is not None:
            claims["email"] = email
        if name is not None:
            claims["user_metadata"] = {"full_name": name}
        for key, value in (extra_claims or {}).items():
            if value is None:
                claims.pop(key, None)
            else:
                claims[key] = value
        header = {"alg": "ES256", "typ": "JWT", "kid": self.kid, **(header_overrides or {})}
        signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
        r, s = decode_dss_signature(self._key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
        return f"{signing_input}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
