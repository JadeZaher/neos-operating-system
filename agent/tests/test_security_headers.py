"""Tests for NEOS backend API HTTP security headers middleware."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from sanic import Sanic

from neos_agent.config import Settings
from neos_agent.main import create_app


def _make_settings() -> Settings:
    defaults = {
        "DATABASE_URL": "sqlite+aiosqlite://",
        "ANTHROPIC_API_KEY": "sk-test-key",
        "NEOS_CORE_PATH": "../neos-core",
        "LOG_LEVEL": "info",
        "CORS_ORIGINS": "*",
    }
    with patch.dict(os.environ, defaults, clear=False):
        return Settings(**defaults)


@pytest.mark.asyncio
async def test_api_security_headers_http_https_and_error_responses():
    prev_test_mode = Sanic.test_mode
    prev_registry = dict(Sanic._app_registry)
    Sanic.test_mode = True
    try:
        app = create_app(settings=_make_settings())

        # Plain HTTP: 4 baseline security headers set, HSTS omitted
        _, http_resp = await app.asgi_client.get("/api/v1/health")
        assert http_resp.status_code == 200
        assert http_resp.headers.get("x-content-type-options") == "nosniff"
        assert http_resp.headers.get("x-frame-options") == "DENY"
        assert http_resp.headers.get("content-security-policy") == "frame-ancestors 'none'"
        assert http_resp.headers.get("referrer-policy") == "no-referrer"
        assert "strict-transport-security" not in http_resp.headers

        # Proxied HTTPS (multi-hop X-Forwarded-Proto): emits HSTS as well
        _, https_resp = await app.asgi_client.get(
            "/api/v1/health",
            headers={"x-forwarded-proto": "https, http"},
        )
        assert https_resp.status_code == 200
        assert https_resp.headers.get("strict-transport-security") == "max-age=31536000; includeSubDomains"
        assert https_resp.headers.get("x-content-type-options") == "nosniff"

        # Early-return 401 responses from auth middleware still carry security headers
        _, unauth_resp = await app.asgi_client.get(
            "/api/v1/decisions",
            headers={"x-forwarded-proto": "https"},
        )
        assert unauth_resp.status_code == 401
        assert unauth_resp.headers.get("x-frame-options") == "DENY"
        assert unauth_resp.headers.get("strict-transport-security") == "max-age=31536000; includeSubDomains"
    finally:
        Sanic._app_registry.clear()
        Sanic._app_registry.update(prev_registry)
        Sanic.test_mode = prev_test_mode
