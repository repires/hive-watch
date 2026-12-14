"""Unit tests for authentication and security headers."""

from __future__ import annotations

import base64
import unittest

from app.config import Config
from app.security import SECURITY_HEADERS, check_request_auth


class TestSecurity(unittest.TestCase):
    def test_health_always_allowed(self) -> None:
        cfg = Config(require_cf_access=True, dashboard_basic_auth="admin:secret")
        ok, status, _, _ = check_request_auth({}, cfg, "/api/health")
        self.assertTrue(ok)
        self.assertEqual(status, 200)

    def test_cf_access_required(self) -> None:
        cfg = Config(require_cf_access=True, cf_access_allowed_emails=["alice@example.com"])

        ok, status, _, _ = check_request_auth({}, cfg, "/api/snapshot")
        self.assertFalse(ok)
        self.assertEqual(status, 401)

        ok, status, _, _ = check_request_auth(
            {
                "Cf-Access-Jwt-Assertion": "eyJ.fake.jwt",
                "Cf-Access-Authenticated-User-Email": "bob@example.com",
            },
            cfg,
            "/api/snapshot",
        )
        self.assertFalse(ok)
        self.assertEqual(status, 403)

        ok, status, _, _ = check_request_auth(
            {
                "Cf-Access-Jwt-Assertion": "eyJ.fake.jwt",
                "Cf-Access-Authenticated-User-Email": "Alice@Example.com",
            },
            cfg,
            "/api/snapshot",
        )
        self.assertTrue(ok)
        self.assertEqual(status, 200)

    def test_basic_auth(self) -> None:
        cfg = Config(dashboard_basic_auth="ops:s3cr3t")
        ok, status, _, extra = check_request_auth({}, cfg, "/")
        self.assertFalse(ok)
        self.assertEqual(status, 401)
        self.assertIn("WWW-Authenticate", extra)

        token = base64.b64encode(b"ops:s3cr3t").decode()
        ok, status, _, _ = check_request_auth({"Authorization": f"Basic {token}"}, cfg, "/")
        self.assertTrue(ok)
        self.assertEqual(status, 200)

    def test_bearer_token_bypass(self) -> None:
        cfg = Config(require_cf_access=True, dashboard_api_token="tok-123")
        ok, status, _, _ = check_request_auth({"Authorization": "Bearer tok-123"}, cfg, "/api/snapshot")
        self.assertTrue(ok)
        self.assertEqual(status, 200)

    def test_tunnel_auto_requires_cf_access(self) -> None:
        cfg = Config(require_cf_access=False, require_cf_access_on_tunnel=True)
        # Direct LAN request allowed
        ok, status, _, _ = check_request_auth({}, cfg, "/api/snapshot")
        self.assertTrue(ok)
        # Request arriving via Cloudflare Tunnel without Access headers is rejected
        ok, status, _, _ = check_request_auth({"Cf-Ray": "abc123-YVR"}, cfg, "/api/snapshot")
        self.assertFalse(ok)
        self.assertEqual(status, 401)

    def test_security_headers_present(self) -> None:
        self.assertIn("Content-Security-Policy", SECURITY_HEADERS)
        self.assertEqual(SECURITY_HEADERS["X-Frame-Options"], "DENY")
        self.assertEqual(SECURITY_HEADERS["X-Content-Type-Options"], "nosniff")


if __name__ == "__main__":
    unittest.main()
