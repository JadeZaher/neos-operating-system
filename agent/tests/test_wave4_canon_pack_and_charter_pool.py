"""Wave 4 flow tests: OmniOne Canon Pack import & Multi-Ecosystem 9-Section Circle Charter + Pool Canvas.

Tests exercise real HTTP flows through `charter_pool_api_bp` and real async SQLite
sessions (no internal service mocks), verifying:
1. OmniOne canon pack import (72 agreements, 47 companion walkthrough notes, 14 ETHOS
   domains + starting 9-section primary charters, ecosystem isolation, proposal-agreement
   preservation on re-import, immutable DecisionRecord, lock_direct_agreement_edits).
2. 9-section completeness % and 4-choice-section Match % across Pool drafts vs Primary.
3. Closed side-door invariant on Pool join petition acceptance (never elevates
   Member.current_status or bypasses ecosystem join gates).
4. Steward 3-way section merge and Primary Charter promotion.
5. Official Charter Lock (403 on structural edits) vs audited `next_steps` operational
   exception + per-solution mark toggle for charter members.
6. Self-contained offline JSON and XSS-sanitized standalone HTML export.
"""
from __future__ import annotations

import uuid
from datetime import date

import pytest
import pytest_asyncio
from sanic import Sanic
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import neos_agent.db.course_models  # noqa: F401 — register course/quiz tables for Base.metadata
from neos_agent.api.charter_pool import charter_pool_api_bp
from neos_agent.api.errors import register_api_errors
from neos_agent.db.models import (
    Agreement,
    AgreementVersion,
    Base,
    CircleCharter,
    CircleCharterMember,
    DecisionRecord,
    Domain,
    Ecosystem,
    Member,
    User,
)
from neos_agent.services.charter_pool import (
    LOCKED_ERROR_MESSAGE,
    compute_charter_completeness,
    compute_charter_match_pct,
)


@pytest_asyncio.fixture
async def wave4_env():
    """Spin up an isolated in-memory SQLite DB + Sanic app mounting charter_pool_api_bp."""
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    eco_a_id = uuid.uuid4()
    eco_b_id = uuid.uuid4()

    user_steward_a_id = uuid.uuid4()
    user_member_a_id = uuid.uuid4()
    user_prospective_a_id = uuid.uuid4()
    user_outsider_a_id = uuid.uuid4()
    user_steward_b_id = uuid.uuid4()

    member_steward_a_id = uuid.uuid4()
    member_active_a_id = uuid.uuid4()
    member_prospective_a_id = uuid.uuid4()
    member_outsider_a_id = uuid.uuid4()
    member_steward_b_id = uuid.uuid4()

    async with session_factory() as session:
        session.add_all(
            [
                Ecosystem(id=eco_a_id, name="Ecosystem Alpha", status="active"),
                Ecosystem(id=eco_b_id, name="Ecosystem Beta", status="active"),
                User(id=user_steward_a_id, display_name="Lani Steward"),
                User(id=user_member_a_id, display_name="Kai Builder"),
                User(id=user_prospective_a_id, display_name="Nova Newcomer"),
                User(id=user_outsider_a_id, display_name="Milo Peer"),
                User(id=user_steward_b_id, display_name="Zara BetaSteward"),
            ]
        )
        await session.flush()

        session.add_all(
            [
                Member(
                    id=member_steward_a_id,
                    ecosystem_id=eco_a_id,
                    user_id=user_steward_a_id,
                    member_id="ALPHA-001",
                    display_name="Lani Steward",
                    current_status="active",
                    role="admin",
                    profile="co_creator",
                ),
                Member(
                    id=member_active_a_id,
                    ecosystem_id=eco_a_id,
                    user_id=user_member_a_id,
                    member_id="ALPHA-002",
                    display_name="Kai Builder",
                    current_status="active",
                    role="user",
                    profile="builder",
                ),
                Member(
                    id=member_prospective_a_id,
                    ecosystem_id=eco_a_id,
                    user_id=user_prospective_a_id,
                    member_id="ALPHA-003",
                    display_name="Nova Newcomer",
                    current_status="prospective",
                    role="user",
                    profile="townhall",
                ),
                Member(
                    id=member_outsider_a_id,
                    ecosystem_id=eco_a_id,
                    user_id=user_outsider_a_id,
                    member_id="ALPHA-004",
                    display_name="Milo Peer",
                    current_status="active",
                    role="user",
                    profile="townhall",
                ),
                Member(
                    id=member_steward_b_id,
                    ecosystem_id=eco_b_id,
                    user_id=user_steward_b_id,
                    member_id="BETA-001",
                    display_name="Zara BetaSteward",
                    current_status="active",
                    role="owner",
                    profile="co_creator",
                ),
            ]
        )
        await session.commit()

    app = Sanic(f"wave4-test-{uuid.uuid4().hex[:8]}")
    app.ctx.db = session_factory
    register_api_errors(app)
    app.blueprint(charter_pool_api_bp)

    @app.on_request
    async def attach_test_actor(request):
        uid_header = request.headers.get("x-test-user-id")
        if not uid_header:
            return
        uid = uuid.UUID(uid_header)
        async with session_factory() as s:
            user = await s.get(User, uid)
            members = (
                await s.scalars(select(Member).where(Member.user_id == uid))
            ).all()
            request.ctx.user = user
            request.ctx.member = members[0] if members else None
            active_ecos = [m.ecosystem_id for m in members if m.current_status == "active"]
            request.ctx.authorized_ecosystem_ids = active_ecos
            request.ctx.selected_ecosystem_ids = active_ecos

    yield {
        "app": app,
        "session_factory": session_factory,
        "eco_a_id": eco_a_id,
        "eco_b_id": eco_b_id,
        "users": {
            "steward_a": str(user_steward_a_id),
            "member_a": str(user_member_a_id),
            "prospective_a": str(user_prospective_a_id),
            "outsider_a": str(user_outsider_a_id),
            "steward_b": str(user_steward_b_id),
        },
        "members": {
            "steward_a": member_steward_a_id,
            "member_a": member_active_a_id,
            "prospective_a": member_prospective_a_id,
            "outsider_a": member_outsider_a_id,
            "steward_b": member_steward_b_id,
        },
    }

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def _headers(user_id: str) -> dict[str, str]:
    return {"x-test-user-id": user_id}


@pytest.mark.asyncio
async def test_omnione_canon_pack_import_isolation_and_idempotency(wave4_env):
    """Importing 'omnione' loads all 72 agreements + 47 notes + 14 domains/charters into
    Ecosystem A, leaves Ecosystem B untouched, and preserves proposal agreements on re-import."""
    app = wave4_env["app"]
    sf = wave4_env["session_factory"]
    eco_a_id = wave4_env["eco_a_id"]
    eco_b_id = wave4_env["eco_b_id"]
    steward_a = wave4_env["users"]["steward_a"]
    member_a = wave4_env["users"]["member_a"]

    # 1. Catalog lists the real OmniOne Canon Pack counts.
    _, resp = await app.asgi_client.get(
        "/api/v1/charters/canon-packs",
        headers=_headers(member_a),
    )
    assert resp.status == 200
    packs = resp.json["canon_packs"]
    assert len(packs) == 1
    omni = packs[0]
    assert omni["slug"] == "omnione"
    assert omni["agreement_count"] == 72
    assert omni["walkthrough_note_count"] == 47
    assert omni["ethos_team_count"] == 14
    assert omni["solution_count"] == 45

    # 2. Non-steward cannot import a canon pack (403).
    _, resp = await app.asgi_client.post(
        "/api/v1/charters/canon-packs/omnione/import",
        headers=_headers(member_a),
        json={"ecosystem_id": str(eco_a_id), "lock_agreements": True},
    )
    assert resp.status == 403

    # 3. Steward imports OmniOne into Ecosystem A.
    _, resp = await app.asgi_client.post(
        "/api/v1/charters/canon-packs/omnione/import",
        headers=_headers(steward_a),
        json={"ecosystem_id": str(eco_a_id), "lock_agreements": True},
    )
    assert resp.status == 201
    result = resp.json
    assert result["agreements_created"] == 72
    assert result["agreements_updated"] == 0
    assert result["domains_created"] == 14
    assert result["charters_created"] == 14
    assert result["lock_direct_agreement_edits"] is True
    assert result["decision_record_id"]

    async with sf() as session:
        # Verify Ecosystem A agreements, versions, and 47 walkthrough notes.
        eco_a_agreements = (
            await session.scalars(
                select(Agreement).where(Agreement.ecosystem_id == eco_a_id)
            )
        ).all()
        assert len(eco_a_agreements) == 72
        assert all(a.canon_pack_slug == "omnione" for a in eco_a_agreements)
        notes_count = sum(1 for a in eco_a_agreements if a.plain_summary)
        assert notes_count == 47

        v1_count = await session.scalar(
            select(func.count(AgreementVersion.id))
            .join(Agreement, Agreement.id == AgreementVersion.agreement_id)
            .where(
                Agreement.ecosystem_id == eco_a_id,
                AgreementVersion.version == "1.0",
            )
        )
        assert v1_count == 72

        # Verify 14 ETHOS domains including nested sub-teams under system-overview-coordination.
        eco_a_domains = (
            await session.scalars(
                select(Domain).where(Domain.ecosystem_id == eco_a_id)
            )
        ).all()
        assert len(eco_a_domains) == 14
        dom_by_slug = {d.domain_id: d for d in eco_a_domains}
        coord = dom_by_slug["system-overview-coordination"]
        assert dom_by_slug["marketing-content"].parent_domain_id == coord.id
        assert dom_by_slug["tech-development"].parent_domain_id == coord.id
        total_solutions = sum(
            len((d.elements or {}).get("solutions") or []) for d in eco_a_domains
        )
        assert total_solutions == 45

        # Verify 14 primary circle charters.
        eco_a_charters = (
            await session.scalars(
                select(CircleCharter).where(
                    CircleCharter.ecosystem_id == eco_a_id,
                    CircleCharter.is_primary.is_(True),
                )
            )
        ).all()
        assert len(eco_a_charters) == 14

        # Verify Ecosystem A flags + DecisionRecord.
        eco_a = await session.get(Ecosystem, eco_a_id)
        assert eco_a.lock_direct_agreement_edits is True
        assert eco_a.canon_pack_slug == "omnione"
        dec = await session.get(DecisionRecord, uuid.UUID(result["decision_record_id"]))
        assert dec is not None
        assert dec.ecosystem_id == eco_a_id
        assert dec.artifact_type == "canon_pack_import"

        # Verify Ecosystem B is completely untouched.
        eco_b = await session.get(Ecosystem, eco_b_id)
        assert eco_b.lock_direct_agreement_edits is False
        assert eco_b.canon_pack_slug is None
        eco_b_agr_count = await session.scalar(
            select(func.count(Agreement.id)).where(Agreement.ecosystem_id == eco_b_id)
        )
        eco_b_dom_count = await session.scalar(
            select(func.count(Domain.id)).where(Domain.ecosystem_id == eco_b_id)
        )
        eco_b_ch_count = await session.scalar(
            select(func.count(CircleCharter.id)).where(CircleCharter.ecosystem_id == eco_b_id)
        )
        assert eco_b_agr_count == 0
        assert eco_b_dom_count == 0
        assert eco_b_ch_count == 0

        # 4. Add a proposal-created agreement in Ecosystem A, then re-import -> must be preserved!
        custom_agr = Agreement(
            id=uuid.uuid4(),
            ecosystem_id=eco_a_id,
            agreement_id="PROP-LOCAL-2026-001",
            type="space",
            title="Local Community Kitchen Agreement",
            version="1.0",
            status="active",
            proposer="Kai Builder",
            text="Keep the local kitchen clean after every shared meal.",
            created_date=date.today(),
        )
        session.add(custom_agr)
        await session.commit()

    _, resp2 = await app.asgi_client.post(
        "/api/v1/charters/canon-packs/omnione/import",
        headers=_headers(steward_a),
        json={"ecosystem_id": str(eco_a_id), "lock_agreements": True},
    )
    assert resp2.status == 201
    assert resp2.json["agreements_created"] == 0
    assert resp2.json["agreements_updated"] == 72
    assert resp2.json["domains_created"] == 0
    assert resp2.json["charters_created"] == 0

    async with sf() as session:
        total_agrs = await session.scalar(
            select(func.count(Agreement.id)).where(Agreement.ecosystem_id == eco_a_id)
        )
        assert total_agrs == 73
        preserved = await session.scalar(
            select(Agreement).where(
                Agreement.ecosystem_id == eco_a_id,
                Agreement.agreement_id == "PROP-LOCAL-2026-001",
            )
        )
        assert preserved is not None
        assert preserved.title == "Local Community Kitchen Agreement"
        # No duplicate AgreementVersion rows created on re-import.
        v1_count_after = await session.scalar(
            select(func.count(AgreementVersion.id))
            .join(Agreement, Agreement.id == AgreementVersion.agreement_id)
            .where(
                Agreement.ecosystem_id == eco_a_id,
                AgreementVersion.version == "1.0",
            )
        )
        assert v1_count_after == 72


@pytest.mark.asyncio
async def test_pool_match_pct_closed_side_door_petition_and_3way_merge(wave4_env):
    """Verify Pool draft Match %, ecosystem scoping, closed side-door petition invariant,
    steward 3-way section merge, and promotion to Primary Charter."""
    app = wave4_env["app"]
    sf = wave4_env["session_factory"]
    eco_a_id = wave4_env["eco_a_id"]
    steward_a = wave4_env["users"]["steward_a"]
    member_a = wave4_env["users"]["member_a"]
    prospective_a = wave4_env["users"]["prospective_a"]
    steward_b = wave4_env["users"]["steward_b"]

    # Import OmniOne canon into Ecosystem A to get real Primary Charters.
    _, imp = await app.asgi_client.post(
        "/api/v1/charters/canon-packs/omnione/import",
        headers=_headers(steward_a),
        json={"ecosystem_id": str(eco_a_id)},
    )
    assert imp.status == 201

    async with sf() as session:
        wt_domain = await session.scalar(
            select(Domain).where(
                Domain.ecosystem_id == eco_a_id,
                Domain.domain_id == "working-together",
            )
        )
        assert wt_domain is not None
        wt_primary = await session.scalar(
            select(CircleCharter).where(
                CircleCharter.ecosystem_id == eco_a_id,
                CircleCharter.domain_id == wt_domain.id,
                CircleCharter.is_primary.is_(True),
            )
        )
        assert wt_primary is not None
        wt_domain_id = str(wt_domain.id)
        wt_primary_id = str(wt_primary.id)

    # Create a Pool draft matching 3 of 4 choice sections of Working Together (A, A, A, C) -> pick (A, A, A, A).
    draft_sections = {
        "vision_mission": {"output_text": "Connect regional circles via BEAM."},
        "values_and_principles": {"output_text": "Integrity & Honor, Transparency & Truth"},
        "scope": {"output_text": "First 5 regional partner organizations."},
        "agreement_fields": {"choice_key": "AGREEMENTS_ACCOUNTABILITY_A", "output_text": "Privately first"},
        "roles_and_teams": {"choice_key": "ROLES_PROCESS_ONLY", "output_text": "Full process"},
        "funds_and_distribution": {"choice_key": "FUNDS_COLLAB_BASIC_NEEDS", "output_text": "Basic needs first"},
        "marketing_and_sharing": {"choice_key": "MARKETING_COLLAB_TRANSPARENT", "output_text": "Open by default"},
        "next_steps": {"output_text": "Host alignment call by week 2."},
        "coherency_with_collective": {"output_text": "Hand off legal templates to Legal & Lawful."},
    }
    assert compute_charter_completeness(draft_sections) == 100

    _, create_resp = await app.asgi_client.post(
        "/api/v1/charters/",
        headers=_headers(member_a),
        json={
            "ecosystem_id": str(eco_a_id),
            "domain_id": wt_domain_id,
            "title": "Kai's Working Together Pool Draft",
            "sections": draft_sections,
            "required_badges": ["co-creator", "beam-steward"],
            "joining_note": "Bring experience facilitating cross-org calls.",
        },
    )
    assert create_resp.status == 201
    draft = create_resp.json["charter"]
    assert draft["completeness"] == 100
    assert draft["match_pct"] == 75
    assert draft["match_detail"]["mismatched_sections"] == ["marketing_and_sharing"]
    assert draft["required_badges"] == ["co-creator", "beam-steward"]
    assert draft["joining_note"] == "Bring experience facilitating cross-org calls."
    assert compute_charter_match_pct(draft_sections, wt_primary.sections) == 75

    # Cross-ecosystem isolation: Ecosystem B steward cannot read Ecosystem A's draft (404).
    _, cross_resp = await app.asgi_client.get(
        f"/api/v1/charters/{draft['id']}",
        headers=_headers(steward_b),
    )
    assert cross_resp.status == 404

    # Closed side-door invariant: prospective member petitions to join Kai's Pool draft.
    _, pet_resp = await app.asgi_client.post(
        f"/api/v1/charters/{draft['id']}/petitions",
        headers=_headers(prospective_a),
        json={"message": "Excited to join while completing ecosystem onboarding."},
    )
    assert pet_resp.status == 201
    petition_id = pet_resp.json["petition"]["id"]

    # Kai (author of the Pool draft) accepts the petition.
    _, rev_resp = await app.asgi_client.post(
        f"/api/v1/charters/petitions/{petition_id}/review",
        headers=_headers(member_a),
        json={"decision": "accept"},
    )
    assert rev_resp.status == 200
    assert rev_resp.json["petition"]["status"] == "accepted"

    async with sf() as session:
        # Petitioner IS added as CircleCharterMember...
        cm = await session.scalar(
            select(CircleCharterMember).where(
                CircleCharterMember.charter_id == uuid.UUID(draft["id"]),
                CircleCharterMember.member_id == wave4_env["members"]["prospective_a"],
            )
        )
        assert cm is not None
        # ...but Member.current_status MUST remain 'prospective' (no join-gate bypass!).
        prosp_member = await session.get(Member, wave4_env["members"]["prospective_a"])
        assert prosp_member.current_status == "prospective"
        assert prosp_member.role == "user"

    # Steward 3-way section merge: Kai petitions Primary Charter with his draft as source.
    _, pet2_resp = await app.asgi_client.post(
        f"/api/v1/charters/{wt_primary_id}/petitions",
        headers=_headers(member_a),
        json={
            "source_charter_id": draft["id"],
            "message": "Proposing our scope and next steps for Working Together.",
        },
    )
    assert pet2_resp.status == 201
    pet2_id = pet2_resp.json["petition"]["id"]

    # Non-steward cannot execute 3-way merge (403).
    _, forbidden_merge = await app.asgi_client.post(
        f"/api/v1/charters/petitions/{pet2_id}/merge",
        headers=_headers(member_a),
        json={"section_picks": {"scope": "source"}},
    )
    assert forbidden_merge.status == 403

    # Steward executes 3-way merge: target + source + custom override.
    _, merge_resp = await app.asgi_client.post(
        f"/api/v1/charters/petitions/{pet2_id}/merge",
        headers=_headers(steward_a),
        json={
            "section_picks": {
                "scope": "source",
                "marketing_and_sharing": "target",
                "next_steps": "custom",
            },
            "custom_overrides": {
                "next_steps": {"output_text": "1. Ratify BEAM pilot by week 3."},
            },
        },
    )
    assert merge_resp.status == 200
    merged = merge_resp.json["charter"]
    assert merged["sections"]["scope"]["output_text"] == "First 5 regional partner organizations."
    assert merged["sections"]["marketing_and_sharing"]["choice_key"] == "MARKETING_COLLAB_COORDINATED"
    assert merged["sections"]["next_steps"]["output_text"] == "1. Ratify BEAM pilot by week 3."
    assert len(merged["sections"]["_merge_log"]) == 1
    assert merge_resp.json["petition"]["status"] == "merged"

    # Steward promotes Kai's Pool draft to become the new Primary Charter.
    _, promo_resp = await app.asgi_client.post(
        f"/api/v1/charters/{draft['id']}/promote",
        headers=_headers(steward_a),
    )
    assert promo_resp.status == 200
    assert promo_resp.json["charter"]["is_primary"] is True

    async with sf() as session:
        old_prim = await session.get(CircleCharter, uuid.UUID(wt_primary_id))
        assert old_prim.is_primary is False


@pytest.mark.asyncio
async def test_official_charter_lock_exceptions_and_offline_export(wave4_env):
    """Verify Official Charter Lock returns 403 on structural edits, permits audited
    `next_steps` updates + solution marks for charter members, and exports clean
    JSON and XSS-sanitized standalone HTML."""
    app = wave4_env["app"]
    eco_a_id = wave4_env["eco_a_id"]
    steward_a = wave4_env["users"]["steward_a"]
    member_a = wave4_env["users"]["member_a"]
    outsider_a = wave4_env["users"]["outsider_a"]

    # Kai creates a charter (so Kai is a CircleCharterMember with role="author").
    _, create_resp = await app.asgi_client.post(
        "/api/v1/charters/",
        headers=_headers(member_a),
        json={
            "ecosystem_id": str(eco_a_id),
            "title": "Living Centers Synergy Hub Charter",
            "joining_note": 'Welcome! <script>alert("xss")</script>',
            "sections": {
                "vision_mission": {"output_text": "Grow regenerative Synergy Hubs."},
                "scope": {"output_text": "First hub, up to 6 residents."},
                "next_steps": {"output_text": "1. Weekly alignment call."},
            },
        },
    )
    assert create_resp.status == 201
    charter_id = create_resp.json["charter"]["id"]

    # Non-steward cannot lock (403).
    _, bad_lock = await app.asgi_client.post(
        f"/api/v1/charters/{charter_id}/lock",
        headers=_headers(member_a),
    )
    assert bad_lock.status == 403

    # Steward locks the charter as Official.
    _, lock_resp = await app.asgi_client.post(
        f"/api/v1/charters/{charter_id}/lock",
        headers=_headers(steward_a),
    )
    assert lock_resp.status == 200
    assert lock_resp.json["charter"]["status"] == "official"
    assert lock_resp.json["charter"]["locked_at"] is not None

    # Structural edit (title or scope) fails with 403 even for a steward!
    _, struct_resp = await app.asgi_client.patch(
        f"/api/v1/charters/{charter_id}",
        headers=_headers(steward_a),
        json={"sections": {"scope": {"output_text": "Unilateral scope change"}}},
    )
    assert struct_resp.status == 403
    assert struct_resp.json["error"] == LOCKED_ERROR_MESSAGE

    # Non-member of the official charter cannot update next_steps or mark solutions (403).
    _, outsider_ns = await app.asgi_client.patch(
        f"/api/v1/charters/{charter_id}",
        headers=_headers(outsider_a),
        json={"sections": {"next_steps": {"output_text": "Unauthorized edit"}}},
    )
    assert outsider_ns.status == 403

    _, outsider_mark = await app.asgi_client.post(
        f"/api/v1/charters/{charter_id}/solutions/mark",
        headers=_headers(outsider_a),
        json={"solution_key": "living-centers--synergy-hubs"},
    )
    assert outsider_mark.status == 403

    # Operational exception 1: charter member (Kai) updates next_steps -> audited log appended.
    _, ns_resp = await app.asgi_client.patch(
        f"/api/v1/charters/{charter_id}",
        headers=_headers(member_a),
        json={
            "sections": {"next_steps": {"output_text": "1. Finalize lease by week 4."}},
            "next_steps_summary": "Updated lease milestone to week 4",
        },
    )
    assert ns_resp.status == 200
    updated_sections = ns_resp.json["charter"]["sections"]
    assert updated_sections["next_steps"]["output_text"] == "1. Finalize lease by week 4."
    log = updated_sections["_next_steps_log"]
    assert len(log) == 1
    assert log[0]["by_member_id"] == str(wave4_env["members"]["member_a"])
    assert log[0]["by_name"] == "Kai Builder"
    assert log[0]["summary"] == "Updated lease milestone to week 4"
    assert log[0]["at"]

    # Operational exception 2: charter member (Kai) toggles solution mark on locked charter.
    _, mark_on = await app.asgi_client.post(
        f"/api/v1/charters/{charter_id}/solutions/mark",
        headers=_headers(member_a),
        json={"solution_key": "living-centers--synergy-hubs"},
    )
    assert mark_on.status == 200
    assert mark_on.json["marked"] is True
    assert mark_on.json["total_marks"] == 1

    _, mark_off = await app.asgi_client.post(
        f"/api/v1/charters/{charter_id}/solutions/mark",
        headers=_headers(member_a),
        json={"solution_key": "living-centers--synergy-hubs"},
    )
    assert mark_off.status == 200
    assert mark_off.json["marked"] is False
    assert mark_off.json["total_marks"] == 0

    # Offline export: JSON format.
    _, exp_json = await app.asgi_client.get(
        f"/api/v1/charters/{charter_id}/export?format=json",
        headers=_headers(member_a),
    )
    assert exp_json.status == 200
    assert exp_json.json["format"] == "neos.circle_charter.v1"
    assert len(exp_json.json["chapters"]) == 4
    assert len(exp_json.json["next_steps_log"]) == 1

    # Offline export: sanitized standalone HTML format (XSS payload escaped).
    _, exp_html = await app.asgi_client.get(
        f"/api/v1/charters/{charter_id}/export?format=html",
        headers=_headers(member_a),
    )
    assert exp_html.status == 200
    body = exp_html.text
    assert "<!DOCTYPE html>" in body
    assert "Living Centers Synergy Hub Charter" in body
    assert "Updated lease milestone to week 4" in body
    assert "<script>" not in body
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in body
