"""Unit tests for live meeting tier classification, transcript persistence, and MCP draft flow."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from neos_agent.db.models import (
    Base,
    Ecosystem,
    GovernanceEvent,
    MeetingActionDraft,
    MeetingSession,
    MeetingTranscriptSegment,
    Member,
    User,
)
from neos_agent.services.meet_mcp import (
    AUTO_LOG_TOOLS,
    CONFIRM_REQUIRED_TOOLS,
    classify_tool_tier,
)


def test_classify_tool_tier():
    for tool in AUTO_LOG_TOOLS:
        assert classify_tool_tier(tool) == "auto_log"
    for tool in CONFIRM_REQUIRED_TOOLS:
        assert classify_tool_tier(tool) == "confirm_required"
    with pytest.raises(ValueError):
        classify_tool_tier("drop_all_tables")


@pytest.mark.asyncio
async def test_meeting_models_roundtrip():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        eco = Ecosystem(id=uuid.uuid4(), name="OmniOne", status="active")
        user = User(id=uuid.uuid4(), username="amina_speaker", display_name="Amina")
        member = Member(
            id=uuid.uuid4(),
            user_id=user.id,
            ecosystem_id=eco.id,
            member_id="MEM-001",
            display_name="Amina",
            current_status="active",
        )
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        event = GovernanceEvent(
            id=uuid.uuid4(),
            ecosystem_id=eco.id,
            title="Weekly Governance Call",
            start_at=now,
            end_at=now + timedelta(hours=1),
        )
        session.add_all([eco, user, member, event])
        await session.flush()

        ms = MeetingSession(
            id=uuid.uuid4(),
            event_id=event.id,
            ecosystem_id=eco.id,
            livekit_room_name="neos-test-room-1",
            transcript_enabled=True,
            execution_mode="tiered",
            started_by_user_id=user.id,
        )
        seg = MeetingTranscriptSegment(
            id=uuid.uuid4(),
            meeting_session_id=ms.id,
            sequence_num=1,
            user_id=user.id,
            member_id=member.id,
            speaker_name="Amina",
            text="I propose we create a shared treasury budget agreement.",
        )
        draft = MeetingActionDraft(
            id=uuid.uuid4(),
            meeting_session_id=ms.id,
            ecosystem_id=eco.id,
            target_user_id=user.id,
            target_member_id=member.id,
            tier="confirm_required",
            mcp_tool_name="create_proposal",
            mcp_arguments={"ecosystem_id": str(eco.id), "title": "Treasury Budget"},
            summary="Create proposal: Treasury Budget",
            source_segment_ids=[str(seg.id)],
            status="pending",
        )
        session.add_all([ms, seg, draft])
        await session.commit()

        loaded = await session.get(MeetingActionDraft, draft.id)
        assert loaded is not None
        assert loaded.status == "pending"
        assert loaded.tier == "confirm_required"
        assert loaded.mcp_tool_name == "create_proposal"

    await engine.dispose()


@pytest.mark.asyncio
async def test_livekit_worker_handle_final_utterance():
    from neos_agent.integrations.livekit_worker import handle_final_utterance

    published: list[dict] = []

    class FakeLocalParticipant:
        async def publish_data(self, data: bytes, reliable: bool = True):
            import json
            published.append(json.loads(data.decode("utf-8")))

    class FakeRoom:
        local_participant = FakeLocalParticipant()

    speaker = {
        "neos_user_id": str(uuid.uuid4()),
        "member_id": str(uuid.uuid4()),
        "ecosystem_id": str(uuid.uuid4()),
        "meeting_session_id": str(uuid.uuid4()),
        "speaker_name": "Amina",
    }

    with (
        patch(
            "neos_agent.integrations.livekit_worker.persist_segment",
            new=AsyncMock(return_value={"persisted": True, "segment": {"id": "seg-1"}}),
        ),
        patch(
            "neos_agent.integrations.livekit_worker.extract_governance_actions",
            new=AsyncMock(
                return_value=[
                    {
                        "mcp_tool_name": "post_share_need",
                        "mcp_arguments": {"domain": "tech", "type": "share", "title": "DevOps help"},
                        "summary": "Post share: DevOps help",
                    }
                ]
            ),
        ),
        patch(
            "neos_agent.integrations.livekit_worker.stage_action_draft",
            new=AsyncMock(
                return_value={
                    "id": "draft-1",
                    "tier": "confirm_required",
                    "status": "pending",
                    "mcp_tool_name": "post_share_need",
                }
            ),
        ),
    ):
        await handle_final_utterance(
            room=FakeRoom(),
            http_client=AsyncMock(),
            speaker=speaker,
            text="I can offer DevOps help for the tech domain.",
            recent_context=[],
        )

    assert len(published) == 2
    assert published[0]["type"] == "transcript_segment"
    assert published[0]["segment_id"] == "seg-1"
    assert published[1]["type"] == "meeting_action_draft"
    assert published[1]["draft"]["status"] == "pending"


def test_meeting_models_classified_in_node_admin_catalog():
    from neos_agent.services.node_admin_catalog import EVIDENCE, WRITABLE

    assert "meeting_sessions" in WRITABLE
    assert "meeting_transcript_segments" in EVIDENCE
    assert "meeting_action_drafts" in EVIDENCE


def test_meeting_webhook_events_registered():
    from neos_agent.services.outbound_webhooks import WEBHOOK_EVENT_CATALOG

    assert {"meeting.started", "meeting.ended", "meeting.action_executed"} <= WEBHOOK_EVENT_CATALOG


def test_ics_invite_and_recap_email_rendering():
    from neos_agent.services.meet_mail import build_meeting_recap_email, render_event_ics_invite

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ev_id = uuid.uuid4()
    eco_id = uuid.uuid4()
    event = GovernanceEvent(
        id=ev_id,
        ecosystem_id=eco_id,
        title="Circle Consent Call",
        description="Review treasury proposal",
        start_at=now,
        end_at=now + timedelta(hours=1),
    )
    meeting_url = f"https://neos.example/meetings/{ev_id}"
    ics = render_event_ics_invite(
        event,
        meeting_url=meeting_url,
        attendee_emails=["alice@example.org"],
    )
    assert "BEGIN:VCALENDAR" in ics
    assert "METHOD:REQUEST" in ics
    assert f"URL:{meeting_url}" in ics
    assert "ATTENDEE;" in ics and "mailto:alice@example.org" in ics

    ms = MeetingSession(
        id=uuid.uuid4(),
        event_id=ev_id,
        ecosystem_id=eco_id,
        livekit_room_name="neos-room-1",
        transcript_enabled=True,
    )
    seg = MeetingTranscriptSegment(
        id=uuid.uuid4(),
        meeting_session_id=ms.id,
        sequence_num=1,
        speaker_name="Amina",
        text="Let us ratify the shared budget.",
    )
    draft = MeetingActionDraft(
        id=uuid.uuid4(),
        meeting_session_id=ms.id,
        ecosystem_id=eco_id,
        target_user_id=uuid.uuid4(),
        tier="confirm_required",
        mcp_tool_name="post_share_need",
        mcp_arguments={},
        summary="Post share: Treasury spreadsheet",
        source_segment_ids=[str(seg.id)],
        status="executed",
        result_payload={"audit_event_id": "aud-123"},
    )
    subject, text_body, html_body = build_meeting_recap_email(
        event, ms, [seg], [draft], meeting_url=meeting_url
    )
    assert "Circle Consent Call" in subject
    assert "Let us ratify the shared budget." in text_body
    assert "Post share: Treasury spreadsheet" in text_body
    assert "aud-123" in html_body


def test_fast_voice_command_parser():
    from neos_agent.services.meet_voice import parse_fast_voice_command

    eco = str(uuid.uuid4())
    dom = parse_fast_voice_command("Hey NEOS, create domain Treasury with purpose managing shared funds", ecosystem_id=eco)
    assert len(dom) == 1 and dom[0]["mcp_tool_name"] == "create_domain"
    assert dom[0]["mcp_arguments"]["name"] == "Treasury"

    aud = parse_fast_voice_command("run governance audit on Q4 consent", ecosystem_id=eco)
    assert len(aud) == 1 and aud[0]["mcp_tool_name"] == "create_governance_health_audit"

    node_aud = parse_fast_voice_command("show node admin audit", ecosystem_id=eco)
    assert len(node_aud) == 1 and node_aud[0]["mcp_tool_name"] == "list_node_admin_audit"

    act = parse_fast_voice_command("move proposal prop 42 to consent", ecosystem_id=eco)
    assert len(act) == 1 and act[0]["mcp_tool_name"] == "transition_proposal"
    assert act[0]["mcp_arguments"]["proposal_id"] == "PROP-42"
    assert act[0]["mcp_arguments"]["status"] == "consent"

    join = parse_fast_voice_command("join this ecosystem", ecosystem_id=eco)
    assert len(join) == 1 and join[0]["mcp_tool_name"] == "join_ecosystem"
