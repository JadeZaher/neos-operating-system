"""Flow and security tests for NEOS outbound webhooks, automation webhook actions, and expanded MCP tools."""
from __future__ import annotations

import datetime as dt
import socket
import uuid
from types import SimpleNamespace

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from sanic import Sanic
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from neos_agent import mcp_server
from neos_agent.api.calendar import automations_api_bp
from neos_agent.api.errors import register_api_errors
from neos_agent.api.webhooks import webhooks_api_bp
from neos_agent.db.models import (
    AutomationRule,
    Base,
    Ecosystem,
    EngagementEvent,
    EngagementInboxItem,
    Member,
    OutboundWebhook,
    OutboundWebhookDelivery,
    Proposal,
    User,
)
from neos_agent.services import engagement as eng_svc
from neos_agent.services import outbound_webhooks as svc
from neos_agent.services.automations import evaluate_due_alerts_and_rules

_TEST_MASTER = "neos_test_webhook_master_key_at_least_32_bytes_long"


def _public_dns(host, port, type=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


async def _public_dns_async(host, port, type=0):
    return _public_dns(host, port, type)


async def _private_dns_async(host, port, type=0):
    return [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
    ]


@pytest.fixture
async def webhook_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    eco_id = uuid.uuid4()
    foreign_eco_id = uuid.uuid4()
    steward_uid = uuid.uuid4()
    member_uid = uuid.uuid4()
    outsider_uid = uuid.uuid4()
    prop_id = uuid.uuid4()
    ev_id = uuid.uuid4()
    inbox_id = uuid.uuid4()
    foreign_inbox_id = uuid.uuid4()

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    async with factory() as session:
        session.add_all([
            Ecosystem(id=eco_id, name="Solaris Commons", status="active", visibility="public"),
            Ecosystem(id=foreign_eco_id, name="Locked Vault", status="active", visibility="private"),
            User(id=steward_uid, display_name="Amara", username="amara"),
            User(id=member_uid, display_name="Kofi", username="kofi"),
            User(id=outsider_uid, display_name="Zuri", username="zuri"),
        ])
        await session.flush()
        session.add_all([
            Member(
                id=uuid.uuid4(), ecosystem_id=eco_id, user_id=steward_uid,
                member_id="MEM-AMARA", display_name="Amara", role="owner", current_status="active",
            ),
            Member(
                id=uuid.uuid4(), ecosystem_id=eco_id, user_id=member_uid,
                member_id="MEM-KOFI", display_name="Kofi", role="user", current_status="active",
            ),
        ])
        await session.flush()
        session.add(
            Proposal(
                id=prop_id,
                ecosystem_id=eco_id,
                proposal_id="PROP-81",
                type="operational",
                decision_type="consent",
                title="Grid Micro-Grant Charter",
                status="consent",
                consent_deadline=dt.date.today() + dt.timedelta(days=2),
            )
        )
        session.add(
            EngagementEvent(
                id=ev_id,
                event_key="proposal_consent:prop-81",
                family="governance",
                event_type="proposal_entered_consent",
                ecosystem_id=eco_id,
                source_kind="proposal",
                source_id=prop_id,
                occurred_at=now,
                fanout_complete=True,
            )
        )
        await session.flush()
        session.add_all([
            EngagementInboxItem(
                id=inbox_id,
                user_id=member_uid,
                event_id=ev_id,
                reason_code="community",
                in_app_visible=True,
                created_at=now,
            ),
            EngagementInboxItem(
                id=foreign_inbox_id,
                user_id=steward_uid,
                event_id=ev_id,
                reason_code="community",
                in_app_visible=True,
                created_at=now,
            ),
        ])
        await session.commit()

    app = Sanic(f"wh-test-{uuid.uuid4().hex[:8]}")
    app.ctx.db = factory
    app.ctx.settings = SimpleNamespace(
        WEBHOOK_SECRET_KEY=_TEST_MASTER,
        FRONTEND_URL="https://neos.example",
        CORS_ORIGINS="https://neos.example",
        ENGAGEMENT_PUBLIC_URL="https://neos.example",
        ENGAGEMENT_API_PUBLIC_URL="https://api.neos.example",
    )
    register_api_errors(app)
    app.blueprint(webhooks_api_bp)
    app.blueprint(automations_api_bp)

    users = {"steward": steward_uid, "member": member_uid, "outsider": outsider_uid}

    @app.on_request
    async def inject_user(request):
        who = request.headers.get("x-test-as")
        if not who:
            request.ctx.user = None
            request.ctx.member = None
            return
        uid = users[who]
        async with factory() as session:
            request.ctx.user = await session.get(User, uid)
            request.ctx.member = await session.scalar(select(Member).where(Member.user_id == uid))

    yield SimpleNamespace(
        app=app,
        db=factory,
        eco_id=eco_id,
        foreign_eco_id=foreign_eco_id,
        users=users,
        prop_id=prop_id,
        inbox_id=inbox_id,
        foreign_inbox_id=foreign_inbox_id,
    )
    await engine.dispose()


def test_webhook_crypto_roundtrip_and_aad_binding():
    uid = uuid.uuid4()
    eco = uuid.uuid4()
    env = svc.encrypt_webhook_secret("whsec_secret_value", uid, eco, secret_material=_TEST_MASTER)
    assert env.startswith("v1.")
    assert svc.decrypt_webhook_secret(env, uid, eco, secret_material=_TEST_MASTER) == "whsec_secret_value"

    with pytest.raises(InvalidTag):
        svc.decrypt_webhook_secret(env, uuid.uuid4(), eco, secret_material=_TEST_MASTER)
    with pytest.raises(InvalidTag):
        svc.decrypt_webhook_secret(env, uid, None, secret_material=_TEST_MASTER)

    sig = svc.sign_webhook_payload("whsec_secret_value", '{"hello":"world"}', 1700000000)
    assert sig.startswith("t=1700000000,v1=")
    assert len(sig.split(",v1=")[1]) == 64


@pytest.mark.parametrize("bad_url", [
    "http://hooks.example.com/hook",
    "https://localhost/hook",
    "https://api.localhost/hook",
    "https://internal.local/hook",
    "https://db.internal/hook",
    "https://127.0.0.1/hook",
    "https://169.254.169.254/latest/meta-data",
    "https://10.0.0.1/hook",
    "https://100.64.0.1/hook",
    "https://[::1]/hook",
    "https://[::ffff:127.0.0.1]/hook",
    "https://[64:ff9b::10.0.0.1]/hook",
    "https://[2002::1]/hook",
    "https://user:pass@hooks.example.com/hook",
    "https://hooks.example.com/hook#fragment",
])
async def test_ssrf_guard_rejects_unsafe_targets(bad_url):
    with pytest.raises(ValueError):
        await svc.validate_webhook_target(bad_url, resolver=_public_dns_async)


async def test_ssrf_guard_rejects_mixed_private_dns_and_accepts_public():
    with pytest.raises(ValueError, match="non-public"):
        await svc.validate_webhook_target("https://hooks.example.com/in", resolver=_private_dns_async)

    ok = await svc.validate_webhook_target("https://hooks.example.com/in", resolver=_public_dns_async)
    assert ok == "https://hooks.example.com/in"


async def test_webhook_api_crud_security_and_test_delivery(webhook_env, monkeypatch):
    monkeypatch.setattr(svc, "validate_webhook_target", lambda url, **kw: _async_return(url))

    # Cross-origin CSRF blocked on POST
    _, csrf_resp = await webhook_env.app.asgi_client.post(
        "/api/v1/webhooks/",
        headers={"x-test-as": "steward", "origin": "https://evil.example", "content-type": "application/json"},
        json={"name": "Bad", "scope": "personal", "target_url": "https://hooks.example.com/a", "event_types": ["notification.created"]},
    )
    assert csrf_resp.status == 403

    # Non-steward member blocked from ecosystem scope
    _, non_steward = await webhook_env.app.asgi_client.post(
        "/api/v1/webhooks/",
        headers={"x-test-as": "member", "origin": "https://neos.example", "content-type": "application/json"},
        json={
            "name": "Member Eco Hook",
            "scope": "ecosystem",
            "ecosystem_id": str(webhook_env.eco_id),
            "target_url": "https://hooks.example.com/a",
            "event_types": ["proposal.entered_consent"],
        },
    )
    assert non_steward.status == 403

    # Steward creates ecosystem webhook and gets secret once
    _, create_resp = await webhook_env.app.asgi_client.post(
        "/api/v1/webhooks/",
        headers={"x-test-as": "steward", "origin": "https://neos.example", "content-type": "application/json"},
        json={
            "name": "Governance Consent Relay",
            "scope": "ecosystem",
            "ecosystem_id": str(webhook_env.eco_id),
            "target_url": "https://hooks.example.com/consent",
            "event_types": ["proposal.entered_consent", "automation.triggered"],
        },
    )
    assert create_resp.status == 201
    created = create_resp.json
    assert created["signing_secret"].startswith("whsec_")
    hook_id = created["webhook"]["id"]
    assert "signing_secret_enc" not in created["webhook"]

    # Member cannot read or mutate steward's webhook
    _, foreign_del = await webhook_env.app.asgi_client.get(
        f"/api/v1/webhooks/{hook_id}/deliveries",
        headers={"x-test-as": "member"},
    )
    assert foreign_del.status == 404

    # Steward lists webhooks cleanly without exposing secret
    _, list_resp = await webhook_env.app.asgi_client.get("/api/v1/webhooks/", headers={"x-test-as": "steward"})
    assert list_resp.status == 200
    assert list_resp.json["webhooks_supported"] is True
    assert len(list_resp.json["webhooks"]) == 1
    assert "signing_secret" not in list_resp.json["webhooks"][0]

    # Rotate secret changes prefix and returns new secret
    _, rot_resp = await webhook_env.app.asgi_client.post(
        f"/api/v1/webhooks/{hook_id}/rotate-secret",
        headers={"x-test-as": "steward", "origin": "https://neos.example", "content-type": "application/json"},
        json={},
    )
    assert rot_resp.status == 200
    assert rot_resp.json["signing_secret"] != created["signing_secret"]

    # Test delivery via stubbed transport records delivery row
    async def fake_send(prepared, **kw):
        return True, 202, None

    monkeypatch.setattr(svc, "send_signed_webhook_http", fake_send)
    _, test_resp = await webhook_env.app.asgi_client.post(
        f"/api/v1/webhooks/{hook_id}/test",
        headers={"x-test-as": "steward", "origin": "https://neos.example", "content-type": "application/json"},
        json={},
    )
    assert test_resp.status == 200
    assert test_resp.json["ok"] is True
    assert test_resp.json["delivery"]["status"] == "delivered"
    assert test_resp.json["delivery"]["last_http_status"] == 202

    # Failed manual test ping finishes in dead_letter (no background retries)
    async def fake_send_fail(prepared, **kw):
        return False, 503, "Destination returned HTTP 503"

    monkeypatch.setattr(svc, "send_signed_webhook_http", fake_send_fail)
    _, fail_test = await webhook_env.app.asgi_client.post(
        f"/api/v1/webhooks/{hook_id}/test",
        headers={"x-test-as": "steward", "origin": "https://neos.example", "content-type": "application/json"},
        json={},
    )
    assert fail_test.status == 200
    assert fail_test.json["ok"] is False
    assert fail_test.json["delivery"]["status"] == "dead_letter"
    assert fail_test.json["delivery"]["next_attempt_at"] is None

    # Demoted steward loses access immediately to the ecosystem webhook
    async with webhook_env.db() as session:
        steward_member = await session.scalar(
            select(Member).where(
                Member.ecosystem_id == webhook_env.eco_id,
                Member.user_id == webhook_env.users["steward"],
            )
        )
        steward_member.role = "user"
        await session.commit()

    _, demoted_get = await webhook_env.app.asgi_client.get(
        f"/api/v1/webhooks/{hook_id}/deliveries",
        headers={"x-test-as": "steward"},
    )
    assert demoted_get.status == 404


async def test_automation_outbound_webhook_and_dead_letter_lease_recovery(webhook_env, monkeypatch):
    steward_uid = webhook_env.users["steward"]
    member_uid = webhook_env.users["member"]

    async with webhook_env.db() as session:
        steward_hook = OutboundWebhook(
            id=uuid.uuid4(),
            owner_user_id=steward_uid,
            scope="ecosystem",
            ecosystem_id=webhook_env.eco_id,
            name="Consent Hook",
            target_url="https://hooks.example.com/auto",
            signing_secret_enc=svc.encrypt_webhook_secret("whsec_hook_one", steward_uid, webhook_env.eco_id, secret_material=_TEST_MASTER),
            secret_prefix="whsec_hook_o",
            event_types=["automation.triggered"],
            active=True,
        )
        member_hook = OutboundWebhook(
            id=uuid.uuid4(),
            owner_user_id=member_uid,
            scope="personal",
            ecosystem_id=None,
            name="Member Only Hook",
            target_url="https://hooks.example.com/member",
            signing_secret_enc=svc.encrypt_webhook_secret("whsec_hook_two", member_uid, None, secret_material=_TEST_MASTER),
            secret_prefix="whsec_hook_t",
            event_types=["automation.triggered"],
            active=True,
        )
        # Rule owned by steward explicitly pointing to member_hook (cross-owner IDOR attempt) should stage NOTHING.
        idor_rule = AutomationRule(
            id=uuid.uuid4(),
            owner_user_id=steward_uid,
            ecosystem_id=webhook_env.eco_id,
            scope="ecosystem",
            name="IDOR Attempt",
            trigger_type="proposal_entered_consent",
            trigger_config={"lead_minutes": 1440},
            action_type="outbound_webhook",
            action_config={"webhook_id": str(member_hook.id)},
            enabled=True,
        )
        valid_rule = AutomationRule(
            id=uuid.uuid4(),
            owner_user_id=steward_uid,
            ecosystem_id=webhook_env.eco_id,
            scope="ecosystem",
            name="Valid Webhook Rule",
            trigger_type="proposal_entered_consent",
            trigger_config={"lead_minutes": 1440},
            action_type="outbound_webhook",
            action_config={"webhook_id": str(steward_hook.id)},
            enabled=True,
        )
        session.add_all([steward_hook, member_hook, idor_rule, valid_rule])
        await session.flush()
        await evaluate_due_alerts_and_rules(session)
        await session.commit()

        deliveries = list((await session.scalars(select(OutboundWebhookDelivery))).all())
        assert len(deliveries) == 1
        assert deliveries[0].webhook_id == steward_hook.id
        assert deliveries[0].status == "pending"

        # Simulate expired processing lease at attempt 4 -> 5th failure transitions to dead_letter
        deliveries[0].status = "processing"
        deliveries[0].attempt_count = 4
        deliveries[0].lease_expires_at = svc._utcnow() - dt.timedelta(minutes=5)
        await session.commit()

    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.headers.get("X-NEOS-Signature"), request.headers.get("X-NEOS-Event")))
        return httpx.Response(502)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        count = await svc.deliver_due_webhooks(
            webhook_env.db,
            webhook_env.app.ctx.settings,
            client=mock_client,
            resolver=_public_dns_async,
        )
    assert count == 1
    assert captured[0][0].startswith("t=")
    assert captured[0][1] == "automation.triggered"

    async with webhook_env.db() as session:
        final = await session.get(OutboundWebhookDelivery, deliveries[0].id)
        assert final.status == "dead_letter"
        assert final.attempt_count == 5
        assert final.last_http_status == 502

        # Rule with missing webhook_id fails closed when creating via API and when evaluating
        bad_rule = AutomationRule(
            id=uuid.uuid4(),
            owner_user_id=steward_uid,
            ecosystem_id=webhook_env.eco_id,
            scope="ecosystem",
            name="Missing Webhook ID",
            trigger_type="proposal_entered_consent",
            trigger_config={"lead_minutes": 1440},
            action_type="outbound_webhook",
            action_config={},
            enabled=True,
        )
        session.add(bad_rule)
        await session.flush()
        before_count = len((await session.scalars(select(OutboundWebhookDelivery))).all())
        await evaluate_due_alerts_and_rules(session)
        await session.commit()
        after_count = len((await session.scalars(select(OutboundWebhookDelivery))).all())
        assert after_count == before_count

        # Disabled user halts any pending delivery immediately in dead_letter
        pending_for_disabled = OutboundWebhookDelivery(
            id=uuid.uuid4(),
            webhook_id=member_hook.id,
            event_id=f"disabled-{uuid.uuid4()}",
            event_type="automation.triggered",
            payload_json='{"event":"automation.triggered"}',
            attempt_count=0,
            status="pending",
            next_attempt_at=svc._utcnow() - dt.timedelta(seconds=5),
        )
        member_user = await session.get(User, member_uid)
        member_user.disabled_at = svc._utcnow()
        session.add(pending_for_disabled)
        await session.commit()

    await svc.deliver_due_webhooks(webhook_env.db, webhook_env.app.ctx.settings, resolver=_public_dns_async)
    async with webhook_env.db() as session:
        halted = await session.get(OutboundWebhookDelivery, pending_for_disabled.id)
        assert halted.status == "dead_letter"
        assert "disabled" in (halted.last_error or "").lower()


async def test_dm_privacy_dns_pinning_and_idempotent_migration(webhook_env):
    # 1. Connect-time DNS pinning refuses non-public IPs inside httpcore transport backend
    async with svc.build_ssrf_http_client(resolver=_private_dns_async) as client:
        with pytest.raises(ValueError, match="non-public"):
            await client.post("https://hooks.example.com/rebind", content=b"{}")

    # 2. Private DM event NEVER fans out to ecosystem webhooks (only recipient's personal hook)
    steward_uid = webhook_env.users["steward"]
    member_uid = webhook_env.users["member"]
    async with webhook_env.db() as session:
        eco_hook = OutboundWebhook(
            id=uuid.uuid4(),
            owner_user_id=steward_uid,
            scope="ecosystem",
            ecosystem_id=webhook_env.eco_id,
            name="Eco Public Relay",
            target_url="https://hooks.example.com/eco",
            signing_secret_enc=svc.encrypt_webhook_secret("whsec_eco", steward_uid, webhook_env.eco_id, secret_material=_TEST_MASTER),
            secret_prefix="whsec_eco",
            event_types=["notification.created"],
            active=True,
        )
        member_personal_hook = OutboundWebhook(
            id=uuid.uuid4(),
            owner_user_id=member_uid,
            scope="personal",
            ecosystem_id=None,
            name="Member DM Relay",
            target_url="https://hooks.example.com/dm",
            signing_secret_enc=svc.encrypt_webhook_secret("whsec_dm", member_uid, None, secret_material=_TEST_MASTER),
            secret_prefix="whsec_dm",
            event_types=["notification.created"],
            active=True,
        )
        dm_event = EngagementEvent(
            id=uuid.uuid4(),
            event_key=f"msg:{uuid.uuid4()}",
            family="messages",
            event_type="conversation.message",
            ecosystem_id=webhook_env.eco_id,
            source_kind="conversation",
            source_id=uuid.uuid4(),
            audience_user_ids=[str(member_uid)],
            occurred_at=svc._utcnow(),
            fanout_complete=False,
        )
        session.add_all([eco_hook, member_personal_hook, dm_event])
        await session.flush()
        await eng_svc.fanout_pending(session, limit=25)
        await session.commit()

        dm_deliveries = list(
            (await session.scalars(select(OutboundWebhookDelivery).where(OutboundWebhookDelivery.event_id.contains(str(dm_event.id))))).all()
        )
        assert len(dm_deliveries) == 1
        assert dm_deliveries[0].webhook_id == member_personal_hook.id

    # 3. Migration upgrade is idempotent on top of Base.metadata.create_all
    import importlib.util
    from pathlib import Path
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "a7b1d5f9c3e6_outbound_webhooks.py"
    spec = importlib.util.spec_from_file_location("a7b1d5f9c3e6_outbound_webhooks", mig_path)
    mig = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mig)
    sync_engine = sa.create_engine("sqlite:///:memory:")
    Base.metadata.create_all(sync_engine)
    with sync_engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
    sync_engine.dispose()


async def test_expanded_mcp_tools_enforce_auth_and_membership(webhook_env, monkeypatch):
    monkeypatch.setattr(mcp_server, "_db", lambda: webhook_env.db)
    acting = {"who": None}

    async def fake_caller(ctx):
        who = acting["who"]
        if who is None:
            raise ValueError("Authorization: Bearer <agent token> required")
        uid = webhook_env.users[who]
        return mcp_server.Caller(user=User(id=uid, display_name=who), token=None)

    monkeypatch.setattr(mcp_server, "_caller", fake_caller)

    # Unauthenticated call fails closed
    with pytest.raises(ValueError, match="Authorization"):
        await mcp_server.crawl_ecosystem_feed(ctx=None)

    # Outsider cannot crawl foreign ecosystem
    acting["who"] = "outsider"
    with pytest.raises((ValueError, Exception)):
        await mcp_server.crawl_ecosystem_feed(ctx=None, ecosystem_id=str(webhook_env.eco_id))

    # Member crawls ecosystem feed, sees personal inbox, and cannot mark steward's inbox item
    acting["who"] = "member"
    feed = await mcp_server.crawl_ecosystem_feed(ctx=None, ecosystem_id=str(webhook_env.eco_id))
    assert len(feed["items"]) == 1

    notif = await mcp_server.list_my_notifications(ctx=None, unread_only=True)
    assert notif["unread_count"] == 1
    assert len(notif["items"]) == 1

    with pytest.raises(Exception):
        await mcp_server.mark_notification_read(str(webhook_env.foreign_inbox_id), ctx=None)

    marked = await mcp_server.mark_notification_read(str(webhook_env.inbox_id), ctx=None)
    assert marked[0]["read_at"] is not None

    cal_items = await mcp_server.list_calendar_items(ctx=None, ecosystem_id=str(webhook_env.eco_id))
    assert any(item["title"] == "Consent deadline: Grid Micro-Grant Charter" for item in cal_items)

    # Steward views automation rules & webhook list without leaking encrypted secret
    async with webhook_env.db() as session:
        session.add(
            OutboundWebhook(
                id=uuid.uuid4(),
                owner_user_id=webhook_env.users["steward"],
                scope="personal",
                name="MCP Visible Hook",
                target_url="https://hooks.example.com/mcp",
                signing_secret_enc="v1.secret.blob.tag",
                secret_prefix="whsec_mcp",
                event_types=["notification.created"],
                active=True,
            )
        )
        rule = AutomationRule(
            id=uuid.uuid4(),
            owner_user_id=webhook_env.users["steward"],
            ecosystem_id=webhook_env.eco_id,
            scope="ecosystem",
            name="Consent Check",
            trigger_type="proposal_entered_consent",
            trigger_config={"lead_minutes": 1440},
            action_type="send_notification",
            action_config={"channels": ["in_app"]},
            enabled=True,
        )
        session.add(rule)
        await session.commit()
        rule_id = str(rule.id)

    acting["who"] = "steward"
    hooks = await mcp_server.list_outbound_webhooks(ctx=None)
    assert len(hooks) == 1
    assert "signing_secret_enc" not in hooks[0]
    rules = await mcp_server.list_automation_rules(ctx=None)
    assert len(rules) == 1
    preview = await mcp_server.preview_my_automation_rule(rule_id, ctx=None)
    assert preview["match_count"] == 1

    acting["who"] = "member"
    with pytest.raises(ValueError, match="not found"):
        await mcp_server.preview_my_automation_rule(rule_id, ctx=None)


async def _async_return(value):
    return value


_JSON_WRITE = {"origin": "https://neos.example", "content-type": "application/json"}


async def _create_hook(env, as_user, **overrides):
    body = {
        "name": "Relay", "scope": "personal",
        "target_url": "https://hooks.example.com/a", "event_types": ["notification.created"],
    }
    body.update(overrides)
    _, resp = await env.app.asgi_client.post(
        "/api/v1/webhooks/", headers={"x-test-as": as_user, **_JSON_WRITE}, json=body
    )
    assert resp.status == 201, resp.json
    return resp.json["webhook"]["id"]


async def test_owner_cannot_reactivate_webhook_after_node_admin_revoke(webhook_env, monkeypatch):
    from neos_agent.api.schemas.node_admin import SupportCommandRequest
    from neos_agent.db.models import NodeAdmin
    from neos_agent.services.node_admin import execute_command, inspect_resource

    monkeypatch.setattr(svc, "validate_webhook_target", lambda url, **kw: _async_return(url))
    hook_id = await _create_hook(webhook_env, "member")
    admin_uid = webhook_env.users["steward"]
    async with webhook_env.db() as session:
        session.add(NodeAdmin(user_id=admin_uid, active=True))
        await session.commit()

    inspected = await inspect_resource(webhook_env.db, admin_uid, "outbound_webhooks", uuid.UUID(hook_id), "Access management")
    await execute_command(
        webhook_env.db, admin_uid,
        SupportCommandRequest(
            resource_type="outbound_webhooks", action="revoke", reason="Access management",
            resource_id=uuid.UUID(hook_id), expected_version=inspected["resource"]["version"],
        ),
    )

    _, patched = await webhook_env.app.asgi_client.patch(
        f"/api/v1/webhooks/{hook_id}", headers={"x-test-as": "member", **_JSON_WRITE}, json={"active": True}
    )
    assert patched.status == 403
    assert "node administrator" in patched.json["error"]
    async with webhook_env.db() as session:
        row = await session.get(OutboundWebhook, uuid.UUID(hook_id))
        assert row.active is False and row.revoked_by_admin_at is not None

    # Owner-initiated deactivate/reactivate is unaffected when no admin revoked it.
    other_id = await _create_hook(webhook_env, "member", name="Other")
    for active in (False, True):
        _, ok = await webhook_env.app.asgi_client.patch(
            f"/api/v1/webhooks/{other_id}", headers={"x-test-as": "member", **_JSON_WRITE}, json={"active": active}
        )
        assert ok.status == 200


async def test_demoted_steward_ecosystem_hook_is_dead_lettered_and_deactivated(webhook_env, monkeypatch):
    monkeypatch.setattr(svc, "validate_webhook_target", lambda url, **kw: _async_return(url))
    hook_id = uuid.UUID(await _create_hook(
        webhook_env, "steward", scope="ecosystem", ecosystem_id=str(webhook_env.eco_id),
        event_types=["automation.triggered"],
    ))
    delivery_id = uuid.uuid4()
    async with webhook_env.db() as session:
        session.add(OutboundWebhookDelivery(
            id=delivery_id, webhook_id=hook_id, event_id="evt-demote", event_type="automation.triggered",
            payload_json='{"event":"automation.triggered"}', attempt_count=0, status="pending",
            next_attempt_at=svc._utcnow() - dt.timedelta(seconds=5),
        ))
        steward_member = await session.scalar(select(Member).where(
            Member.ecosystem_id == webhook_env.eco_id, Member.user_id == webhook_env.users["steward"]))
        steward_member.role = "user"
        await session.commit()

    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await svc.deliver_due_webhooks(webhook_env.db, webhook_env.app.ctx.settings, client=client, resolver=_public_dns_async)

    assert sent == []
    async with webhook_env.db() as session:
        delivery = await session.get(OutboundWebhookDelivery, delivery_id)
        assert delivery.status == "dead_letter" and "steward" in delivery.last_error
        assert (await session.get(OutboundWebhook, hook_id)).active is False


async def test_target_rejections_share_one_generic_message_and_test_is_rate_limited(webhook_env, monkeypatch):
    from neos_agent.api import webhooks as webhooks_api

    async def reject_private(url, **kw):
        raise ValueError("Webhook target resolved to a non-public IP address")

    monkeypatch.setattr(svc, "validate_webhook_target", reject_private)
    messages = set()
    for url in ("https://internal.example.com/x", "https://10.0.0.1/x"):
        _, resp = await webhook_env.app.asgi_client.post(
            "/api/v1/webhooks/", headers={"x-test-as": "member", **_JSON_WRITE},
            json={"name": "Probe", "target_url": url, "event_types": ["notification.created"]},
        )
        assert resp.status == 400
        messages.add(resp.json["error"])
    assert messages == {svc.TARGET_NOT_ALLOWED}

    # Delivery-time resolver rejection (what /test surfaces as last_error) is the same generic message.
    prepared = svc.PreparedWebhookDelivery(
        delivery_id=uuid.uuid4(), webhook_id=uuid.uuid4(), target_url="https://hooks.example.com/a",
        signing_secret="whsec_x", event_type="webhook.test", payload_json="{}",
    )
    monkeypatch.undo()
    ok, _, error = await svc.send_signed_webhook_http(prepared, resolver=_private_dns_async)
    assert ok is False and error == svc.TARGET_NOT_ALLOWED

    monkeypatch.setattr(svc, "validate_webhook_target", lambda url, **kw: _async_return(url))
    async def fake_send(prepared, **kw):
        return True, 200, None
    monkeypatch.setattr(svc, "send_signed_webhook_http", fake_send)
    hook_id = await _create_hook(webhook_env, "member")
    webhooks_api.webhook_test_rate_limiter.clear()
    statuses = []
    for _ in range(7):
        _, r = await webhook_env.app.asgi_client.post(
            f"/api/v1/webhooks/{hook_id}/test", headers={"x-test-as": "member", **_JSON_WRITE}, json={}
        )
        statuses.append(r.status)
    assert statuses[-1] == 429 and 429 not in statuses[:5]
    webhooks_api.webhook_test_rate_limiter.clear()


async def test_owner_cannot_resubscribe_push_after_node_admin_revoke(webhook_env, monkeypatch):
    from neos_agent.api import notifications as notif_api
    from neos_agent.db.models.pushsubscription import PushSubscription

    async def allow(endpoint, p256dh, auth):
        return None

    monkeypatch.setattr(notif_api, "_validate_push_endpoint", allow)
    app = Sanic(f"push-test-{uuid.uuid4().hex[:8]}")
    app.ctx.db = webhook_env.db
    app.ctx.settings = webhook_env.app.ctx.settings
    register_api_errors(app)
    app.blueprint(notif_api.notifications_api_bp)
    member_uid = webhook_env.users["member"]

    @app.on_request
    async def inject(request):
        async with webhook_env.db() as session:
            request.ctx.user = await session.get(User, member_uid)
            request.ctx.member = await session.scalar(select(Member).where(Member.user_id == member_uid))

    body = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "k", "auth": "a"}}
    _, first = await app.asgi_client.post("/api/v1/notifications/subscribe", json=body)
    assert first.status == 201

    async with webhook_env.db() as session:  # what the node-admin revoke does
        sub = await session.scalar(select(PushSubscription))
        sub.enabled = False
        sub.revoked_by_admin_at = svc._utcnow()
        await session.commit()

    _, again = await app.asgi_client.post("/api/v1/notifications/subscribe", json=body)
    assert again.status == 403
    async with webhook_env.db() as session:
        assert (await session.scalar(select(PushSubscription))).enabled is False


async def test_mcp_list_outbound_webhooks_hides_ecosystem_hook_of_demoted_steward(webhook_env, monkeypatch):
    monkeypatch.setattr(mcp_server, "_db", lambda: webhook_env.db)
    steward_uid = webhook_env.users["steward"]

    async def fake_caller(ctx):
        return mcp_server.Caller(user=User(id=steward_uid, display_name="Amara"), token=None)

    monkeypatch.setattr(mcp_server, "_caller", fake_caller)
    async with webhook_env.db() as session:
        for name, scope, eco in (("Personal", "personal", None), ("Eco", "ecosystem", webhook_env.eco_id)):
            session.add(OutboundWebhook(
                id=uuid.uuid4(), owner_user_id=steward_uid, scope=scope, ecosystem_id=eco, name=name,
                target_url="https://hooks.example/x", signing_secret_enc="enc", secret_prefix="whsec_x",
                event_types=["automation.triggered"], active=True,
            ))
        await session.commit()

    assert {h["name"] for h in await mcp_server.list_outbound_webhooks(ctx=None)} == {"Personal", "Eco"}

    async with webhook_env.db() as session:
        member = await session.scalar(select(Member).where(
            Member.ecosystem_id == webhook_env.eco_id, Member.user_id == steward_uid))
        member.role = "user"
        await session.commit()

    assert {h["name"] for h in await mcp_server.list_outbound_webhooks(ctx=None)} == {"Personal"}


async def _admin_revoke(webhook_env, resource_type, resource_id):
    from neos_agent.api.schemas.node_admin import SupportCommandRequest
    from neos_agent.db.models import NodeAdmin
    from neos_agent.services.node_admin import execute_command, inspect_resource

    admin_uid = webhook_env.users["steward"]
    async with webhook_env.db() as session:
        if await session.get(NodeAdmin, admin_uid) is None:
            session.add(NodeAdmin(user_id=admin_uid, active=True))
            await session.commit()
    inspected = await inspect_resource(webhook_env.db, admin_uid, resource_type, resource_id, "Access management")
    await execute_command(
        webhook_env.db, admin_uid,
        SupportCommandRequest(
            resource_type=resource_type, action="revoke", reason="Access management",
            resource_id=resource_id, expected_version=inspected["resource"]["version"],
        ),
    )


@pytest.mark.parametrize("method,suffix,body", [
    ("patch", "", {"active": True}),
    ("post", "/rotate-secret", None),
])
async def test_admin_revoked_webhook_refuses_every_owner_revive_path(webhook_env, monkeypatch, method, suffix, body):
    monkeypatch.setattr(svc, "validate_webhook_target", lambda url, **kw: _async_return(url))
    hook_id = await _create_hook(webhook_env, "member")
    await _admin_revoke(webhook_env, "outbound_webhooks", uuid.UUID(hook_id))
    async with webhook_env.db() as session:
        before = (await session.get(OutboundWebhook, uuid.UUID(hook_id))).signing_secret_enc

    kwargs = {"headers": {"x-test-as": "member", **_JSON_WRITE}}
    if body is not None:
        kwargs["json"] = body
    _, resp = await getattr(webhook_env.app.asgi_client, method)(f"/api/v1/webhooks/{hook_id}{suffix}", **kwargs)

    assert resp.status == 403 and "node administrator" in resp.json["error"]
    async with webhook_env.db() as session:
        row = await session.get(OutboundWebhook, uuid.UUID(hook_id))
        assert row.active is False and row.revoked_by_admin_at is not None
        assert row.signing_secret_enc == before


async def test_revoked_webhook_is_never_staged_even_if_active_flag_is_forced(webhook_env, monkeypatch):
    monkeypatch.setattr(svc, "validate_webhook_target", lambda url, **kw: _async_return(url))
    hook_id = uuid.UUID(await _create_hook(webhook_env, "member", event_types=["automation.triggered"]))
    await _admin_revoke(webhook_env, "outbound_webhooks", hook_id)
    async with webhook_env.db() as session:
        (await session.get(OutboundWebhook, hook_id)).active = True  # simulates a revive that slipped past an API guard
        await session.commit()
        await svc.stage_webhook_deliveries(
            session, scope="personal", event_id="evt-revoked", event_type="automation.triggered",
            payload={"event": "automation.triggered"}, owner_user_id=webhook_env.users["member"],
        )
        await session.commit()
        assert (await session.scalars(select(OutboundWebhookDelivery))).all() == []


@pytest.mark.parametrize("env,key,should_fail", [
    ("production", "", True),
    ("production", "short-key-under-32-bytes", True),
    ("production", "k" * 32, False),
    ("development", "", False),
])
def test_config_webhook_secret_key_is_enforced_only_in_production(monkeypatch, env, key, should_fail):
    from neos_agent.config import Settings

    monkeypatch.setenv("NEOS_ENV", env)
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("WEBHOOK_SECRET_KEY", key)
    if should_fail:
        with pytest.raises(ValueError, match="WEBHOOK_SECRET_KEY"):
            Settings(_env_file=None)
    else:
        assert Settings(_env_file=None).WEBHOOK_SECRET_KEY == key
