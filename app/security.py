"""Security headers and defense-in-depth authentication for Hive Watch."""

from __future__ import annotations

import base64
import hmac
from typing import Mapping

from .config import Config

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}


def _header(headers: Mapping[str, str], key: str) -> str:
    key_lower = key.lower()
    for k, v in headers.items():
        if k.lower() == key_lower:
            return v.strip()
    return ""


def _check_basic_auth(auth_header: str, expected: str) -> bool:
    if not auth_header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
    except Exception:
        return False
    return hmac.compare_digest(decoded, expected)


def _check_bearer_auth(auth_header: str, expected: str) -> bool:
    if not auth_header.startswith("Bearer "):
        return False
    return hmac.compare_digest(auth_header[7:].strip(), expected)


def check_request_auth(
    headers: Mapping[str, str], config: Config, path: str
) -> tuple[bool, int, str, dict[str, str]]:
    """Validate request authentication.

    Returns (allowed, status_code, message, extra_headers).
    `/api/health` is always allowed so Docker / tunnel health checks succeed.
    """
    if path == "/api/health":
        return True, 200, "ok", {}

    auth_header = _header(headers, "Authorization")

    # Bearer API token bypass (for automated probes / scripts when explicitly configured)
    if config.dashboard_api_token and _check_bearer_auth(auth_header, config.dashboard_api_token):
        return True, 200, "ok", {}

    # 1. Cloudflare Access enforcement (always, or automatically on Cloudflare Tunnel requests)
    via_cf_tunnel = bool(_header(headers, "Cf-Ray") or _header(headers, "Cf-Connecting-IP"))
    if config.require_cf_access or (config.require_cf_access_on_tunnel and via_cf_tunnel):
        cf_jwt = _header(headers, "Cf-Access-Jwt-Assertion")
        cf_email = _header(headers, "Cf-Access-Authenticated-User-Email").lower()
        if not cf_jwt or not cf_email:
            return False, 401, "Cloudflare Access authentication required", {}
        if config.cf_access_allowed_emails and cf_email not in config.cf_access_allowed_emails:
            return False, 403, "User not authorized for this dashboard", {}

    # 2. Optional HTTP Basic Auth (defense-in-depth or LAN protection)
    if config.dashboard_basic_auth:
        if not _check_basic_auth(auth_header, config.dashboard_basic_auth):
            return (
                False,
                401,
                "Authentication required",
                {"WWW-Authenticate": 'Basic realm="Hive Watch", charset="UTF-8"'},
            )

    return True, 200, "ok", {}
