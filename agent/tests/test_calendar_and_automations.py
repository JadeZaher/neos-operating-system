"""Backend tests for Governance Calendar, iCal feeds, Join Events, Alerts, and Automation Rules."""
from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace

import pytest
from sanic import Sanic
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from neos_agent.api.calendar import automations_api_bp, calendar_api_bp
from neos_agent.api.errors import register_api_errors
from neos_agent.db.models import (
    Base,
    Ecosystem,
    EngagementInboxItem,
    EventAlert,
    GovernanceEvent,
    Member,
    Proposal,
    User,
)
from neos_agent.services.automations import evaluate_due_alerts_and_rules
from neos_agent.services.calendar import render_ical_feed


@pytest.fixture
async def cal_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    eco_id = uuid.uuid4()
    steward_uid = uuid.uuid4()
    member_uid = uuid.uuid4()
    outsider_uid = uuid.uuid4()

    prop_id = uuid.uuid4()
    foreign_eco_id = uuid.uuid4()
    foreign_prop_id = uuid.uuid4()

    async with factory() as session:
        session.add(Ecosystem(id=eco_id, name="Solaris Commons", status="active", visibility="public"))
        session.add(Ecosystem(id=foreign_eco_id, name="Secret Citadel", status="active", visibility="private"))
        session.add_all([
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
        session.add_all([
            Proposal(
                id=prop_id,
                ecosystem_id=eco_id,
                proposal_id="PROP-001",
                type="operational",
                decision_type="consent",
                title="Shared Solar Budget",
                status="consent",
                consent_deadline=dt.date.today() + dt.timedelta(days=2),
            ),
            Proposal(
                id=foreign_prop_id,
                ecosystem_id=foreign_eco_id,
                proposal_id="PROP-SECRET",
                type="operational",
                decision_type="consent",
                title="Classified Treasury Move",
                status="consent",
                consent_deadline=dt.date.today() + dt.timedelta(days=2),
            ),
        ])
        await session.commit()

    app = Sanic(f"cal-test-{uuid.uuid4().hex[:8]}")
    app.ctx.db = factory
    app.ctx.settings = SimpleNamespace(
        ENGAGEMENT_PUBLIC_URL="https://neos.example",
        ENGAGEMENT_API_PUBLIC_URL="https://api.neos.example",
    )
    register_api_errors(app)
    app.blueprint(calendar_api_bp)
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
        app=app, db=factory, eco_id=eco_id, prop_id=prop_id,
        foreign_eco_id=foreign_eco_id, foreign_prop_id=foreign_prop_id, users=users,
    )
    await engine.dispose()


async def _req(env, method: str, path: str, *, as_who: str | None = None, json_body=None):
    headers = {"x-test-as": as_who} if as_who else {}
    kwargs = {"headers": headers}
    if json_body is not None:
        kwargs["json"] = json_body
    _, resp = await getattr(env.app.asgi_client, method)(path, **kwargs)
    return resp


def test_render_ical_feed_escapes_and_includes_valarm():
    ics = render_ical_feed(
        [
            {
                "id": "11111111-1111-1111-1111-111111111111",
                "kind": "event",
                "title": "Consent Circle; Q4, Solar\\Grid",
                "description": "Line 1\nLine 2",
                "ecosystem_name": "Solaris",
                "start_at": "2026-11-25T18:00:00Z",
                "end_at": "2026-11-25T19:00:00Z",
                "all_day": False,
                "location": "Hall A, Room 2",
                "link": "/calendar?event=11111111-1111-1111-1111-111111111111",
                "reminder_minutes": [60, 1440],
            }
        ],
        public_base_url="https://neos.example",
    )
    unfolded = ics.replace("\r\n ", "")
    assert "BEGIN:VCALENDAR\r\n" in ics
    assert "SUMMARY:Consent Circle\\; Q4\\, Solar\\\\Grid\r\n" in unfolded
    assert "TRIGGER:-PT60M\r\n" in unfolded
    assert "TRIGGER:-PT1440M\r\n" in unfolded
    assert "URL:https://neos.example/calendar?event=11111111-1111-1111-1111-111111111111\r\n" in unfolded


async def test_calendar_event_rsvp_join_event_and_ical_feed_lifecycle(cal_env):
    start = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=1)).replace(microsecond=0).isoformat() + "Z"
    end = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=1, hours=1)).replace(microsecond=0).isoformat() + "Z"

    # Ordinary member cannot configure an ecosystem join event
    denied = await _req(
        cal_env, "post", "/api/v1/calendar/events", as_who="member",
        json_body={
            "ecosystem_id": str(cal_env.eco_id),
            "title": "Unauthorized Join Call",
            "event_type": "onboarding_call",
            "start_at": start,
            "end_at": end,
            "is_join_event": True,
            "join_stage": "before_join",
        },
    )
    assert denied.status == 403

    # Steward creates an ecosystem join event
    created = await _req(
        cal_env, "post", "/api/v1/calendar/events", as_who="steward",
        json_body={
            "ecosystem_id": str(cal_env.eco_id),
            "title": "Welcome Orientation Call",
            "description": "Meet the stewards and walk through the UAF.",
            "event_type": "onboarding_call",
            "start_at": start,
            "end_at": end,
            "location": "Jitsi Room",
            "meeting_url": "https://meet.example/solaris",
            "is_join_event": True,
            "join_stage": "before_join",
        },
    )
    assert created.status == 201, created.text
    event_id = created.json["id"]
    assert created.json["is_join_event"] is True

    # Public join-events endpoint surfaces it anonymously
    join_events = await _req(cal_env, "get", f"/api/v1/calendar/ecosystems/{cal_env.eco_id}/join-events")
    assert join_events.status == 200
    assert [e["id"] for e in join_events.json["events"]] == [event_id]

    # Member RSVPs with reminder minutes and views unified calendar items (event + proposal commitment)
    rsvp = await _req(
        cal_env, "post", f"/api/v1/calendar/events/{event_id}/rsvp", as_who="member",
        json_body={"status": "going", "reminder_minutes": [60]},
    )
    assert rsvp.status == 200
    assert rsvp.json["reminder_minutes"] == [60]

    cal = await _req(cal_env, "get", "/api/v1/calendar/items", as_who="member")
    assert cal.status == 200
    kinds = {item["kind"] for item in cal.json["items"]}
    assert "event" in kinds and "proposal" in kinds

    # Create revocable iCal feed token and fetch .ics without session cookie
    tok = await _req(
        cal_env, "post", "/api/v1/calendar/feed-tokens", as_who="member",
        json_body={"label": "Google Calendar Sync", "include_events": True, "include_commitments": True},
    )
    assert tok.status == 201
    feed_path = tok.json["feed_path"]

    feed = await _req(cal_env, "get", feed_path)
    assert feed.status == 200
    assert "text/calendar" in feed.headers.get("content-type", "")
    assert "Welcome Orientation Call" in feed.text
    assert "Consent deadline: Shared Solar Budget" in feed.text
    assert "TRIGGER:-PT60M" in feed.text

    # Revoking token immediately returns 404 on the feed URL
    revoked = await _req(cal_env, "delete", f"/api/v1/calendar/feed-tokens/{tok.json['id']}", as_who="member")
    assert revoked.status == 200
    after_revoke = await _req(cal_env, "get", feed_path)
    assert after_revoke.status == 404


async def test_alerts_and_automation_rules_dry_run_and_evaluation(cal_env):
    # Steward creates an automation rule for proposals entering consent
    rule_resp = await _req(
        cal_env, "post", "/api/v1/automations/", as_who="steward",
        json_body={
            "name": "Alert on consent proposals",
            "scope": "ecosystem",
            "ecosystem_id": str(cal_env.eco_id),
            "trigger_type": "proposal_entered_consent",
            "trigger_config": {"lead_minutes": 4320},
            "action_type": "send_notification",
            "action_config": {"channels": ["in_app", "email"]},
        },
    )
    assert rule_resp.status == 201, rule_resp.text
    rule_id = rule_resp.json["id"]

    # Dry-run preview matches the seeded consent proposal
    preview = await _req(cal_env, "post", f"/api/v1/automations/{rule_id}/test", as_who="steward")
    assert preview.status == 200
    assert preview.json["match_count"] == 1
    assert preview.json["matches"][0]["title"] == "Shared Solar Budget"

    # Cross-tenant guard: member cannot attach personal rule or alert to a foreign ecosystem
    foreign_rule = await _req(
        cal_env, "post", "/api/v1/automations/", as_who="member",
        json_body={
            "name": "Spy on foreign proposals",
            "scope": "personal",
            "ecosystem_id": str(cal_env.foreign_eco_id),
            "trigger_type": "proposal_entered_consent",
            "action_type": "send_notification",
        },
    )
    assert foreign_rule.status == 403

    unscoped_rule = await _req(
        cal_env, "post", "/api/v1/automations/", as_who="outsider",
        json_body={
            "name": "Outsider unscoped rule",
            "scope": "personal",
            "trigger_type": "proposal_entered_consent",
            "action_type": "send_notification",
        },
    )
    assert unscoped_rule.status == 201
    outsider_preview = await _req(
        cal_env, "post", f"/api/v1/automations/{unscoped_rule.json['id']}/test", as_who="outsider",
    )
    assert outsider_preview.status == 200
    assert outsider_preview.json["match_count"] == 0

    # Member creates a due alert on a real ecosystem proposal and evaluator fires both alert + rule idempotently
    past_target = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=5)).replace(microsecond=0).isoformat() + "Z"
    foreign_alert = await _req(
        cal_env, "post", "/api/v1/calendar/alerts", as_who="member",
        json_body={
            "source_kind": "proposal",
            "source_id": str(cal_env.foreign_prop_id),
            "title": "Probe secret proposal",
            "remind_before_minutes": 15,
            "channels": ["in_app"],
            "target_at": past_target,
        },
    )
    assert foreign_alert.status == 404

    alert_resp = await _req(
        cal_env, "post", "/api/v1/calendar/alerts", as_who="member",
        json_body={
            "source_kind": "proposal",
            "source_id": str(cal_env.prop_id),
            "title": "Review Shared Solar Budget",
            "remind_before_minutes": 15,
            "channels": ["in_app"],
            "target_at": past_target,
        },
    )
    assert alert_resp.status == 201, alert_resp.text

    async with cal_env.db() as session:
        first_run = await evaluate_due_alerts_and_rules(session)
        await session.commit()
        assert first_run["fired_alerts"] == 1
        assert first_run["fired_rules"] == 1

        # Second evaluation is idempotent
        second_run = await evaluate_due_alerts_and_rules(session)
        await session.commit()
        assert second_run["fired_alerts"] == 0
        assert second_run["fired_rules"] == 0

        inbox_count = len((await session.execute(select(EngagementInboxItem))).scalars().all())
        assert inbox_count == 2
