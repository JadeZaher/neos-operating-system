"""Wave 2 flow tests: P-256 low-S did:key, Graduated Engagement (Tier -1 -> Tier 0),
RFC 7282 Rough Consensus, ProposalAlternative, Genesis ProposalTemplate,
Room-Draft Quarantine, Per-Ecosystem Agreement Edit Lock, and 2-Steward Archive.
"""

from __future__ import annotations

import datetime as _dt
import time
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from nacl.signing import SigningKey
from sanic import Sanic, json as sanic_json
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from neos_agent.api.agreements import agreements_api_bp
from neos_agent.api.device_journey import device_journey_api_bp
from neos_agent.api.errors import ApiError
from neos_agent.api.proposals import proposals_api_bp
from neos_agent.auth.did import (
    P256_HALF_ORDER,
    P256_ORDER,
    decode_did_key,
    did_key_algorithm,
    is_p256_low_s,
    normalize_p256_low_s,
    p256_public_bytes_to_did_key,
    public_bytes_to_did_key,
    verify_did_signature,
)
from neos_agent.auth.middleware import make_session_cookie, verify_session_cookie
import neos_agent.db.course_models  # noqa: F401 - register quizzes/courses tables on Base.metadata
from neos_agent.db.models import (
    AuthSession,
    Base,
    CircleMembership,
    DecisionDissentRecord,
    DecisionRecord,
    DeviceGuestJourney,
    Domain,
    Ecosystem,
    Member,
    Proposal,
    User,
    UserDeviceKey,
)
from neos_agent.services.device_journey import (
    canonical_key_linkage_message,
    canonical_touch_message,
    key_digest,
)

TEST_SESSION_SECRET = "wave2-test-session-secret-0123456789abcdef"


# ---------------------------------------------------------------------------
# Crypto helpers for P-256 and Ed25519
# ---------------------------------------------------------------------------


def _generate_p256_keypair() -> tuple[ec.EllipticCurvePrivateKey, str]:
    priv = ec.generate_private_key(ec.SECP256R1())
    compressed = priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.CompressedPoint,
    )
    return priv, p256_public_bytes_to_did_key(compressed)


def _sign_p256_raw(priv: ec.EllipticCurvePrivateKey, message: str, *, force_high_s: bool = False) -> bytes:
    der = priv.sign(message.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    if force_high_s:
        if s <= P256_HALF_ORDER:
            s = P256_ORDER - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return normalize_p256_low_s(raw)


def _generate_ed25519_keypair() -> tuple[SigningKey, str]:
    sk = SigningKey.generate()
    did = public_bytes_to_did_key(bytes(sk.verify_key))
    return sk, did


def _sign_ed25519(sk: SigningKey, message: str) -> str:
    return sk.sign(message.encode("utf-8")).signature.hex()


# ---------------------------------------------------------------------------
# Fixtures: in-memory SQLite + Sanic test app
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def wave2_app():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    app_name = f"wave2_test_{uuid.uuid4().hex[:8]}"
    app = Sanic(app_name)
    app.ctx.db = session_factory
    app.ctx.settings = SimpleNamespace(
        SESSION_SECRET=TEST_SESSION_SECRET,
        SESSION_MAX_AGE_HOURS=24,
    )

    @app.exception(ApiError)
    async def handle_api_error(request, exc: ApiError):
        payload = {"error": exc.message}
        if exc.extra:
            payload.update(exc.extra)
        return sanic_json(payload, status=exc.status)

    @app.on_request
    async def attach_session(request):
        request.ctx.user = None
        request.ctx.member = None
        request.ctx.ecosystem_ids = []
        request.ctx.selected_ecosystem_ids = []
        request.ctx.authorized_ecosystem_ids = []
        cookie = request.cookies.get("neos_session")
        if not cookie:
            return
        sid = verify_session_cookie(cookie, TEST_SESSION_SECRET)
        if not sid:
            return
        try:
            session_uuid = uuid.UUID(sid)
        except ValueError:
            return
        async with session_factory() as db:
            auth_sess = await db.scalar(select(AuthSession).where(AuthSession.id == session_uuid))
            if auth_sess is None:
                return
            user = await db.scalar(select(User).where(User.id == auth_sess.user_id))
            if user is None:
                return
            members = list((await db.execute(select(Member).where(Member.user_id == user.id))).scalars().all())
            active_ecos = [m.ecosystem_id for m in members if m.current_status == "active"]
            request.ctx.user = user
            request.ctx.member = members[0] if members else None
            request.ctx.ecosystem_ids = active_ecos
            request.ctx.selected_ecosystem_ids = active_ecos
            request.ctx.authorized_ecosystem_ids = active_ecos

    app.blueprint(device_journey_api_bp)
    app.blueprint(proposals_api_bp)
    app.blueprint(agreements_api_bp)

    yield app, session_factory

    await engine.dispose()


async def _mint_cookie(session_factory, user_id: uuid.UUID) -> dict[str, str]:
    sid = uuid.uuid4()
    async with session_factory() as db:
        db.add(AuthSession(
            id=sid,
            user_id=user_id,
            expires_at=_dt.datetime.now(_dt.UTC) + _dt.timedelta(hours=24),
        ))
        await db.commit()
    return {"cookie": f"neos_session={make_session_cookie(str(sid), TEST_SESSION_SECRET)}"}


async def _seed_ecosystem_members(session_factory, *, lock_direct_edits: bool = False):
    eco_id = uuid.uuid4()
    domain_id = uuid.uuid4()
    users = {}
    members = {}
    specs = [
        ("author", "Author Alice", "user"),
        ("steward_a", "Steward Ben", "admin"),
        ("steward_b", "Steward Cara", "admin"),
        ("objector", "Objector Dan", "user"),
        ("member_e", "Member Eve", "user"),
        ("caller_circle", "Caller Fran", "user"),
    ]
    async with session_factory() as db:
        eco = Ecosystem(
            id=eco_id,
            name=f"Wave2Eco-{eco_id.hex[:6]}",
            status="active",
            lock_direct_agreement_edits=lock_direct_edits,
        )
        db.add(eco)
        await db.flush()

        for key, name, role in specs:
            uid = uuid.uuid4()
            mid = uuid.uuid4()
            u = User(id=uid, display_name=name, did=f"did:key:z6Mk{uid.hex[:24]}")
            m = Member(
                id=mid,
                ecosystem_id=eco_id,
                user_id=uid,
                member_id=f"MEM-{key}",
                display_name=name,
                role=role,
                current_status="active",
                profile="member",
            )
            db.add_all([u, m])
            users[key] = u
            members[key] = m

        domain = Domain(
            id=domain_id,
            ecosystem_id=eco_id,
            domain_id="GOV-CIRCLE",
            version="1.0",
            status="active",
            purpose="Governance circle",
            steward_id=members["steward_a"].id,
        )
        db.add(domain)
        await db.flush()

        db.add(CircleMembership(
            id=uuid.uuid4(),
            domain_id=domain_id,
            member_id=members["caller_circle"].id,
            role="consensus_caller",
            status="active",
        ))
        await db.commit()

    cookies = {k: await _mint_cookie(session_factory, u.id) for k, u in users.items()}
    return eco_id, users, members, cookies


# ---------------------------------------------------------------------------
# 1. P-256 (did:key:zDn..., 0x1200) + Low-S ECDSA + Ed25519 preservation
# ---------------------------------------------------------------------------


def test_p256_did_key_low_s_enforcement_and_ed25519_preserved():
    # Ed25519 preserved 100%
    ed_sk, ed_did = _generate_ed25519_keypair()
    assert ed_did.startswith("did:key:z6Mk")
    assert did_key_algorithm(ed_did) == "ed25519"
    ed_sig = _sign_ed25519(ed_sk, "ed25519-challenge")
    assert verify_did_signature(ed_did, "ed25519-challenge", ed_sig) is True
    assert verify_did_signature(ed_did, "wrong-challenge", ed_sig) is False

    # Compressed P-256 (multicodec 0x1200 -> varint 0x80 0x24 -> did:key:zDn...)
    p256_priv, p256_did = _generate_p256_keypair()
    assert p256_did.startswith("did:key:zDn")
    alg, pub_bytes = decode_did_key(p256_did)
    assert alg == "p256"
    assert len(pub_bytes) == 33 and pub_bytes[0] in (0x02, 0x03)

    challenge = "p256-low-s-malleability-test"
    high_s_sig = _sign_p256_raw(p256_priv, challenge, force_high_s=True)
    assert is_p256_low_s(high_s_sig) is False
    # High-S must be rejected to prevent ECDSA malleability
    assert verify_did_signature(p256_did, challenge, high_s_sig.hex()) is False

    # Normalizing high-S -> low-S makes the exact same signature verify cleanly
    low_s_sig = normalize_p256_low_s(high_s_sig)
    assert is_p256_low_s(low_s_sig) is True
    assert verify_did_signature(p256_did, challenge, low_s_sig.hex()) is True
    assert verify_did_signature(p256_did, "tampered", low_s_sig.hex()) is False


# ---------------------------------------------------------------------------
# 2. Graduated Engagement: Tier -1 thumbs_up -> Tier 0 claim -> 2nd backup key login
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier_minus_1_to_tier_0_claim_and_backup_device_key_login(wave2_app):
    app, session_factory = wave2_app
    primary_priv, primary_did = _generate_p256_keypair()
    backup_sk, backup_did = _generate_ed25519_keypair()

    ts = int(time.time())
    touch_msg = canonical_touch_message("thumbs_up", "role:kitchen-steward", ts)

    # High-S signature on /touch must be rejected (401)
    high_s_touch = _sign_p256_raw(primary_priv, touch_msg, force_high_s=True).hex()
    _, resp_bad = await app.asgi_client.post("/api/v1/journey-device/touch", json={
        "pubkey_did": primary_did,
        "action_kind": "thumbs_up",
        "target_id": "role:kitchen-steward",
        "timestamp": ts,
        "signature": high_s_touch,
    })
    assert resp_bad.status == 401

    # Low-S proof-of-possession succeeds with zero account & zero PII
    low_s_touch = _sign_p256_raw(primary_priv, touch_msg).hex()
    _, resp_touch = await app.asgi_client.post("/api/v1/journey-device/touch", json={
        "pubkey_did": primary_did,
        "action_kind": "thumbs_up",
        "target_id": "role:kitchen-steward",
        "timestamp": ts,
        "signature": low_s_touch,
    })
    assert resp_touch.status == 201
    assert resp_touch.json["journey"]["micro_action_count"] == 1
    assert resp_touch.json["journey"]["claimed_by_user_id"] is None

    # Issue challenge and claim into Tier 0 pseudonymous User + UserDeviceKey
    _, resp_ch = await app.asgi_client.post("/api/v1/journey-device/challenge", json={"did": primary_did})
    assert resp_ch.status == 200
    ch_hex = resp_ch.json["challenge"]

    claim_sig = _sign_p256_raw(primary_priv, ch_hex).hex()
    _, resp_claim = await app.asgi_client.post("/api/v1/journey-device/claim", json={
        "pubkey_did": primary_did,
        "challenge": ch_hex,
        "signature": claim_sig,
        "display_name": "Hitchhiker-42",
        "label": "Laptop IndexedDB ES256",
    })
    assert resp_claim.status == 201
    user_id = resp_claim.json["user"]["id"]
    primary_key_id = resp_claim.json["device_key"]["id"]
    assert resp_claim.json["journey"]["claimed_by_user_id"] == user_id
    assert "neos_session" in resp_claim.cookies
    session_cookies = {"cookie": f"neos_session={resp_claim.cookies['neos_session']}"}

    # Link a 2nd backup device key with KeyLinkageAttestation (prev_key_digest signed by primary key)
    prev_digest = key_digest(primary_did)
    link_msg = canonical_key_linkage_message(prev_digest, backup_did)
    linkage_sig = _sign_p256_raw(primary_priv, link_msg).hex()
    new_key_proof = _sign_ed25519(backup_sk, link_msg)

    _, resp_link = await app.asgi_client.post(
        "/api/v1/journey-device/keys",
        json={
            "new_key_did": backup_did,
            "prev_key_did": primary_did,
            "linkage_signature": linkage_sig,
            "new_key_proof_signature": new_key_proof,
            "label": "Phone Backup Ed25519",
        },
        headers=session_cookies,
    )
    assert resp_link.status == 201
    assert resp_link.json["device_key"]["prev_key_digest"] == prev_digest
    assert resp_link.json["device_key"]["has_linkage_signature"] is True

    # Log in using the 2nd backup device key (even if primary IndexedDB was evicted!)
    _, resp_ch2 = await app.asgi_client.post("/api/v1/journey-device/challenge", json={"did": backup_did})
    ch2_hex = resp_ch2.json["challenge"]
    backup_sig = _sign_ed25519(backup_sk, ch2_hex)
    _, resp_login = await app.asgi_client.post("/api/v1/journey-device/login", json={
        "did": backup_did,
        "challenge": ch2_hex,
        "signature": backup_sig,
    })
    assert resp_login.status == 200
    assert resp_login.json["user"]["id"] == user_id
    assert "neos_session" in resp_login.cookies

    # Revoke primary key (allowed because backup key exists), then confirm revoked primary cannot log in
    _, resp_rev = await app.asgi_client.delete(
        f"/api/v1/journey-device/keys/{primary_key_id}",
        headers={"cookie": f"neos_session={resp_login.cookies['neos_session']}"},
    )
    assert resp_rev.status == 200
    assert resp_rev.json["device_key"]["revoked_at"] is not None

    _, resp_ch3 = await app.asgi_client.post("/api/v1/journey-device/challenge", json={"did": primary_did})
    _, resp_rev_login = await app.asgi_client.post("/api/v1/journey-device/login", json={
        "did": primary_did,
        "challenge": resp_ch3.json["challenge"],
        "signature": _sign_p256_raw(primary_priv, resp_ch3.json["challenge"]).hex(),
    })
    assert resp_rev_login.status == 401


# ---------------------------------------------------------------------------
# 3. Templates, Room-Draft Quarantine, Counter-Proposals, & Informational Humming
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_templates_room_quarantine_alternatives_and_humming(wave2_app):
    app, session_factory = wave2_app
    eco_id, users, members, cookies = await _seed_ecosystem_members(session_factory)

    # On-demand seeding of built-in 7-question "genesis-plan" template
    _, resp_tpls = await app.asgi_client.get(
        f"/api/v1/proposals/templates?ecosystem_id={eco_id}",
        headers=cookies["author"],
    )
    assert resp_tpls.status == 200
    assert len(resp_tpls.json["items"]) == 1
    genesis = resp_tpls.json["items"][0]
    assert genesis["slug"] == "genesis-plan"
    assert len(genesis["fields"]) == 7

    # Missing required template answers -> 400
    _, resp_missing = await app.asgi_client.post("/api/v1/proposals", json={
        "ecosystem_id": str(eco_id),
        "type": "policy",
        "title": "Incomplete Genesis Proposal",
        "template_id": genesis["id"],
        "template_answers": {"problem_or_opportunity": "Need shared hours"},
    }, headers=cookies["author"])
    assert resp_missing.status == 400
    assert "missing_fields" in resp_missing.json

    # Complete template answers -> 201
    full_answers = {
        "problem_or_opportunity": "Shared kitchen hours conflict with morning deliveries.",
        "proposed_solution": "Reserve 07:00-09:00 for deliveries and open cooking at 09:00.",
        "affected_domain": "SHUR Kitchen",
        "impacted_parties": "Kitchen crew and morning cooks",
        "alignment_with_agreements": "Amends Kitchen Hours v1.0",
        "success_criteria": "Zero delivery overlaps for 14 days",
    }
    _, resp_prop = await app.asgi_client.post("/api/v1/proposals", json={
        "ecosystem_id": str(eco_id),
        "type": "policy",
        "decision_type": "rough_consensus",
        "title": "Kitchen Hours Genesis Plan",
        "proposed_change": "Open cooking at 09:00.",
        "rationale": "Avoids delivery bottlenecks.",
        "template_id": genesis["id"],
        "template_answers": full_answers,
    }, headers=cookies["author"])
    assert resp_prop.status == 201
    prop_id = resp_prop.json["id"]

    # Room-draft quarantine: mark proposal from_room=True, room_accepted_at=None
    async with session_factory() as db:
        p = await db.scalar(select(Proposal).where(Proposal.id == uuid.UUID(prop_id)))
        p.from_room = True
        p.room_accepted_at = None
        await db.commit()

    # Non-author cannot see quarantined room draft in GET list or detail (404)
    _, resp_other_get = await app.asgi_client.get(f"/api/v1/proposals/{prop_id}", headers=cookies["steward_a"])
    assert resp_other_get.status == 404
    _, resp_other_list = await app.asgi_client.get("/api/v1/proposals", headers=cookies["steward_a"])
    assert all(item["id"] != prop_id for item in resp_other_list.json["items"])

    # Author CAN see it and open it for advice (which stamps room_accepted_at)
    _, resp_open = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/status",
        json={"status": "advice"},
        headers=cookies["author"],
    )
    assert resp_open.status == 200
    assert resp_open.json["room_accepted_at"] is not None

    # Now other members can see it, propose a Counter-Proposal, and hum (temperature poll)
    _, resp_alt = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/alternatives",
        json={
            "title": "08:30 Opening Compromise",
            "proposed_change": "Reserve 07:00-08:30 for deliveries.",
            "rationale": "Preserves early breakfast prep while clearing the loading dock.",
        },
        headers=cookies["member_e"],
    )
    assert resp_alt.status == 201
    alt_id = resp_alt.json["id"]

    _, resp_alt_patch = await app.asgi_client.patch(
        f"/api/v1/proposals/{prop_id}/alternatives/{alt_id}",
        json={"status": "integrated"},
        headers=cookies["author"],
    )
    assert resp_alt_patch.status == 200
    assert resp_alt_patch.json["status"] == "integrated"

    # Humming (temperature poll) is strictly informational and never advances gates
    _, resp_hum = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/temperature",
        json={"signal": "strong_support", "note": "Feels workable"},
        headers=cookies["member_e"],
    )
    assert resp_hum.status == 201
    assert resp_hum.json["informational_only"] is True

    _, resp_hum_get = await app.asgi_client.get(
        f"/api/v1/proposals/{prop_id}/temperature",
        headers=cookies["author"],
    )
    assert resp_hum_get.status == 200
    assert resp_hum_get.json["counts"]["strong_support"] == 1
    assert resp_hum_get.json["informational_only"] is True


# ---------------------------------------------------------------------------
# 4. RFC 7282 Rough Consensus: unaddressed block, 48h reset on new objection,
#    2-member SafeguardTrigger appeal hold, & DecisionDissentRecord.unheard_power_flag
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rfc7282_rough_consensus_full_lifecycle(wave2_app):
    app, session_factory = wave2_app
    eco_id, users, members, cookies = await _seed_ecosystem_members(session_factory)

    # Create a rough_consensus proposal with test_cases=[] and min_advice_rounds=0
    _, resp_create = await app.asgi_client.post("/api/v1/proposals", json={
        "ecosystem_id": str(eco_id),
        "type": "policy",
        "decision_type": "rough_consensus",
        "title": "Community Tool Library Borrowing Cap",
        "proposed_change": "Cap tool loans at 7 days with one renewal.",
        "rationale": "Keeps high-demand tools circulating.",
        "act_policy": {
            "min_advice_rounds": 0,
            "consent_required": True,
            "consent_quorum": 2,
            "test_cases": [],
            "rough_consensus_confirm_hours": 48,
        },
    }, headers=cookies["author"])
    assert resp_create.status == 201
    prop_id = resp_create.json["id"]

    # Move draft -> advice -> consent
    _, r1 = await app.asgi_client.post(f"/api/v1/proposals/{prop_id}/status", json={"status": "advice"}, headers=cookies["author"])
    assert r1.status == 200
    _, r2 = await app.asgi_client.post(f"/api/v1/proposals/{prop_id}/status", json={"status": "consent"}, headers=cookies["author"])
    assert r2.status == 200
    assert r2.json["status"] == "consent"

    # Member Eve consents; Objector Dan raises a reasoned objection
    _, r_c1 = await app.asgi_client.post(f"/api/v1/proposals/{prop_id}/consent", json={"position": "consent"}, headers=cookies["member_e"])
    assert r_c1.status == 201
    _, r_obj = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/consent",
        json={"position": "object", "objection_text": "Multi-week timber framing projects need 14 days."},
        headers=cookies["objector"],
    )
    assert r_obj.status == 201
    assert r_obj.json["gates"]["consent"]["unaddressed_objections"] == 1

    # Calling rough consensus while objection is unaddressed -> 409 UNADDRESSED_OBJECTIONS
    _, r_call_blocked = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/call-rough-consensus",
        json={"rationale": "We discussed all concerns in depth and believe rough consensus exists across the circle."},
        headers=cookies["caller_circle"],
    )
    assert r_call_blocked.status == 409
    assert r_call_blocked.json["code"] == "UNADDRESSED_OBJECTIONS"

    # Substantively address Dan's objection (>=40 chars + valid accommodation_status) WITHOUT Dan withdrawing
    _, r_addr = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/objections/address",
        json={
            "objector_member_id": str(members["objector"].id),
            "how_addressed": "We weighed the 14-day framing need against general tool availability and documented a steward exception path for multi-week builds.",
            "accommodation_status": "weighed_tradeoff_documented",
        },
        headers=cookies["author"],
    )
    assert r_addr.status == 201
    assert r_addr.json["gates"]["consent"]["unaddressed_objections"] == 0

    # Author cannot act as Consensus Caller -> 403 NON_AUTHOR_CALLER_REQUIRED
    _, r_author_call = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/call-rough-consensus",
        json={"rationale": "Author attempting to self-call rough consensus after addressing the objection thoroughly."},
        headers=cookies["author"],
    )
    assert r_author_call.status == 403
    assert r_author_call.json["code"] == "NON_AUTHOR_CALLER_REQUIRED"

    # Non-author circle consensus_caller calls rough consensus -> status stays "consent" with 48h window
    _, r_call = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/call-rough-consensus",
        json={"rationale": "The objection was substantively weighed with a documented exception path; opening 48h confirmation window."},
        headers=cookies["caller_circle"],
    )
    assert r_call.status == 200
    assert r_call.json["status"] == "consent"
    assert r_call.json["rough_consensus_called_at"] is not None
    assert r_call.json["rough_consensus_confirm_ends_at"] is not None

    # A NEW substantive objection lands during the 48h window -> automatically clears rough_consensus_called_at!
    _, r_new_obj = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/consent",
        json={"position": "object", "objection_text": "What about damaged tool deposits during extended renewals?"},
        headers=cookies["member_e"],
    )
    assert r_new_obj.status == 201
    assert r_new_obj.json["gates"]["consent"]["rough_consensus_called_at"] is None

    # Address Eve's new objection and re-call rough consensus
    _, r_addr2 = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/objections/address",
        json={
            "objector_member_id": str(members["member_e"].id),
            "how_addressed": "Damage deposits are out of charter scope for this borrowing cap proposal and remain governed by the Tool Maintenance agreement.",
            "accommodation_status": "out_of_charter_scope",
        },
        headers=cookies["steward_a"],
    )
    assert r_addr2.status == 201

    _, r_call2 = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/call-rough-consensus",
        json={"rationale": "Both objections have been substantively addressed on the record; re-opening the 48h confirmation window."},
        headers=cookies["caller_circle"],
    )
    assert r_call2.status == 200

    # Overruled objector Dan flags unheard_power_flag=True
    _, r_flag = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/unheard-power-flag",
        json={"note": "Framing crew minority voice felt rushed."},
        headers=cookies["objector"],
    )
    assert r_flag.status == 200
    assert r_flag.json["unheard_power_flag"] is True

    # 2-member SafeguardTrigger appeal places a hard hold even once the 48h window ends
    _, r_ap1 = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/appeal",
        json={"reason": "Requesting independent review of whether the 14-day framing objection was fairly weighed."},
        headers=cookies["objector"],
    )
    assert r_ap1.status == 201
    assert r_ap1.json["hold_active"] is False

    _, r_ap2 = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/appeal",
        json={"reason": "Co-signing appeal to verify anti-capture procedure before ratification."},
        headers=cookies["member_e"],
    )
    assert r_ap2.status == 200
    assert r_ap2.json["hold_active"] is True
    appeal_id = r_ap2.json["appeal_id"]

    # Fast-forward confirmation window to past
    async with session_factory() as db:
        p = await db.scalar(select(Proposal).where(Proposal.id == uuid.UUID(prop_id)))
        p.rough_consensus_confirm_ends_at = _dt.datetime.now(_dt.UTC).replace(tzinfo=None) - _dt.timedelta(minutes=5)
        await db.commit()

    # Ratification is BLOCKED by the open 2-member SafeguardTrigger appeal!
    _, r_rat_held = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/status",
        json={"status": "ratified"},
        headers=cookies["steward_a"],
    )
    assert r_rat_held.status == 409
    assert r_rat_held.json["gates"]["consent"]["appeal_hold"] is True

    # Independent steward resolves (dismisses) the appeal
    _, r_res = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/appeal/{appeal_id}/resolve",
        json={"outcome": "dismissed", "resolution": "Verified both objections received substantive written responses and exception path is clear."},
        headers=cookies["steward_b"],
    )
    assert r_res.status == 200

    # Now non-author steward confirms direct consent -> ratified (since test_cases is empty)
    _, r_rat = await app.asgi_client.post(
        f"/api/v1/proposals/{prop_id}/status",
        json={"status": "ratified"},
        headers=cookies["steward_a"],
    )
    assert r_rat.status == 200
    assert r_rat.json["status"] == "ratified"
    decision_id = uuid.UUID(r_rat.json["decision_record_id"])

    # Verify DecisionDissentRecord was persisted with unheard_power_flag=True for Dan
    async with session_factory() as db:
        dissents = list((await db.execute(
            select(DecisionDissentRecord).where(DecisionDissentRecord.decision_record_id == decision_id)
        )).scalars().all())
    by_objector = {d.objector: d for d in dissents}
    assert "Objector Dan" in by_objector
    assert by_objector["Objector Dan"].unheard_power_flag is True
    assert by_objector["Member Eve"].unheard_power_flag is False


# ---------------------------------------------------------------------------
# 5. Per-Ecosystem lock_direct_agreement_edits + plain_summary + 2-Steward Archive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agreement_edit_lock_plain_summary_and_two_steward_archive(wave2_app):
    app, session_factory = wave2_app
    eco_id, users, members, cookies = await _seed_ecosystem_members(session_factory, lock_direct_edits=False)

    # Unlocked ecosystem: direct POST + PUT with plain_summary works
    _, r_create = await app.asgi_client.post("/api/v1/agreements", json={
        "ecosystem_id": str(eco_id),
        "type": "policy",
        "title": "Shared Commons Charter",
        "text": "All members steward shared tools responsibly.",
        "plain_summary": "Take care of shared tools and return them clean.",
    }, headers=cookies["steward_a"])
    assert r_create.status == 201
    agr_id = r_create.json["id"]
    assert r_create.json["plain_summary"] == "Take care of shared tools and return them clean."

    # Flip Ecosystem.lock_direct_agreement_edits = True
    async with session_factory() as db:
        eco = await db.scalar(select(Ecosystem).where(Ecosystem.id == eco_id))
        eco.lock_direct_agreement_edits = True
        await db.commit()

    # Direct POST, PUT, and PATCH now return 403 AGREEMENT_EDITS_LOCKED
    _, r_post_locked = await app.asgi_client.post("/api/v1/agreements", json={
        "ecosystem_id": str(eco_id),
        "type": "policy",
        "title": "Blocked Direct Agreement",
        "text": "Should fail.",
    }, headers=cookies["steward_a"])
    assert r_post_locked.status == 403
    assert r_post_locked.json["code"] == "AGREEMENT_EDITS_LOCKED"

    _, r_put_locked = await app.asgi_client.put(f"/api/v1/agreements/{agr_id}", json={
        "title": "Sneaky Direct Edit",
    }, headers=cookies["steward_a"])
    assert r_put_locked.status == 403
    assert r_put_locked.json["code"] == "AGREEMENT_EDITS_LOCKED"

    _, r_patch_locked = await app.asgi_client.patch(f"/api/v1/agreements/{agr_id}", json={
        "plain_summary": "Sneaky patch",
    }, headers=cookies["steward_a"])
    assert r_patch_locked.status == 403
    assert r_patch_locked.json["code"] == "AGREEMENT_EDITS_LOCKED"

    # 2-distinct-steward archive: Steward A initiates
    _, r_init = await app.asgi_client.post(
        f"/api/v1/agreements/{agr_id}/initiate-archive",
        json={"reason": "Superseded by ratified v2 charter after emergency review."},
        headers=cookies["steward_a"],
    )
    assert r_init.status == 200
    assert r_init.json["archive_status"] == "pending_second_steward"
    assert len(r_init.json["removal_log"]) == 1

    # Steward A cannot self-confirm -> 403 DISTINCT_STEWARD_REQUIRED
    _, r_self = await app.asgi_client.post(
        f"/api/v1/agreements/{agr_id}/confirm-archive",
        json={"note": "Self-confirm attempt"},
        headers=cookies["steward_a"],
    )
    assert r_self.status == 403
    assert r_self.json["code"] == "DISTINCT_STEWARD_REQUIRED"

    # Steward B (!= A) confirms -> archived + removal_log + DecisionRecord minted
    _, r_conf = await app.asgi_client.post(
        f"/api/v1/agreements/{agr_id}/confirm-archive",
        json={"note": "Confirmed by second steward."},
        headers=cookies["steward_b"],
    )
    assert r_conf.status == 200
    assert r_conf.json["status"] == "archived"
    assert len(r_conf.json["removal_log"]) == 2
    assert r_conf.json["removal_log"][1]["action"] == "archive_confirmed"
    dec_id = uuid.UUID(r_conf.json["decision_record_id"])

    async with session_factory() as db:
        dec = await db.scalar(select(DecisionRecord).where(DecisionRecord.id == dec_id))
        assert dec is not None
        assert dec.source_agreement_id == uuid.UUID(agr_id)
