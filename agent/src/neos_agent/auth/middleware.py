"""Authentication middleware for Sanic.

Provides HMAC-signed session cookies and route protection.
Unauthenticated requests to protected routes receive a JSON 401 response.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from urllib.parse import urlsplit

# Routes that do NOT require authentication
PUBLIC_PREFIXES = (
    "/auth/",
    "/api/v1/health",
    "/api/v1/auth/",
    "/api/v1/skills",
    "/api/v1/auth/oauth/",
    "/api/v1/media/",
    "/api/v1/profiles/",
    "/api/v1/rooms/",
    "/api/v1/meet/.well-known/",
    "/api/v1/meet/a2a",
    "/api/v1/meet/internal/",
    "/api/v1/journey-device/touch",
    "/api/v1/journey-device/challenge",
    "/api/v1/journey-device/login",
    "/api/v1/journey-device/claim",
    "/mcp/",
)

PUBLIC_EXACT = frozenset({
    "/auth/challenge",
    "/auth/verify",
    "/auth/logout",
    "/mcp",
    "/",
})

PWA_STATIC_PATHS = frozenset({
    "/manifest.webmanifest",
    "/sw.js",
    "/pwa-icon.svg",
})


def is_public_route(path: str, method: str = "GET") -> bool:
    """Check if a request path is publicly accessible."""
    if method in {"GET", "HEAD"} and path in PWA_STATIC_PATHS:
        return True
    if method == "GET" and (path == "/api/v1/communities" or re.fullmatch(r"/api/v1/communities/[0-9a-fA-F-]{36}", path)):
        return True
    if method in {"GET", "POST"} and path == "/api/v1/engagement/unsubscribe":
        return True
    if method == "POST" and path in {"/api/v1/engagement/webhooks/resend", "/api/v1/engagement/webhooks/twilio"}:
        return True
    if method == "GET" and (path in {"/api/v1/node-admin/audit", "/api/v1/node-admin/roster"} or re.fullmatch(r"/api/v1/node-admin/audit/[0-9a-fA-F-]{36}", path)):
        return True
    if method == "GET" and (
        re.fullmatch(r"/api/v1/calendar/feed/[A-Za-z0-9_-]+\.ics", path)
        or re.fullmatch(r"/api/v1/calendar/ecosystems/[0-9a-fA-F-]{36}/join-events", path)
    ):
        return True
    if path in PUBLIC_EXACT:
        return True
    for prefix in PUBLIC_PREFIXES:
        if path.startswith(prefix):
            return True
    return False


def sign_session_id(session_id: str, secret: str) -> str:
    """Create HMAC-SHA256 signature for a session ID."""
    return hmac.new(
        secret.encode("utf-8"),
        session_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def make_session_cookie(session_id: str, secret: str) -> str:
    """Create a signed session cookie value: {session_id}:{hmac}."""
    sig = sign_session_id(session_id, secret)
    return f"{session_id}:{sig}"


def verify_session_cookie(cookie_value: str, secret: str) -> str | None:
    """Verify and extract session ID from a signed cookie.

    Returns:
        The session_id if valid, None if tampered or malformed.
    """
    if ":" not in cookie_value:
        return None
    session_id, sig = cookie_value.rsplit(":", 1)
    expected = sign_session_id(session_id, secret)
    if hmac.compare_digest(sig, expected):
        return session_id
    return None


_CSRF_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_CSRF_EXEMPT_PATHS = frozenset({
    "/api/v1/engagement/unsubscribe",
    "/api/v1/engagement/webhooks/resend",
    "/api/v1/engagement/webhooks/twilio",
})


def _normalize_origin(value: str | None) -> str | None:
    """Extract canonical scheme://authority from an Origin or Referer URL."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or raw.lower() == "null":
        return None
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    authority = host if port is None or default_port else f"{host}:{port}"
    return f"{scheme}://{authority}"


def allowed_csrf_origins(request, settings) -> set[str]:
    """Build the set of allowed same-origin and configured CORS/frontend origins for a request."""
    allowed: set[str] = set()
    candidates = [
        getattr(settings, "FRONTEND_URL", ""),
        getattr(settings, "ENGAGEMENT_PUBLIC_URL", ""),
        getattr(settings, "ENGAGEMENT_API_PUBLIC_URL", ""),
        *str(getattr(settings, "CORS_ORIGINS", "")).split(","),
    ]
    for candidate in candidates:
        if candidate and candidate.strip() != "*":
            norm = _normalize_origin(candidate)
            if norm:
                allowed.add(norm)
    req_scheme = getattr(request, "scheme", "http") or "http"
    req_host = request.headers.get("host") or getattr(request, "host", "")
    if req_host:
        same = _normalize_origin(f"{req_scheme}://{req_host}")
        if same:
            allowed.add(same)
    fwd_proto = (request.headers.get("x-forwarded-proto") or req_scheme).split(",")[0].strip()
    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if fwd_host:
        proxied = _normalize_origin(f"{fwd_proto}://{fwd_host}")
        if proxied:
            allowed.add(proxied)
    return allowed


def verify_csrf_request(request, settings) -> str | None:
    """Verify Origin / Sec-Fetch-Site on cookie-authenticated state-changing requests.

    Returns None when valid, or an error reason string when blocked (403).
    """
    if request.method in _CSRF_SAFE_METHODS:
        return None
    if request.path in _CSRF_EXEMPT_PATHS:
        return None
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer ") and auth_header[7:].strip():
        return None
    if not request.cookies.get("neos_session"):
        return None

    allowed = allowed_csrf_origins(request, settings)
    raw_origin = request.headers.get("origin")
    raw_referer = request.headers.get("referer")
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()

    if raw_origin is not None:
        normalized = _normalize_origin(raw_origin)
        if normalized is None or normalized not in allowed:
            return "Cross-site request blocked: untrusted Origin"
        return None

    if sec_fetch_site == "cross-site":
        return "Cross-site request blocked: Sec-Fetch-Site=cross-site"

    if raw_referer is not None:
        normalized_ref = _normalize_origin(raw_referer)
        if normalized_ref is None or normalized_ref not in allowed:
            return "Cross-site request blocked: untrusted Referer"

    return None
