"""Unit and API contract tests for NEOS Web Push delivery and VAPID public-key exposure."""
from __future__ import annotations

import base64
import json
import socket
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sanic import Sanic

from neos_agent.api.notifications import notifications_api_bp
from neos_agent.services import notifications as push_service


_VALID_P256DH = base64.urlsafe_b64encode(b"\x04" + b"\x11" * 64).decode().rstrip("=")
_VALID_AUTH = base64.urlsafe_b64encode(b"\x22" * 16).decode().rstrip("=")
_VALID_ENDPOINT = "https://fcm.googleapis.com/fcm/send/sample-token-123"


async def _public_resolver(host, port, type=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.190.14", 443))]


async def _private_resolver(host, port, type=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]


def test_vapid_sub_normalizes_without_double_prefixing():
    assert push_service._vapid_sub(None) == "mailto:neos@example.com"
    assert push_service._vapid_sub("") == "mailto:neos@example.com"
    assert push_service._vapid_sub("ops@escherbridge.com") == "mailto:ops@escherbridge.com"
    assert push_service._vapid_sub("mailto:ops@escherbridge.com") == "mailto:ops@escherbridge.com"
    assert push_service._vapid_sub("MAILTO:ops@escherbridge.com") == "MAILTO:ops@escherbridge.com"
    assert push_service._vapid_sub("https://neos.escherbridge.com") == "https://neos.escherbridge.com"


@pytest.mark.asyncio
async def test_send_push_notification_rejects_disallowed_or_private_endpoints():
    with patch("pywebpush.webpush") as mock_webpush:
        ok_bad_host = await push_service.send_push_notification(
            endpoint="https://evil.example/push/abc",
            p256dh_key=_VALID_P256DH,
            auth_key=_VALID_AUTH,
            title="Test",
            body="Body",
            vapid_private_key="priv-key",
            resolver=_public_resolver,
        )
        ok_private_ip = await push_service.send_push_notification(
            endpoint=_VALID_ENDPOINT,
            p256dh_key=_VALID_P256DH,
            auth_key=_VALID_AUTH,
            title="Test",
            body="Body",
            vapid_private_key="priv-key",
            resolver=_private_resolver,
        )

    assert ok_bad_host is False
    assert ok_private_ip is False
    mock_webpush.assert_not_called()


@pytest.mark.asyncio
async def test_send_push_notification_dispatches_via_no_redirect_session_and_normalized_claims():
    captured: dict = {}

    def fake_webpush(**kwargs):
        captured.update(kwargs)

    with patch("pywebpush.webpush", side_effect=fake_webpush):
        ok = await push_service.send_push_notification(
            endpoint=_VALID_ENDPOINT,
            p256dh_key=_VALID_P256DH,
            auth_key=_VALID_AUTH,
            title="Proposal open",
            body="Cast consent before Friday.",
            url="/proposals/123",
            vapid_private_key="test-vapid-priv",
            vapid_email="mailto:operator@escherbridge.com",
            resolver=_public_resolver,
        )

    assert ok is True
    assert captured["vapid_private_key"] == "test-vapid-priv"
    assert captured["vapid_claims"] == {"sub": "mailto:operator@escherbridge.com"}
    assert json.loads(captured["data"]) == {
        "title": "Proposal open",
        "body": "Cast consent before Friday.",
        "url": "/proposals/123",
    }
    assert isinstance(captured["requests_session"], push_service.NoRedirectSession)


@pytest.mark.asyncio
async def test_notify_members_forwards_settings_vapid_keys_and_respects_opt_out():
    subs = [
        SimpleNamespace(
            endpoint="https://fcm.googleapis.com/fcm/send/sub-1",
            p256dh_key=_VALID_P256DH,
            auth_key=_VALID_AUTH,
            notification_types={"consent_rounds": True},
        ),
        SimpleNamespace(
            endpoint="https://fcm.googleapis.com/fcm/send/sub-2",
            p256dh_key=_VALID_P256DH,
            auth_key=_VALID_AUTH,
            notification_types={"consent_rounds": False},
        ),
    ]

    class _FakeScalars:
        def all(self):
            return subs

    class _FakeResult:
        def scalars(self):
            return _FakeScalars()

    fake_db = SimpleNamespace(execute=AsyncMock(return_value=_FakeResult()))
    fake_settings = SimpleNamespace(
        VAPID_PRIVATE_KEY="configured-priv-key",
        VAPID_SUBJECT="mailto:team@escherbridge.com",
    )

    with patch.object(push_service, "send_push_notification", new_callable=AsyncMock, return_value=True) as mock_send:
        sent = await push_service.notify_members(
            fake_db,
            uuid.uuid4(),
            "consent_rounds",
            "Consent round",
            "Please review.",
            url="/proposals/42",
            settings=fake_settings,
        )

    assert sent == 1
    mock_send.assert_awaited_once()
    call_kwargs = mock_send.await_args.kwargs
    assert call_kwargs["endpoint"] == "https://fcm.googleapis.com/fcm/send/sub-1"
    assert call_kwargs["vapid_private_key"] == "configured-priv-key"
    assert call_kwargs["vapid_email"] == "mailto:team@escherbridge.com"


@pytest.mark.asyncio
async def test_vapid_public_key_endpoint_requires_auth_and_reports_readiness():
    app = Sanic(f"push-probe-{uuid.uuid4().hex}")
    app.blueprint(notifications_api_bp)
    app.ctx.settings = SimpleNamespace(
        VAPID_PUBLIC_KEY="BPublicKeyValueForBrowserSubscribe",
        VAPID_PRIVATE_KEY="BPrivateKey",
        ENGAGEMENT_EXTERNAL_ENABLED=True,
        ENGAGEMENT_PUSH_ENABLED=True,
    )

    @app.on_request
    async def attach_member(request):
        if request.headers.get("x-test-auth") == "1":
            request.ctx.member = SimpleNamespace(id=uuid.uuid4())

    _, unauth_resp = await app.asgi_client.get("/api/v1/notifications/vapid-public-key")
    assert unauth_resp.status == 401

    _, ok_resp = await app.asgi_client.get(
        "/api/v1/notifications/vapid-public-key",
        headers={"x-test-auth": "1"},
    )
    assert ok_resp.status == 200
    assert ok_resp.json == {
        "public_key": "BPublicKeyValueForBrowserSubscribe",
        "enabled": True,
    }

    app.ctx.settings.ENGAGEMENT_PUSH_ENABLED = False
    _, disabled_resp = await app.asgi_client.get(
        "/api/v1/notifications/vapid-public-key",
        headers={"x-test-auth": "1"},
    )
    assert disabled_resp.status == 200
    assert disabled_resp.json == {
        "public_key": "BPublicKeyValueForBrowserSubscribe",
        "enabled": False,
    }


@pytest.mark.asyncio
async def test_notify_members_skips_admin_revoked_subscriptions_but_delivers_to_normal_rows(seeded_db):
    from datetime import datetime
    from neos_agent.db.models import PushSubscription
    from tests.conftest import ECO_ID, MEMBER_STEWARD_ID, MEMBER_BUILDER_ID

    def _sub(member_id, tag, revoked_at=None):
        return PushSubscription(
            member_id=member_id, endpoint=f"https://fcm.googleapis.com/fcm/send/{tag}",
            p256dh_key=_VALID_P256DH, auth_key=_VALID_AUTH, enabled=True,
            notification_types=None, revoked_by_admin_at=revoked_at,
        )

    seeded_db.add_all([_sub(MEMBER_STEWARD_ID, "normal"), _sub(MEMBER_BUILDER_ID, "revoked", datetime(2026, 1, 1))])
    await seeded_db.commit()

    with patch.object(push_service, "send_push_notification", new_callable=AsyncMock, return_value=True) as mock_send:
        sent = await push_service.notify_members(seeded_db, ECO_ID, "consent_rounds", "t", "b", settings=SimpleNamespace())

    assert sent == 1
    assert [c.kwargs["endpoint"] for c in mock_send.await_args_list] == ["https://fcm.googleapis.com/fcm/send/normal"]
