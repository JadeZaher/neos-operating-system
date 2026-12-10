"""Tests for NEOS PWA manifest, icon, and push-only Service Worker routes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from unittest.mock import MagicMock, patch
import uuid

import pytest
from sanic import Sanic

from neos_agent.auth.middleware import PWA_STATIC_PATHS, is_public_route
from neos_agent.config import Settings
from neos_agent.views.pwa import pwa_bp


def _pwa_app() -> Sanic:
    app = Sanic(f"test-pwa-{uuid.uuid4().hex[:8]}")
    app.blueprint(pwa_bp)
    return app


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
async def test_manifest_webmanifest_contract():
    app = _pwa_app()
    _, resp = await app.asgi_client.get("/manifest.webmanifest")
    assert resp.status_code == 200
    assert "application/manifest+json" in resp.headers.get("content-type", "")
    data = json.loads(resp.text)
    assert data["short_name"] == "NEOS"
    assert data["start_url"] == "/dashboard"
    assert data["scope"] == "/"
    assert data["display"] == "standalone"
    assert data["theme_color"] == "#0A8F6C"
    assert any(icon.get("src") == "/pwa-icon.svg" for icon in data.get("icons", []))


@pytest.mark.asyncio
async def test_pwa_icon_svg_contract():
    app = _pwa_app()
    _, resp = await app.asgi_client.get("/pwa-icon.svg")
    assert resp.status_code == 200
    assert "image/svg+xml" in resp.headers.get("content-type", "")
    assert "<svg" in resp.text


@pytest.mark.asyncio
async def test_service_worker_is_push_only_no_store_and_open_redirect_safe():
    app = _pwa_app()
    _, resp = await app.asgi_client.get("/sw.js")
    assert resp.status_code == 200
    assert "application/javascript" in resp.headers.get("content-type", "")
    assert "no-store" in resp.headers.get("cache-control", "")
    assert resp.headers.get("service-worker-allowed") == "/"

    body = resp.text
    assert "safeNotificationPath" in body
    assert '"push"' in body
    assert '"notificationclick"' in body
    assert 'addEventListener("fetch"' not in body
    assert "addEventListener('fetch'" not in body


def test_safe_notification_path_blocks_open_redirect_bypasses():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js not installed in environment")

    from neos_agent.views.pwa import _SERVICE_WORKER_JS

    match = re.search(r"function safeNotificationPath\(rawUrl\) \{.*?\n\}", _SERVICE_WORKER_JS, re.S)
    assert match is not None
    script = (
        "const self = { location: { origin: 'https://neos.example' } };\n"
        + match.group(0)
        + "\nconst cases = JSON.parse(process.argv[1]);\n"
        + "console.log(JSON.stringify(cases.map((c) => safeNotificationPath(c))));\n"
    )
    payloads = [
        "/dashboard",
        "/agreements/123?tab=history#top",
        "/.//evil.com",
        "/..//evil.com",
        "/a/../..//evil.com",
        "/./\\evil.com",
        "//evil.com",
        "///evil.com",
        "/\\evil.com",
        "https://evil.com/phish",
        "http://evil.com",
        "javascript:alert(1)",
        "data:text/html,hi",
        "/\t/evil.com",
        "/foo\nbar",
        "",
        None,
    ]
    proc = subprocess.run(
        [node, "-e", script, json.dumps(payloads)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    results = json.loads(proc.stdout)
    assert results == [
        "/dashboard",
        "/agreements/123?tab=history#top",
        *["/dashboard"] * 15,
    ]


def test_is_public_route_allows_only_get_head_for_pwa_paths():
    for path in PWA_STATIC_PATHS:
        assert is_public_route(path, "GET") is True
        assert is_public_route(path, "HEAD") is True
        assert is_public_route(path, "POST") is False


@pytest.mark.asyncio
async def test_create_app_serves_pwa_assets_without_touching_database():
    from neos_agent.main import create_app

    prev_test_mode = Sanic.test_mode
    prev_registry = dict(Sanic._app_registry)
    Sanic.test_mode = True
    try:
        app = create_app(settings=_make_settings())

        @app.after_server_start
        async def _poison_db(running_app, _loop):
            running_app.ctx.db = MagicMock(side_effect=AssertionError("DB touched on PWA asset request"))

        for path in ("/manifest.webmanifest", "/sw.js", "/pwa-icon.svg"):
            _, resp = await app.asgi_client.get(path)
            assert resp.status_code == 200, f"Expected 200 for {path}, got {resp.status_code}"
    finally:
        Sanic._app_registry.clear()
        Sanic._app_registry.update(prev_registry)
        Sanic.test_mode = prev_test_mode


def test_base_template_includes_manifest_and_theme_meta():
    template_path = Path(__file__).resolve().parents[1] / "src" / "neos_agent" / "templates" / "base.html"
    html = template_path.read_text(encoding="utf-8")
    assert '<link rel="manifest" href="/manifest.webmanifest">' in html
    assert '<meta name="theme-color" content="#0A8F6C">' in html
    assert '<meta name="apple-mobile-web-app-capable" content="yes">' in html


def test_service_worker_notificationclick_focus_and_fallback():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js not installed in environment")

    from neos_agent.views.pwa import _SERVICE_WORKER_JS

    script = """
const vm = require('node:vm');
const workerSource = process.argv[1];

function runScenario(clients) {
  const handlers = {};
  const opened = [];
  const selfMock = {
    location: { origin: 'https://neos.example' },
    addEventListener(name, handler) { handlers[name] = handler; },
    skipWaiting: async () => undefined,
    registration: { showNotification: async () => undefined },
    clients: {
      claim: async () => undefined,
      matchAll: async () => clients,
      openWindow: async (url) => { opened.push(url); },
    },
  };
  vm.runInNewContext(workerSource, { self: selfMock, URL });
  let done = Promise.resolve();
  handlers.notificationclick({
    notification: { data: { url: '/proposals/abc' }, close() {} },
    waitUntil(p) { done = p; },
  });
  return done.then(() => opened);
}

(async () => {
  let happyFocus = 0;
  const happyOpened = await runScenario([{
    url: 'https://neos.example/dashboard',
    navigate: async () => ({ focus: async () => { happyFocus += 1; } }),
  }]);

  const navFailOpened = await runScenario([{
    url: 'https://neos.example/dashboard',
    navigate: async () => { throw new Error('unloading'); },
  }]);

  const focusFailOpened = await runScenario([{
    url: 'https://neos.example/dashboard',
    navigate: async () => ({ focus: async () => { throw new Error('focus rejected'); } }),
  }]);

  let secondFocus = 0;
  const twoClientOpened = await runScenario([
    {
      url: 'https://neos.example/dashboard',
      navigate: async () => ({ focus: async () => { throw new Error('first focus failed'); } }),
    },
    {
      url: 'https://neos.example/agreements',
      navigate: async () => ({ focus: async () => { secondFocus += 1; } }),
    },
  ]);

  console.log(JSON.stringify({ happyFocus, happyOpened, navFailOpened, focusFailOpened, secondFocus, twoClientOpened }));
})();
"""
    proc = subprocess.run(
        [node, "-e", script, _SERVICE_WORKER_JS],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    out = json.loads(proc.stdout)
    assert out == {
        "happyFocus": 1,
        "happyOpened": [],
        "navFailOpened": ["/proposals/abc"],
        "focusFailOpened": ["/proposals/abc"],
        "secondFocus": 1,
        "twoClientOpened": [],
    }
