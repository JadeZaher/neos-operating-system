"""PWA manifest, SVG app icon, and push-only non-caching Service Worker."""

from __future__ import annotations

import json

from sanic import Blueprint
from sanic.request import Request
from sanic.response import text

pwa_bp = Blueprint("pwa")

MANIFEST_PAYLOAD: dict[str, object] = {
    "name": "NEOS — New Earth Operating System",
    "short_name": "NEOS",
    "description": "Consent-based governance, ecosystem agreements, and community stewardship.",
    "start_url": "/dashboard",
    "scope": "/",
    "display": "standalone",
    "background_color": "#000000",
    "theme_color": "#0A8F6C",
    "icons": [
        {
            "src": "/pwa-icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
}

_PWA_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" role="img" aria-label="NEOS">
  <rect width="512" height="512" rx="112" fill="#0A8F6C"/>
  <circle cx="256" cy="256" r="168" fill="none" stroke="#FFFFFF" stroke-width="24" stroke-opacity="0.92"/>
  <circle cx="256" cy="256" r="108" fill="none" stroke="#FFFFFF" stroke-width="14" stroke-opacity="0.5"/>
  <path d="M256 108 L294 218 L404 256 L294 294 L256 404 L218 294 L108 256 L218 218 Z" fill="#FFFFFF"/>
  <circle cx="256" cy="256" r="24" fill="#0A8F6C"/>
</svg>
"""

# Push-only Service Worker: intentionally does not attach a `fetch` listener so
# authenticated governance HTML and API JSON payloads are never cached on disk.
_SERVICE_WORKER_JS = """/* NEOS push-only service worker (no fetch caching). */
"use strict";

function safeNotificationPath(rawUrl) {
  if (typeof rawUrl !== "string") return "/dashboard";
  var cleaned = rawUrl.trim();
  if (!cleaned || !cleaned.startsWith("/") || cleaned.startsWith("//") || cleaned.startsWith("/\\\\")) {
    return "/dashboard";
  }
  if (/[\\x00-\\x1f\\x7f\\\\]/.test(cleaned)) {
    return "/dashboard";
  }
  try {
    var parsed = new URL(cleaned, self.location.origin);
    if (parsed.origin !== self.location.origin) {
      return "/dashboard";
    }
    if (!parsed.pathname.startsWith("/") || parsed.pathname.startsWith("//") || parsed.pathname.startsWith("/\\\\")) {
      return "/dashboard";
    }
    return parsed.pathname + parsed.search + parsed.hash;
  } catch (_err) {
    return "/dashboard";
  }
}

self.addEventListener("install", function () {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", function (event) {
  var payload = {};
  if (event.data) {
    try {
      var parsed = event.data.json();
      payload = parsed && typeof parsed === "object" ? parsed : {};
    } catch (_err) {
      try {
        payload = { body: event.data.text() };
      } catch (_err2) {
        payload = {};
      }
    }
  }
  var title = typeof payload.title === "string" && payload.title.trim() ? payload.title.trim() : "NEOS";
  var body = typeof payload.body === "string" ? payload.body : "";
  var url = safeNotificationPath(payload.url);

  event.waitUntil(
    self.registration.showNotification(title, {
      body: body,
      icon: "/pwa-icon.svg",
      badge: "/pwa-icon.svg",
      data: { url: url },
    })
  );
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var targetUrl = safeNotificationPath(
    event.notification && event.notification.data && event.notification.data.url
  );

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(async function (clientList) {
      var targetFull = new URL(targetUrl, self.location.origin).href;
      for (var i = 0; i < clientList.length; i += 1) {
        var client = clientList[i];
        try {
          if (client.url && new URL(client.url).origin === self.location.origin) {
            if (client.url !== targetFull && typeof client.navigate === "function") {
              var navigated = await client.navigate(targetUrl);
              return await (navigated || client).focus();
            }
            return await client.focus();
          }
        } catch (_err) {
          // Try the next open window or fall back to opening a new window below.
        }
      }
      return self.clients.openWindow(targetUrl);
    })
  );
});
"""


@pwa_bp.get("/manifest.webmanifest")
async def web_manifest(_request: Request):
    """Serve the Web App Manifest for installable mobile and desktop PWAs."""
    return text(
        json.dumps(MANIFEST_PAYLOAD),
        content_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@pwa_bp.get("/pwa-icon.svg")
async def pwa_icon(_request: Request):
    """Serve the vector NEOS app icon."""
    return text(
        _PWA_ICON_SVG,
        content_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@pwa_bp.get("/sw.js")
async def service_worker(_request: Request):
    """Serve the push-only, non-caching Service Worker script."""
    return text(
        _SERVICE_WORKER_JS,
        content_type="application/javascript; charset=utf-8",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Service-Worker-Allowed": "/",
        },
    )
