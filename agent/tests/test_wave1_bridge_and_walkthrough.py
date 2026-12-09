"""Wave 1 flow tests: Bridge Rooms connector, quarantine, key-bound onboarding, MCP out-of-band gate, and Yes/Let's Talk walkthrough."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from sanic import Sanic
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from neos_agent import mcp_server
from neos_agent.agent import governance_tools
from neos_agent.api.bridge import bridge_api_bp
from neos_agent.api.errors import register_api_errors
from neos_agent.api.onboarding import onboarding_api_bp
from neos_agent.api.rooms import rooms_api_bp
from neos_agent.auth.did import (
    did_key_jwk_thumbprint,
    normalize_p256_low_s,
    p256_public_bytes_to_did_key,
)
from neos_agent.auth.ecosystem_scope import EcosystemScope
from neos_agent.db.models import (
    AgentToken,
    Agreement,
    AgreementRequirement,
    AuthSession,
    Base,
    BridgeNoticeOutbox,
    CircleMembership,
    Domain,
    Ecosystem,
    EcosystemBridgeLink,
    Member,
    NotificationContact,
    Proposal,
    User,
    UserDeviceKey,
)
from neos_agent.services import bridge_client
from neos_agent.services.bridge_link import (
    drain_bridge_notice_outbox,
    hash_token,
    register_bridge_hooks,
    verify_signature,
)
from neos_agent.services.bridge_onboarding import canonical_handoff_claim_message
from neos_agent.services.fingerprint import generate_fingerprint
from neos_agent.services.route_facts import build_route_facts


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest_asyncio.fixture
async def wave1_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    app = Sanic(f"wave1-test-{uuid.uuid4().hex[:8]}")
    app.ctx.db = session_factory
    register_api_errors(app)
    app.blueprint(rooms_api_bp)
    app.blueprint(bridge_api_bp)
    app.blueprint(onboarding_api_bp)

    @app.on_request
    async def _inject_test_auth(request):
        uid_hdr = request.headers.get("x-test-user-id")
        if not uid_hdr:
            return
        uid = uuid.UUID(uid_hdr)
        async with session_factory() as s:
            user = await s.get(User, uid)
            members = (await s.execute(select(Member).where(Member.user_id == uid))).scalars().all()
            eco_ids = [m.ecosystem_id for m in members if m.current_status == "active"]
            ecos = (
                (await s.execute(select(Ecosystem).where(Ecosystem.id.in_(eco_ids)))).scalars().all()
                if eco_ids
                else []
            )
            request.ctx.user = user
            request.ctx.member = members[0] if members else None
            request.ctx.authorized_ecosystem_ids = eco_ids
            request.ctx.ecosystem_scope = EcosystemScope.from_ecosystems(ecos, eco_ids)

    mcp_server.bind_session_factory(session_factory)
    register_bridge_hooks()

    yield app, session_factory

    mcp_server.bind_session_factory(None)
    bridge_client.set_bridge_http_client_factory(None)
    await engine.dispose()


async def _seed_user_and_member(
    session: AsyncSession,
    *,
    eco: Ecosystem,
    name: str,
    role: str = "user",
    status: str = "active",
    did_suffix: str | None = None,
) -> tuple[User, Member]:
    suffix = did_suffix or uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        did=f"did:key:z6Mk{suffix}",
        display_name=name,
    )
    session.add(user)
    await session.flush()
    member = Member(
        id=uuid.uuid4(),
        ecosystem_id=eco.id,
        user_id=user.id,
        member_id=f"MEM-{suffix[:8].upper()}",
        display_name=name,
        current_status=status,
        role=role,
    )
    session.add(member)
    await session.flush()
    return user, member


async def _mint_mcp_ctx(session: AsyncSession, user: User):
    now = datetime.now(timezone.utc)
    auth_sess = AuthSession(
        id=uuid.uuid4(),
        user_id=user.id,
        expires_at=now + timedelta(hours=2),
    )
    session.add(auth_sess)
    await session.flush()
    raw_token = f"neos_agt_{uuid.uuid4().hex}"
    agent_token = AgentToken(
        id=uuid.uuid4(),
        user_id=user.id,
        auth_session_id=auth_sess.id,
        label="test-agent",
        token_hash=hash_token(raw_token),
        expires_at=now + timedelta(hours=2),
    )
    session.add(agent_token)
    await session.commit()
    req = SimpleNamespace(headers={"authorization": f"Bearer {raw_token}"})
    return SimpleNamespace(request_context=SimpleNamespace(request=req))


@pytest.mark.asyncio
async def test_anonymous_room_draft_quarantine_acceptance_and_signed_outbox(wave1_env):
    app, sf = wave1_env
    async with sf() as s:
        eco = Ecosystem(id=uuid.uuid4(), name="Alpha Eco", status="active", visibility="public")
        s.add(eco)
        await s.flush()
        steward_u, steward_m = await _seed_user_and_member(s, eco=eco, name="Steward Sam", role="admin")
        author_u, author_m = await _seed_user_and_member(s, eco=eco, name="Anon Alice", role="user")
        peer_u, peer_m = await _seed_user_and_member(s, eco=eco, name="Peer Bob", role="user")
        dom = Domain(
            id=uuid.uuid4(),
            ecosystem_id=eco.id,
            domain_id="DOM-KITCHEN",
            name="Kitchen Circle",
            status="active",
        )
        s.add(dom)
        await s.flush()
        s.add(CircleMembership(id=uuid.uuid4(), domain_id=dom.id, member_id=author_m.id, status="active"))
        await s.commit()

    # 1. Steward creates Bridge link
    _, resp = await app.asgi_client.post(
        f"/api/v1/bridge/ecosystems/{eco.id}/links",
        headers={"x-test-user-id": str(steward_u.id)},
        json={
            "name": "Alpha Bridge",
            "bridge_api_url": "https://bridge.alpha.test",
            "notice_url": "https://bridge.alpha.test/notice",
        },
    )
    assert resp.status == 201
    link_data = resp.json
    inbound_token = link_data["inbound_token"]
    signing_secret = link_data["outbound_signing_secret"]

    # 2. Anonymous Tier 0 member (zero email!) opts in & pairs via zero-PII pair code
    _, resp = await app.asgi_client.put(
        "/api/v1/bridge/me/consent",
        headers={"x-test-user-id": str(author_u.id)},
        json={"ecosystem_id": str(eco.id), "allow_room_drafts": True},
    )
    assert resp.status == 200
    assert resp.json["room_actor_ref"].startswith("rm_")

    _, resp = await app.asgi_client.post(
        "/api/v1/bridge/me/pair-code",
        headers={"x-test-user-id": str(author_u.id)},
        json={"ecosystem_id": str(eco.id)},
    )
    assert resp.status == 201
    pair_code = resp.json["pair_code"]

    _, resp = await app.asgi_client.post(
        "/api/v1/rooms/pair",
        headers={"Authorization": f"Bearer {inbound_token}"},
        json={"pair_code": pair_code, "bridge_room_id": "room-kitchen-1"},
    )
    assert resp.status == 200
    room_actor_ref = resp.json["room_actor_ref"]
    assert room_actor_ref.startswith("rm_")

    # 3. Bridge promotes working draft using room_actor_ref + idempotency key + structured fields
    draft_payload = {
        "room_actor_ref": room_actor_ref,
        "idempotency_key": "room-kitchen-1:v3",
        "title": "Compost Schedule Standard",
        "body": "Empty compost bins every Tuesday and Friday at 18:00.",
        "rationale": "Prevents odor and keeps soil inputs steady.",
        "affected_domain": "Kitchen Circle",
        "room": "room-kitchen-1",
        "act_policy": {"min_advice_rounds": 1, "consent_required": True, "test_cases": ["2 weeks clean bins"]},
    }
    _, resp = await app.asgi_client.post(
        "/api/v1/rooms/proposals",
        headers={"Authorization": f"Bearer {inbound_token}"},
        json=draft_payload,
    )
    assert resp.status == 201
    prop_id = resp.json["proposal_id"]
    assert resp.json["quarantined"] is True
    assert resp.json["created"] is True

    # Idempotent replay returns same proposal without creating a duplicate
    _, replay = await app.asgi_client.post(
        "/api/v1/rooms/proposals",
        headers={"Authorization": f"Bearer {inbound_token}"},
        json=draft_payload,
    )
    assert replay.status == 200
    assert replay.json["proposal_id"] == prop_id
    assert replay.json["created"] is False

    # 4. Outbox has draft_received and drains with valid HMAC-SHA256 signature
    delivered: list[tuple[str, bytes, str]] = []

    async def _fake_post(url: str, raw: bytes, sig: str) -> int:
        delivered.append((url, raw, sig))
        return 200

    async with sf() as s:
        counts = await drain_bridge_notice_outbox(s, post=_fake_post)
        await s.commit()
    assert counts["sent"] == 1
    url, raw, sig = delivered[0]
    assert url == "https://bridge.alpha.test/notice"
    assert verify_signature(raw, signing_secret, sig) is True
    assert json.loads(raw)["event"] == "draft_received"

    # 5. Quarantine invisibility: Peer Bob cannot see it via MCP, chat governance_tools, or route_facts
    async with sf() as s:
        peer_ctx = await _mint_mcp_ctx(s, peer_u)
        author_ctx = await _mint_mcp_ctx(s, author_u)

    peer_list = await mcp_server.list_proposals(str(eco.id), peer_ctx)
    assert all(p["id"] != prop_id for p in peer_list)

    with pytest.raises(ValueError, match="not found"):
        await mcp_server.get_proposal_gates(prop_id, peer_ctx)

    author_list = await mcp_server.list_proposals(str(eco.id), author_ctx)
    assert any(p["id"] == prop_id and p["room_quarantined"] is True for p in author_list)

    async with sf() as s:
        peer_search = await governance_tools.search_proposals(
            {}, s, [eco.id], caller_user_id=peer_u.id
        )
        assert all(p["id"] != prop_id for p in peer_search["data"]["proposals"])

        peer_get = await governance_tools.get_proposal(
            {"proposal_id": prop_id}, s, [eco.id], caller_user_id=peer_u.id
        )
        assert peer_get["success"] is False

        peer_facts = await build_route_facts(
            s, {"path": f"/proposals/{prop_id}"}, ecosystem_ids=[eco.id], caller_member_id=peer_m.id
        )
        assert peer_facts == ""

        author_facts = await build_route_facts(
            s, {"path": f"/proposals/{prop_id}"}, ecosystem_ids=[eco.id], caller_member_id=author_m.id
        )
        assert "Compost Schedule Standard" in author_facts
        assert "quarantined room draft" in author_facts

    # 6. Author sees draft in inbox, accepts and opens advice in one step
    _, inbox_resp = await app.asgi_client.get(
        "/api/v1/bridge/me/drafts",
        headers={"x-test-user-id": str(author_u.id)},
    )
    assert inbox_resp.status == 200
    assert len(inbox_resp.json["items"]) == 1

    _, acc_resp = await app.asgi_client.post(
        f"/api/v1/bridge/me/drafts/{prop_id}/accept",
        headers={"x-test-user-id": str(author_u.id)},
        json={"open_advice": True},
    )
    assert acc_resp.status == 200
    assert acc_resp.json["status"] == "advice"
    assert acc_resp.json["room_accepted_at"] is not None

    # Now Peer Bob CAN see it
    peer_list_after = await mcp_server.list_proposals(str(eco.id), peer_ctx)
    assert any(p["id"] == prop_id and p["status"] == "advice" for p in peer_list_after)


@pytest.mark.asyncio
async def test_cross_tenant_isolation_and_ambiguous_email_fail_closed(wave1_env):
    app, sf = wave1_env
    async with sf() as s:
        eco_a = Ecosystem(id=uuid.uuid4(), name="Eco A", status="active", visibility="public")
        eco_b = Ecosystem(id=uuid.uuid4(), name="Eco B", status="active", visibility="public")
        s.add_all([eco_a, eco_b])
        await s.flush()

        steward_a, _ = await _seed_user_and_member(s, eco=eco_a, name="Steward A", role="admin")
        alice_u, alice_m = await _seed_user_and_member(s, eco=eco_a, name="Alice A")
        alice2_u, alice2_m = await _seed_user_and_member(s, eco=eco_a, name="Alice Twin")
        bob_u, bob_m = await _seed_user_and_member(s, eco=eco_b, name="Bob B")

        dom_a = Domain(id=uuid.uuid4(), ecosystem_id=eco_a.id, domain_id="DOM-A", name="Circle A", status="active")
        dom_b = Domain(id=uuid.uuid4(), ecosystem_id=eco_b.id, domain_id="DOM-B", name="Circle B", status="active")
        s.add_all([dom_a, dom_b])
        await s.flush()
        s.add_all([
            CircleMembership(id=uuid.uuid4(), domain_id=dom_a.id, member_id=alice_m.id, status="active"),
            CircleMembership(id=uuid.uuid4(), domain_id=dom_b.id, member_id=bob_m.id, status="active"),
        ])

        agr_a = Agreement(
            id=uuid.uuid4(), ecosystem_id=eco_a.id, agreement_id="AGR-A1", type="charter",
            title="Eco A Charter", version="1.0", status="active", text="Alpha rules",
        )
        agr_b = Agreement(
            id=uuid.uuid4(), ecosystem_id=eco_b.id, agreement_id="AGR-B1", type="charter",
            title="Eco B Charter", version="1.0", status="active", text="Beta rules",
        )
        s.add_all([agr_a, agr_b])

        # Two members in Eco A share the same verified email -> must fail closed!
        now = _utcnow()
        for u in (alice_u, alice2_u):
            s.add(NotificationContact(
                id=uuid.uuid4(),
                user_id=u.id,
                channel="email",
                destination="shared@example.org",
                destination_hash=hash_token("shared@example.org"),
                verified_at=now,
            ))
        await s.commit()

    _, resp = await app.asgi_client.post(
        f"/api/v1/bridge/ecosystems/{eco_a.id}/links",
        headers={"x-test-user-id": str(steward_a.id)},
        json={"name": "Link A", "bridge_api_url": "https://bridge.a.test"},
    )
    assert resp.status == 201
    token_a = resp.json["inbound_token"]

    # Opt in Alice (Eco A) and Bob (Eco B)
    _, r_alice = await app.asgi_client.put(
        "/api/v1/bridge/me/consent",
        headers={"x-test-user-id": str(alice_u.id)},
        json={"ecosystem_id": str(eco_a.id), "allow_room_drafts": True},
    )
    _, r_bob = await app.asgi_client.put(
        "/api/v1/bridge/me/consent",
        headers={"x-test-user-id": str(bob_u.id)},
        json={"ecosystem_id": str(eco_b.id), "allow_room_drafts": True},
    )
    bob_ref = r_bob.json["room_actor_ref"]
    alice_ref = r_alice.json["room_actor_ref"]

    # GET /rooms/teams for Eco A: only Circle A + Alice, zero Eco B, zero raw DIDs
    _, teams_resp = await app.asgi_client.get(
        "/api/v1/rooms/teams",
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert teams_resp.status == 200
    team_names = [t["team"] for t in teams_resp.json["teams"]]
    assert team_names == ["Circle A"]
    person = teams_resp.json["teams"][0]["people"][0]
    assert person["room_actor_ref"] == alice_ref
    assert "did" not in person
    assert "email" not in person

    # GET /rooms/agreements for Eco A: only Eco A Charter
    _, agr_resp = await app.asgi_client.get(
        "/api/v1/rooms/agreements",
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert agr_resp.status == 200
    assert [a["title"] for a in agr_resp.json["agreements"]] == ["Eco A Charter"]

    # Eco A link rejects Bob's room_actor_ref from Eco B
    _, cross_resp = await app.asgi_client.post(
        "/api/v1/rooms/proposals",
        headers={"Authorization": f"Bearer {token_a}"},
        json={"room_actor_ref": bob_ref, "title": "Cross leak", "body": "Nope"},
    )
    assert cross_resp.status == 403

    # Eco A link rejects amends_agreement_id from Eco B
    _, cross_agr_resp = await app.asgi_client.post(
        "/api/v1/rooms/proposals",
        headers={"Authorization": f"Bearer {token_a}"},
        json={
            "room_actor_ref": alice_ref,
            "title": "Bad ref",
            "body": "Trying to amend Eco B",
            "amends_agreement_id": str(agr_b.id),
        },
    )
    assert cross_agr_resp.status == 400

    # Ambiguous email fallback fails closed
    _, amb_resp = await app.asgi_client.post(
        "/api/v1/rooms/proposals",
        headers={"Authorization": f"Bearer {token_a}"},
        json={"person_email": "shared@example.org", "title": "Ambiguous", "body": "Fail closed"},
    )
    assert amb_resp.status == 403
    assert amb_resp.json["code"] == "ambiguous"


@pytest.mark.asyncio
async def test_key_bound_handoff_into_private_ecosystem_and_lets_talk_walkthrough(wave1_env):
    app, sf = wave1_env

    # Generate a real P-256 device keypair for Newcomer Kai and a separate keypair for an attacker
    kai_priv = ec.generate_private_key(ec.SECP256R1())
    kai_pub_compressed = kai_priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.CompressedPoint,
    )
    kai_did = p256_public_bytes_to_did_key(kai_pub_compressed)
    kai_thumbprint = did_key_jwk_thumbprint(kai_did)

    attacker_priv = ec.generate_private_key(ec.SECP256R1())
    attacker_pub_compressed = attacker_priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.CompressedPoint,
    )
    attacker_did = p256_public_bytes_to_did_key(attacker_pub_compressed)

    def _sign_p256_low_s_hex(priv: ec.EllipticCurvePrivateKey, message: str) -> str:
        der = priv.sign(message.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
        r, s_val = asym_utils.decode_dss_signature(der)
        raw64 = r.to_bytes(32, "big") + s_val.to_bytes(32, "big")
        return normalize_p256_low_s(raw64).hex()

    async with sf() as s:
        eco = Ecosystem(id=uuid.uuid4(), name="Private Sanctuary", status="active", visibility="private")
        s.add(eco)
        await s.flush()
        steward_u, _ = await _seed_user_and_member(s, eco=eco, name="Steward Nora", role="admin")
        newcomer_u = User(id=uuid.uuid4(), did=kai_did, display_name="Newcomer Kai")
        attacker_u = User(id=uuid.uuid4(), did=attacker_did, display_name="Attacker Eve")
        s.add_all([newcomer_u, attacker_u])
        await s.flush()
        s.add(
            UserDeviceKey(
                id=uuid.uuid4(),
                user_id=newcomer_u.id,
                key_did=kai_did,
                key_alg="p256",
                label="Kai Browser Key",
            )
        )
        s.add(
            UserDeviceKey(
                id=uuid.uuid4(),
                user_id=attacker_u.id,
                key_did=attacker_did,
                key_alg="p256",
                label="Eve Browser Key",
            )
        )

        # Required ecosystem agreement with plain_summary so join_gates puts newcomer into pending_consent
        agr = Agreement(
            id=uuid.uuid4(),
            ecosystem_id=eco.id,
            agreement_id="AGR-PRIV-1",
            type="charter",
            title="Sanctuary Covenant",
            version="1.0",
            status="active",
            text="Full covenant text...",
            plain_summary="Be kind, honor privacy, and resolve conflicts through dialogue.",
            requires_explicit_consent=True,
            prerequisite_scopes=["ecosystem"],
            alignment_points=10,
        )
        s.add(agr)
        await s.flush()
        s.add(AgreementRequirement(
            id=uuid.uuid4(),
            agreement_id=agr.id,
            target_kind="ecosystem_membership",
            target_id=None,
            enforcement="block_join",
            is_active=True,
        ))
        await s.commit()

    # Create Bridge link for private ecosystem
    _, resp = await app.asgi_client.post(
        f"/api/v1/bridge/ecosystems/{eco.id}/links",
        headers={"x-test-user-id": str(steward_u.id)},
        json={
            "name": "Sanctuary Bridge",
            "bridge_api_url": "https://bridge.sanctuary.test",
            "notice_url": "https://bridge.sanctuary.test/notice",
        },
    )
    assert resp.status == 201
    inbound_token = resp.json["inbound_token"]

    # Unbound handoff is REFUSED
    _, unbound = await app.asgi_client.post(
        "/api/v1/rooms/onboarding-handoffs",
        headers={"Authorization": f"Bearer {inbound_token}"},
        json={"room_id": "clarity-room-1"},
    )
    assert unbound.status == 400
    assert unbound.json["code"] == "unbound-handoff"

    # Key-bound handoff succeeds and is marked human_only=True
    _, bound = await app.asgi_client.post(
        "/api/v1/rooms/onboarding-handoffs",
        headers={"Authorization": f"Bearer {inbound_token}"},
        json={"room_id": "clarity-room-1", "bound_pubkey_thumbprint": kai_thumbprint},
    )
    assert bound.status == 201
    assert bound.json["human_only"] is True
    handoff_token = bound.json["token"]
    claim_msg = canonical_handoff_claim_message(handoff_token)

    # Adversarial bypass 1: another account echoing Kai's public thumbprint is REJECTED (403)
    _, eve_echo = await app.asgi_client.post(
        "/api/v1/bridge/onboarding/claim",
        headers={"x-test-user-id": str(attacker_u.id)},
        json={
            "token": handoff_token,
            "pubkey_thumbprint": kai_thumbprint,
            "key_did": kai_did,
            "key_proof_signature": _sign_p256_low_s_hex(attacker_priv, claim_msg),
        },
    )
    assert eve_echo.status == 403
    assert eve_echo.json["code"] == "HANDOFF_KEY_MISMATCH"

    # Adversarial bypass 2: even Kai's own session without a valid proof-of-possession signature is REJECTED (403)
    _, no_proof = await app.asgi_client.post(
        "/api/v1/bridge/onboarding/claim",
        headers={"x-test-user-id": str(newcomer_u.id)},
        json={"token": handoff_token, "pubkey_thumbprint": kai_thumbprint},
    )
    assert no_proof.status == 403
    assert no_proof.json["code"] == "HANDOFF_KEY_PROOF_INVALID"

    # Adversarial bypass 3: wrong signature is REJECTED (403)
    _, bad_sig = await app.asgi_client.post(
        "/api/v1/bridge/onboarding/claim",
        headers={"x-test-user-id": str(newcomer_u.id)},
        json={
            "token": handoff_token,
            "key_did": kai_did,
            "key_proof_signature": _sign_p256_low_s_hex(attacker_priv, claim_msg),
        },
    )
    assert bad_sig.status == 403
    assert bad_sig.json["code"] == "HANDOFF_KEY_PROOF_INVALID"

    # Happy path: Kai proves live possession of the bound device key -> enters PRIVATE ecosystem as pending_consent
    kai_proof_sig = _sign_p256_low_s_hex(kai_priv, claim_msg)
    _, claimed = await app.asgi_client.post(
        "/api/v1/bridge/onboarding/claim",
        headers={"x-test-user-id": str(newcomer_u.id)},
        json={"token": handoff_token, "key_did": kai_did, "key_proof_signature": kai_proof_sig},
    )
    assert claimed.status == 200
    assert claimed.json["current_status"] == "pending_consent"
    assert len(claimed.json["required_agreements"]) == 1

    # Single-use replay is rejected (409)
    _, replay = await app.asgi_client.post(
        "/api/v1/bridge/onboarding/claim",
        headers={"x-test-user-id": str(newcomer_u.id)},
        json={"token": handoff_token, "key_did": kai_did, "key_proof_signature": kai_proof_sig},
    )
    assert replay.status == 409

    # Newcomer reads onboarding agreements with plain_summary
    _, walk_list = await app.asgi_client.get(
        f"/api/v1/onboarding/agreements/{eco.id}",
        headers={"x-test-user-id": str(newcomer_u.id)},
    )
    assert walk_list.status == 200
    assert walk_list.json["items"][0]["plain_summary"] == agr.plain_summary

    # Newcomer submits consent_stance="lets_talk" + talk_note -> MUST stay pending_consent!
    _, talk_resp = await app.asgi_client.post(
        f"/api/v1/onboarding/agreements/{agr.id}/consent",
        headers={"x-test-user-id": str(newcomer_u.id)},
        json={"consent_stance": "lets_talk", "talk_note": "Can we clarify privacy retention?"},
    )
    assert talk_resp.status == 200
    assert talk_resp.json["member_status"] == "pending_consent"
    assert talk_resp.json["consent"]["consent_stance"] == "lets_talk"
    consent_id = talk_resp.json["consent"]["id"]

    # Steward sees the note in GET /api/v1/onboarding/lets-talk and resolves it
    _, queue = await app.asgi_client.get(
        "/api/v1/onboarding/lets-talk",
        headers={"x-test-user-id": str(steward_u.id)},
    )
    assert queue.status == 200
    assert queue.json["total"] == 1
    assert queue.json["items"][0]["talk_note"] == "Can we clarify privacy retention?"

    _, res = await app.asgi_client.post(
        f"/api/v1/onboarding/lets-talk/{consent_id}/resolve",
        headers={"x-test-user-id": str(steward_u.id)},
    )
    assert res.status == 200
    assert res.json["talk_resolved_at"] is not None

    # After steward resolution, newcomer is STILL pending_consent until they flip to "yes"
    async with sf() as s:
        m = await s.scalar(select(Member).where(Member.user_id == newcomer_u.id, Member.ecosystem_id == eco.id))
        assert m.current_status == "pending_consent"

    # Newcomer flips to "yes" -> activates to "active" and enqueues member_onboarded outbox notice!
    _, yes_resp = await app.asgi_client.post(
        f"/api/v1/onboarding/agreements/{agr.id}/consent",
        headers={"x-test-user-id": str(newcomer_u.id)},
        json={"consent_stance": "yes"},
    )
    assert yes_resp.status == 200
    assert yes_resp.json["member_status"] == "active"
    assert yes_resp.json["consent"]["consent_stance"] == "yes"

    async with sf() as s:
        outbox = (await s.execute(select(BridgeNoticeOutbox))).scalars().all()
        assert any(row.payload.get("event") == "member_onboarded" for row in outbox)


@pytest.mark.asyncio
async def test_mcp_bridge_out_of_band_post_gate_open_sealed_block_and_agreement_drift(wave1_env):
    app, sf = wave1_env
    async with sf() as s:
        eco = Ecosystem(id=uuid.uuid4(), name="Bridge MCP Eco", status="active", visibility="public")
        s.add(eco)
        await s.flush()
        user, member = await _seed_user_and_member(s, eco=eco, name="MCP Maya", role="admin")
        fp_sync = generate_fingerprint("Shared Protocol", "Canonical text v1", "1.0", "active")
        agr = Agreement(
            id=uuid.uuid4(),
            ecosystem_id=eco.id,
            agreement_id="AGR-SYNC-1",
            type="policy",
            title="Shared Protocol",
            version="1.0",
            version_fingerprint=fp_sync,
            status="active",
            text="Canonical text v1",
        )
        s.add(agr)
        link = EcosystemBridgeLink(
            id=uuid.uuid4(),
            ecosystem_id=eco.id,
            name="Mock Bridge",
            bridge_api_url="https://bridge.mock.test",
            inbound_token_hash=hash_token("secret-token"),
            outbound_signing_secret="whsec_mock",
            is_active=True,
        )
        s.add(link)
        await s.commit()
        ctx = await _mint_mcp_ctx(s, user)

    posted_messages: list[dict] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/rooms":
            return httpx.Response(200, json={"rooms": [{"id": "room-1", "name": "Design"}]})
        if request.url.path == "/api/rooms/room-1/agreements":
            return httpx.Response(
                200,
                json={
                    "agreements": [
                        {"agreement_id": "AGR-SYNC-1", "title": "Shared Protocol", "version_fingerprint": fp_sync},
                        {"agreement_id": "AGR-SYNC-1", "title": "Shared Protocol", "version_fingerprint": "stale-fp"},
                        {"title": "Rogue Room Rule", "version_fingerprint": "none"},
                    ]
                },
            )
        if request.url.path == "/api/rooms/room-1/messages":
            body = json.loads(request.content.decode("utf-8"))
            posted_messages.append(body)
            return httpx.Response(201, json={"message_id": "msg-42", "ok": True})
        return httpx.Response(404, json={"error": "not found"})

    bridge_client.set_bridge_http_client_factory(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
    )

    # 1. bridge_agreements annotates drift against NEOS version_fingerprint
    agrs = await mcp_server.bridge_agreements(str(eco.id), "room-1", ctx)
    assert [a["drift_status"] for a in agrs] == ["in_sync", "drifted", "unregistered_in_neos"]

    # 2. openSealed is hard-blocked on bridge_draft
    with pytest.raises(ValueError, match="openSealed"):
        await mcp_server.bridge_draft(str(eco.id), "room-1", "Secret?", ctx, open_sealed=True)

    # 3. bridge_draft stages pending confirmation and NEVER returns an executable confirm secret
    staged = await mcp_server.bridge_draft(str(eco.id), "room-1", "Hello team room!", ctx)
    assert staged["status"] == "pending"
    assert "confirm_code" not in staged
    assert "secret" not in staged
    conf_id = staged["confirmation_id"]

    # 4. Calling bridge_post BEFORE out-of-band human approval is BLOCKED
    with pytest.raises(ValueError, match="not 'approved'"):
        await mcp_server.bridge_post(conf_id, ctx)
    assert posted_messages == []

    # 5. Human approves out-of-band via authenticated REST endpoint
    _, pending_resp = await app.asgi_client.get(
        "/api/v1/bridge/me/pending-posts",
        headers={"x-test-user-id": str(user.id)},
    )
    assert pending_resp.status == 200
    assert len(pending_resp.json["items"]) == 1

    _, approve_resp = await app.asgi_client.post(
        f"/api/v1/bridge/me/pending-posts/{conf_id}/approve",
        headers={"x-test-user-id": str(user.id)},
        json={},
    )
    assert approve_resp.status == 200
    assert approve_resp.json["status"] == "approved"

    # 6. Now MCP bridge_post succeeds and marks executed
    executed = await mcp_server.bridge_post(conf_id, ctx)
    assert executed["status"] == "executed"
    assert executed["bridge_response_ref"] == "msg-42"
    assert len(posted_messages) == 1
    assert posted_messages[0]["openSealed"] is False
