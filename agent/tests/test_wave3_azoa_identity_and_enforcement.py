"""Wave 3 flow tests: Progressive Opt-In AZOA OIDC (S256 PKCE), Universal Profile Ed25519
ticket login with DB replay protection, and Opt-In `integrations/azoa/` transactional
enforcement outbox, AZOA-APPROVE-v2 step-up, and automatic revocation symmetry.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from nacl.signing import SigningKey
from sanic import Sanic
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import neos_agent.db.course_models  # noqa: F401  # registers quizzes table on Base.metadata
from neos_agent.api.oauth import oauth_bp
from neos_agent.auth.middleware import make_session_cookie
from neos_agent.db.models import (
    Agreement,
    AuthSession,
    AzoaActiveEffect,
    AzoaAgreementBinding,
    AzoaEcosystemConfig,
    AzoaEnforcementOutbox,
    AzoaMemberPreference,
    Base,
    DecisionRecord,
    Ecosystem,
    ExternalTicketNonce,
    Member,
    Proposal,
    ReviewRecord,
    TestReport as ProposalTestReport,
    User,
    UserExternalIdentity,
)
from neos_agent.integrations.azoa import (
    APPROVAL_CONTEXT_V2,
    azoa_api_bp,
    compute_key_set_digest,
    digest_action_detail,
    drain_azoa_outbox,
    make_idempotency_key,
    register_azoa_hooks,
    unregister_azoa_hooks,
)
from neos_agent.integrations.azoa.service import canonical_json
from neos_agent.services import act_gates
from neos_agent.services.engagement_events import DomainOccurrence, emit_domain_occurrence
from neos_agent.services.member_lifecycle import end_membership
from neos_agent.services.universal_profile import canonical as up_canonical, sync_level_badge

SESSION_SECRET = "wave3-test-session-secret-0123456789abcdef"
FRONTEND_ORIGIN = "https://neos.example.org"
BACKEND_BASE = "https://api.neos.example.org"
AZOA_ISSUER = "https://id.azoa.example.org"
AZOA_CLIENT_ID = "neos-wave3-client"
OAUTH_TX_COOKIE = "neos_oauth_transaction"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _extract_cookie_value(response, cookie_name: str) -> str | None:
    for header_name, header_val in response.headers.items():
        if header_name.lower() == "set-cookie" and header_val.startswith(f"{cookie_name}="):
            return header_val.split("=", 1)[1].split(";", 1)[0]
    raw_headers = getattr(response, "raw_headers", None) or []
    for k, v in raw_headers:
        if k.lower() == b"set-cookie":
            text = v.decode("latin-1")
            if text.startswith(f"{cookie_name}="):
                return text.split("=", 1)[1].split(";", 1)[0]
    return None


def _make_settings(**overrides):
    defaults = {
        "SESSION_SECRET": SESSION_SECRET,
        "SESSION_MAX_AGE_HOURS": 24,
        "OAUTH_REDIRECT_BASE": BACKEND_BASE,
        "FRONTEND_URL": FRONTEND_ORIGIN,
        "CORS_ORIGINS": FRONTEND_ORIGIN,
        "GOOGLE_CLIENT_ID": "",
        "GOOGLE_CLIENT_SECRET": "",
        "LINKEDIN_CLIENT_ID": "",
        "LINKEDIN_CLIENT_SECRET": "",
        "AZOA_OIDC_ISSUER": "",
        "AZOA_OIDC_CLIENT_ID": "",
        "AZOA_OIDC_CLIENT_SECRET": "",
        "AZOA_OIDC_SCOPES": "",
        "AZOA_OIDC_AUDIENCE": "",
        "AZOA_OIDC_JWKS_URL": "",
        "AZOA_OIDC_AUTHORIZE_URL": "",
        "AZOA_OIDC_TOKEN_URL": "",
        "AZOA_OIDC_USERINFO_URL": "",
        "AZOA_ENFORCEMENT_ENABLED": False,
        "UP_API": "",
        "UP_SITE": "",
        "UP_CONNECTION_CODE": "",
        "UP_PORTAL_URL": "",
        "SIGNUP_DEFAULT_ECOSYSTEM_SLUG": "",
        "PLATFORM_HOME_ECOSYSTEM_ID": "",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


async def _setup_db():
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    eco_id = uuid.uuid4()
    async with sf() as session:
        session.add(
            Ecosystem(
                id=eco_id,
                name="Wave3 Eco",
                description="Test ecosystem",
                status="active",
                visibility="public",
            )
        )
        await session.commit()
    return engine, sf, eco_id


def _create_app(sf, settings, *, attach_auth_middleware: bool = True):
    app = Sanic(f"wave3-test-{uuid.uuid4().hex[:8]}")
    app.ctx.db = sf
    app.ctx.settings = settings

    if attach_auth_middleware:
        @app.on_request
        async def _load_session_user(request):
            request.ctx.user = None
            request.ctx.member = None
            request.ctx.ecosystem_ids = []
            cookie_val = request.cookies.get("neos_session")
            if not cookie_val:
                return
            from neos_agent.auth.middleware import verify_session_cookie
            sid = verify_session_cookie(cookie_val, settings.SESSION_SECRET)
            if not sid:
                return
            async with sf() as s:
                auth_sess = await s.get(AuthSession, uuid.UUID(sid))
                if auth_sess is None:
                    return
                user = await s.get(User, auth_sess.user_id)
                if user is None:
                    return
                members = list((await s.scalars(select(Member).where(Member.user_id == user.id))).all())
                request.ctx.user = user
                request.ctx.member = members[0] if members else None
                request.ctx.ecosystem_ids = [m.ecosystem_id for m in members]

    app.blueprint(oauth_bp)
    app.blueprint(azoa_api_bp)
    return app


async def _create_session_cookie(sf, user: User) -> str:
    sid = uuid.uuid4()
    async with sf() as s:
        s.add(
            AuthSession(
                id=sid,
                user_id=user.id,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=12),
            )
        )
        await s.commit()
    return make_session_cookie(str(sid), SESSION_SECRET)


def _generate_es256_jwk(kid: str = "azoa-es256-1"):
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key()
    nums = pub.public_numbers()
    jwk_dict = {
        "kty": "EC",
        "crv": "P-256",
        "use": "sig",
        "alg": "ES256",
        "kid": kid,
        "x": _b64url(nums.x.to_bytes(32, "big")),
        "y": _b64url(nums.y.to_bytes(32, "big")),
    }
    uncompressed_pub = pub.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return priv, uncompressed_pub, {"keys": [jwk_dict]}


def _sign_es256_p1363(priv: ec.EllipticCurvePrivateKey, payload: bytes) -> bytes:
    der_sig = priv.sign(payload, ec.ECDSA(hashes.SHA256()))
    r, s = asym_utils.decode_dss_signature(der_sig)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


# ---------------------------------------------------------------------------
# 1. Zero-Lock-In Defaults
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_azoa_and_up_omitted_when_disabled():
    engine, sf, _ = await _setup_db()
    try:
        app = _create_app(sf, _make_settings())
        _, resp = await app.asgi_client.get("/api/v1/auth/oauth/providers")
        assert resp.status_code == 200
        provider_ids = [p["id"] for p in resp.json["providers"]]
        assert "azoa" not in provider_ids
        assert "universal_profile" not in provider_ids

        _, azoa_init = await app.asgi_client.get("/api/v1/auth/oauth/azoa")
        assert azoa_init.status_code == 503
        _, up_init = await app.asgi_client.get("/api/v1/auth/oauth/universal_profile")
        assert up_init.status_code == 503
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 2. Anonymous did:key User -> S256 PKCE AZOA Link -> Unlink Back to Tier 0
#    + Never Auto-Linking by Email
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_anonymous_did_user_links_azoa_s256_pkce_without_email_and_unlinks_to_tier0():
    engine, sf, eco_id = await _setup_db()
    priv, _, jwks = _generate_es256_jwk()
    settings = _make_settings(
        AZOA_OIDC_ISSUER=AZOA_ISSUER,
        AZOA_OIDC_CLIENT_ID=AZOA_CLIENT_ID,
        AZOA_OIDC_CLIENT_SECRET="azoa-client-secret",
    )
    app = _create_app(sf, settings)

    try:
        # Provider now advertised when configured
        _, prov_resp = await app.asgi_client.get("/api/v1/auth/oauth/providers")
        assert any(p["id"] == "azoa" and p["pkce"] is True for p in prov_resp.json["providers"])

        # Seed a Tier 0 anonymous did:key user (zero email!) + member row
        anon_did = "did:key:z6MkAnonymousTier0UserExample12345"
        user_id = uuid.uuid4()
        member_id = uuid.uuid4()
        async with sf() as s:
            user = User(id=user_id, did=anon_did, display_name="ForestOwl")
            s.add(user)
            await s.flush()
            s.add(
                Member(
                    id=member_id,
                    ecosystem_id=eco_id,
                    user_id=user.id,
                    member_id="mem-forest-owl",
                    display_name="ForestOwl",
                    current_status="active",
                    role="user",
                )
            )
            await s.commit()
        session_cookie = await _create_session_cookie(sf, user)

        # Step 1: Initiate in-place AZOA link
        _, link_init = await app.asgi_client.post(
            "/api/v1/auth/oauth/azoa/link",
            headers={"cookie": f"neos_session={session_cookie}"},
        )
        assert link_init.status_code == 200
        assert link_init.json["mode"] == "link"
        auth_qs = parse_qs(urlsplit(link_init.json["url"]).query)
        assert auth_qs["code_challenge_method"] == ["S256"]
        code_challenge = auth_qs["code_challenge"][0]
        state = auth_qs["state"][0]
        oidc_nonce = auth_qs["nonce"][0]
        tx_cookie = _extract_cookie_value(link_init, OAUTH_TX_COOKIE)
        assert tx_cookie is not None

        # Step 2: Mock AZOA token & JWKS endpoints, verifying RFC 7636 S256 code_verifier!
        observed_verifiers: list[str] = []

        def mock_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/connect/token"):
                form = parse_qs(request.content.decode("utf-8"))
                verifier = form["code_verifier"][0]
                observed_verifiers.append(verifier)
                computed_challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
                assert computed_challenge == code_challenge
                id_token = jwt.encode(
                    {
                        "iss": AZOA_ISSUER,
                        "sub": "pairwise-sub-forest-owl",
                        "aud": AZOA_CLIENT_ID,
                        "nonce": oidc_nonce,
                        "azoa_id": "azoa-corr-001",
                        "email": "unverified@example.org",
                        "email_verified": False,
                        "iat": int(time.time()),
                        "exp": int(time.time()) + 300,
                    },
                    priv,
                    algorithm="ES256",
                    headers={"kid": "azoa-es256-1"},
                )
                return httpx.Response(200, json={"access_token": "tok", "id_token": id_token})
            if request.url.path.endswith("/.well-known/jwks.json"):
                return httpx.Response(200, json=jwks)
            return httpx.Response(404)

        real_async_client = httpx.AsyncClient
        with patch(
            "neos_agent.api.oauth.httpx.AsyncClient",
            side_effect=lambda *a, **kw: real_async_client(transport=httpx.MockTransport(mock_handler)),
        ):
            _, cb_resp = await app.asgi_client.get(
                "/api/v1/auth/oauth/azoa/callback?" + urlencode({"code": "auth-code-1", "state": state}),
                headers={"cookie": f"{OAUTH_TX_COOKIE}={tx_cookie}"},
                follow_redirects=False,
            )

        assert cb_resp.status_code == 302
        assert "azoa_linked=1" in cb_resp.headers["location"]
        assert len(observed_verifiers) == 1

        # Verify in-place attachment: User.id, User.did, pseudonym, Member row preserved; unverified email NOT stored
        async with sf() as s:
            db_user = await s.get(User, user_id)
            assert db_user.did == anon_did
            assert db_user.display_name == "ForestOwl"
            db_member = await s.get(Member, member_id)
            assert db_member.user_id == user_id

            ext = await s.scalar(
                select(UserExternalIdentity).where(
                    UserExternalIdentity.user_id == user_id,
                    UserExternalIdentity.provider == "azoa",
                )
            )
            assert ext is not None
            assert ext.issuer == AZOA_ISSUER
            assert ext.subject == "pairwise-sub-forest-owl"
            assert ext.correlation_id == "azoa-corr-001"
            assert ext.verified_email is None  # email_verified was False!
            assert ext.revoked_at is None

        # Step 3: Cleanly unlink back to Tier 0 without locking user out
        _, unlink_resp = await app.asgi_client.delete(
            "/api/v1/auth/oauth/azoa/link",
            headers={"cookie": f"neos_session={session_cookie}"},
        )
        assert unlink_resp.status_code == 200
        assert unlink_resp.json["unlinked"] is True
        assert unlink_resp.json["tier"] == 0
        assert unlink_resp.json["preserved_did"] == anon_did

        async with sf() as s:
            ext = await s.scalar(
                select(UserExternalIdentity).where(
                    UserExternalIdentity.user_id == user_id,
                    UserExternalIdentity.provider == "azoa",
                )
            )
            assert ext.revoked_at is not None

        # Step 4: Verify standard AZOA login NEVER auto-links by email to an existing User
        existing_email_user_id = uuid.uuid4()
        async with sf() as s:
            s.add(User(id=existing_email_user_id, username="alice@example.org", display_name="ExistingAlice"))
            await s.commit()

        _, login_init = await app.asgi_client.get("/api/v1/auth/oauth/azoa")
        login_qs = parse_qs(urlsplit(login_init.json["url"]).query)
        login_state = login_qs["state"][0]
        login_nonce = login_qs["nonce"][0]
        login_tx = _extract_cookie_value(login_init, OAUTH_TX_COOKIE)

        def mock_email_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/connect/token"):
                id_token = jwt.encode(
                    {
                        "iss": AZOA_ISSUER,
                        "sub": "brand-new-azoa-sub",
                        "aud": AZOA_CLIENT_ID,
                        "nonce": login_nonce,
                        "azoa_id": "azoa-corr-alice",
                        "email": "alice@example.org",
                        "email_verified": True,
                        "iat": int(time.time()),
                        "exp": int(time.time()) + 300,
                    },
                    priv,
                    algorithm="ES256",
                    headers={"kid": "azoa-es256-1"},
                )
                return httpx.Response(200, json={"access_token": "tok2", "id_token": id_token})
            if request.url.path.endswith("/.well-known/jwks.json"):
                return httpx.Response(200, json=jwks)
            return httpx.Response(404)

        with patch(
            "neos_agent.api.oauth.httpx.AsyncClient",
            side_effect=lambda *a, **kw: real_async_client(transport=httpx.MockTransport(mock_email_handler)),
        ):
            _, login_cb = await app.asgi_client.get(
                "/api/v1/auth/oauth/azoa/callback?" + urlencode({"code": "auth-code-2", "state": login_state}),
                headers={"cookie": f"{OAUTH_TX_COOKIE}={login_tx}"},
                follow_redirects=False,
            )
        assert login_cb.status_code == 302
        async with sf() as s:
            new_ext = await s.scalar(
                select(UserExternalIdentity).where(
                    UserExternalIdentity.provider == "azoa",
                    UserExternalIdentity.subject == "brand-new-azoa-sub",
                )
            )
            assert new_ext is not None
            assert new_ext.user_id != existing_email_user_id  # NEVER auto-linked by email!
            assert new_ext.verified_email == "alice@example.org"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 3. Universal Profile Ed25519 Ticket Verification + DB Nonce Replay Rejection
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_universal_profile_ed25519_ticket_and_db_nonce_replay_rejection():
    engine, sf, _ = await _setup_db()
    up_signing_key = SigningKey.generate()
    up_pub_hex = up_signing_key.verify_key.encode().hex()

    settings = _make_settings(
        UP_API="https://api.tribematch.test/api/v1/up",
        UP_SITE="neos-test",
        UP_CONNECTION_CODE="secret-up-code",
    )
    app = _create_app(sf, settings)

    try:
        _, prov_resp = await app.asgi_client.get("/api/v1/auth/oauth/providers")
        assert any(p["id"] == "universal_profile" for p in prov_resp.json["providers"])

        note = {
            "type": "connect_handback",
            "issuer": "tribe-match",
            "nonce": "up-nonce-unique-001",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
            "body": {
                "site": "neos-test",
                "person_id": "up-person-42",
                "did": "did:key:z6MkUPPerson42",
                "display_name": "Kora",
                "is_test": False,
                "public_profile_url": "https://omnione.world/u/kora",
            },
        }
        sig_hex = up_signing_key.sign(up_canonical(note)).signature.hex()

        badge_calls: list[dict] = []

        def mock_up_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/public-key"):
                return httpx.Response(200, json={"public_key": up_pub_hex})
            if request.url.path.endswith("/exchange"):
                return httpx.Response(200, json={"note": note, "signature": sig_hex})
            if request.url.path.endswith("/level"):
                badge_calls.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(404)

        real_async_client = httpx.AsyncClient
        with patch(
            "neos_agent.services.universal_profile.httpx.AsyncClient",
            side_effect=lambda *a, **kw: real_async_client(transport=httpx.MockTransport(mock_up_handler)),
        ):
            # First exchange succeeds and persists ExternalTicketNonce + UserExternalIdentity
            _, first = await app.asgi_client.post(
                "/api/v1/auth/oauth/universal_profile/callback",
                json={"ticket": "ticket-once-001"},
            )
            assert first.status_code == 200
            assert first.json["authenticated"] is True
            assert first.json["subject"] == "up-person-42"

            # Second exchange with same nonce is rejected via DB unique constraint!
            _, replay = await app.asgi_client.post(
                "/api/v1/auth/oauth/universal_profile/callback",
                json={"ticket": "ticket-once-001"},
            )
            assert replay.status_code == 401
            assert replay.json["error"] == "nonce"

            # Optional Builder / Co-Creator level badge sync
            synced = await sync_level_badge(settings, person_id="up-person-42", level="Builder")
            assert synced is True
            assert badge_calls == [{
                "site": "neos-test",
                "code": "secret-up-code",
                "person_id": "up-person-42",
                "level": "Builder",
            }]

        async with sf() as s:
            nonce_row = await s.scalar(
                select(ExternalTicketNonce).where(ExternalTicketNonce.nonce == "up-nonce-unique-001")
            )
            assert nonce_row is not None
            ext = await s.scalar(
                select(UserExternalIdentity).where(
                    UserExternalIdentity.provider == "universal_profile",
                    UserExternalIdentity.subject == "up-person-42",
                )
            )
            assert ext is not None
            assert ext.correlation_id == "up-person-42"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 4. Tier 0 Member Consents -> skipped_unlinked -> Links Tier 1 -> One-Click
#    Replay -> Worker Dispatches with Idempotency-Key -> applied AzoaActiveEffect
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_tier0_skipped_unlinked_then_tier1_replay_and_applied_effect():
    engine, sf, eco_id = await _setup_db()
    settings = _make_settings(AZOA_ENFORCEMENT_ENABLED=True)
    app = _create_app(sf, settings)
    register_azoa_hooks()

    try:
        user_id = uuid.uuid4()
        member_id = uuid.uuid4()
        agr_id = uuid.uuid4()
        binding_id = uuid.uuid4()

        async with sf() as s:
            s.info["settings"] = settings
            user = User(id=user_id, did="did:key:z6MkTier0GovMember", display_name="River")
            s.add(user)
            await s.flush()
            member = Member(
                id=member_id,
                ecosystem_id=eco_id,
                user_id=user.id,
                member_id="mem-river",
                display_name="River",
                current_status="active",
                role="user",
            )
            s.add(member)
            s.add(
                AzoaEcosystemConfig(
                    id=uuid.uuid4(),
                    ecosystem_id=eco_id,
                    enabled=True,
                    azoa_base_url="https://azoa.example.org",
                    azoa_tenant_id="tenant-eco-1",
                    azoa_api_key="azoa-key-123",
                )
            )
            agreement = Agreement(
                id=agr_id,
                ecosystem_id=eco_id,
                agreement_id="AGR-ROLE-01",
                type="role",
                title="Stewardship Role Charter",
                version="1.0",
                status="active",
                version_fingerprint="fp-role-v1",
            )
            s.add(agreement)
            await s.flush()
            binding = AzoaAgreementBinding(
                id=binding_id,
                ecosystem_id=eco_id,
                agreement_id=agr_id,
                binding_type="role_credential",
                config_json={"role": "circle_steward", "credential_type": "role_attestation"},
                revoke_on=["consent_withdrawn", "end_membership", "sunset"],
                require_stepup=False,
                is_active=True,
            )
            s.add(binding)
            await s.flush()

            # Tier 0 anonymous member consents -> hook writes skipped_unlinked without failing!
            await emit_domain_occurrence(
                s,
                DomainOccurrence(
                    kind="agreement_consent",
                    action="consented",
                    source=agreement,
                    ecosystem_id=eco_id,
                    actor_user_id=user.id,
                    member_id=member.id,
                    metadata={"agreement_id": str(agr_id), "agreement_version": "1.0"},
                ),
            )
            await s.commit()

        # Verify skipped_unlinked outbox row exists and worker does NOT dispatch it
        expected_key = make_idempotency_key(eco_id, agr_id, "1.0", binding_id, f"member:{member_id}")
        async with sf() as s:
            row = await s.scalar(
                select(AzoaEnforcementOutbox).where(AzoaEnforcementOutbox.idempotency_key == expected_key)
            )
            assert row is not None
            assert row.state == "skipped_unlinked"
            stats = await drain_azoa_outbox(s)
            assert stats["processed"] == 0

        # Member upgrades to Tier 1 (links AZOA) and opts in via API
        session_cookie = await _create_session_cookie(sf, user)
        async with sf() as s:
            s.add(
                UserExternalIdentity(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    provider="azoa",
                    issuer=AZOA_ISSUER,
                    subject="azoa-sub-river",
                    correlation_id="azoa-id-river",
                )
            )
            await s.commit()

        _, pref_resp = await app.asgi_client.put(
            "/api/v1/azoa/me/preference",
            json={"ecosystem_id": str(eco_id), "opt_in": True},
            headers={"cookie": f"neos_session={session_cookie}"},
        )
        assert pref_resp.status_code == 200
        assert pref_resp.json["opted_in"] is True

        # One-click replay transitions skipped_unlinked -> pending (idempotently!)
        _, replay_resp = await app.asgi_client.post(
            "/api/v1/azoa/me/replay-pending",
            json={"ecosystem_id": str(eco_id)},
            headers={"cookie": f"neos_session={session_cookie}"},
        )
        assert replay_resp.status_code == 200
        assert replay_resp.json["replayed_count"] == 1

        # Second replay is a no-op
        _, replay_again = await app.asgi_client.post(
            "/api/v1/azoa/me/replay-pending",
            json={"ecosystem_id": str(eco_id)},
            headers={"cookie": f"neos_session={session_cookie}"},
        )
        assert replay_again.json["replayed_count"] == 0

        # Worker dispatches with Idempotency-Key header and records applied AzoaActiveEffect
        dispatched: list[tuple[str, str, dict, dict]] = []

        def mock_azoa(request: httpx.Request) -> httpx.Response:
            dispatched.append((
                request.method,
                str(request.url),
                dict(request.headers),
                json.loads(request.content.decode("utf-8")),
            ))
            return httpx.Response(201, json={"resource_id": "cred-nonkyc-999", "status": "issued"})

        async with sf() as s:
            async with httpx.AsyncClient(transport=httpx.MockTransport(mock_azoa)) as http_client:
                stats = await drain_azoa_outbox(s, http_client=http_client)
            await s.commit()

        assert stats["applied"] == 1
        assert len(dispatched) == 1
        method, url, headers, body = dispatched[0]
        assert method == "POST"
        assert url == "https://azoa.example.org/api/tenant/credentials/role-attestation"
        assert headers["idempotency-key"] == expected_key
        assert body["subject"] == "azoa-sub-river"
        assert body["non_financial"] is True

        async with sf() as s:
            row = await s.scalar(
                select(AzoaEnforcementOutbox).where(AzoaEnforcementOutbox.idempotency_key == expected_key)
            )
            assert row.state == "applied"
            assert row.azoa_receipt_json["resource_id"] == "cred-nonkyc-999"

            effect = await s.scalar(
                select(AzoaActiveEffect).where(AzoaActiveEffect.member_id == member_id)
            )
            assert effect is not None
            assert effect.effect_kind == "role_credential"
            assert effect.external_resource_id == "cred-nonkyc-999"
            assert effect.revoked_at is None
    finally:
        unregister_azoa_hooks()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 5. AZOA-APPROVE-v2 Composite Step-Up Gate Verification
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_azoa_approve_v2_stepup_gate_verifies_keyset_and_wysiwys_digest():
    engine, sf, eco_id = await _setup_db()
    settings = _make_settings(AZOA_ENFORCEMENT_ENABLED=True)
    app = _create_app(sf, settings)
    register_azoa_hooks()

    try:
        steward_user_id = uuid.uuid4()
        steward_member_id = uuid.uuid4()
        agr_id = uuid.uuid4()
        binding_id = uuid.uuid4()

        async with sf() as s:
            s.info["settings"] = settings
            steward_user = User(id=steward_user_id, did="did:key:z6MkSteward", display_name="StewardKai")
            s.add(steward_user)
            await s.flush()
            s.add(
                Member(
                    id=steward_member_id,
                    ecosystem_id=eco_id,
                    user_id=steward_user_id,
                    member_id="mem-steward-kai",
                    display_name="StewardKai",
                    current_status="active",
                    role="admin",
                )
            )
            s.add(
                AzoaEcosystemConfig(
                    id=uuid.uuid4(),
                    ecosystem_id=eco_id,
                    enabled=True,
                    azoa_base_url="https://azoa.example.org",
                    azoa_tenant_id="tenant-eco-stepup",
                )
            )
            agreement = Agreement(
                id=agr_id,
                ecosystem_id=eco_id,
                agreement_id="AGR-ESCROW-01",
                type="treasury",
                title="Milestone Escrow Hold",
                version="1.0",
                status="draft",
                version_fingerprint="sha256-agr-fp-abc123",
            )
            s.add(agreement)
            await s.flush()
            s.add(
                AzoaAgreementBinding(
                    id=binding_id,
                    ecosystem_id=eco_id,
                    agreement_id=agr_id,
                    binding_type="escrow_hold",
                    config_json={"amount": 5000, "currency": "USD", "escrow_account_id": "esc-1"},
                    require_stepup=True,
                    is_active=True,
                )
            )
            await s.flush()

            # Simulate agreement transition to active via act_gates listener
            agreement.status = "active"
            for listener in list(act_gates._TRANSITION_LISTENERS):
                await listener(s, act_gates.Transition(agreement, "draft", "active", False, None))
            await s.commit()

        async with sf() as s:
            outbox = await s.scalar(
                select(AzoaEnforcementOutbox).where(AzoaEnforcementOutbox.binding_id == binding_id)
            )
            assert outbox is not None
            assert outbox.state == "awaiting_stepup"
            outbox_id = outbox.id
            # Worker must NOT dispatch awaiting_stepup rows
            stats = await drain_azoa_outbox(s)
            assert stats["processed"] == 0

        # Build a real AZOA-APPROVE-v2 envelope signed by a server-enrolled P-256 key
        es256_priv, es256_pub_bytes, _ = _generate_es256_jwk("dev-es256-1")
        enrolled_keys = [
            {
                "alg": "ES256",
                "keyId": "dev-es256-1",
                "publicKey": _b64url(es256_pub_bytes),
            }
        ]
        # Persist enrolled keys on the steward's server-trusted AZOA external identity
        async with sf() as s:
            s.add(
                UserExternalIdentity(
                    id=uuid.uuid4(),
                    user_id=steward_user_id,
                    provider="azoa",
                    issuer=AZOA_ISSUER,
                    subject="azoa-sub-steward",
                    correlation_id="azoa-id-steward",
                    metadata_json={"enrolled_keys": enrolled_keys},
                )
            )
            await s.commit()

        detail = {
            "agreement_id": str(agr_id),
            "version_fingerprint": "sha256-agr-fp-abc123",
            "amount": 5000,
        }
        approval_req = {
            "context": APPROVAL_CONTEXT_V2,
            "requestId": "req-stepup-001",
            "issuer": AZOA_ISSUER,
            "audience": "neos-node",
            "subject": "azoa-sub-steward",
            "deviceId": "dev-1",
            "keySetDigest": compute_key_set_digest(enrolled_keys),
            "action": {
                "kind": "escrow_hold",
                "summary": "Release milestone escrow hold",
                "detail": detail,
                "digest": digest_action_detail(detail),
            },
            "issuedAt": int(time.time()) - 5,
            "expiresAt": int(time.time()) + 300,
        }
        sig_raw = _sign_es256_p1363(es256_priv, canonical_json(approval_req).encode("utf-8"))
        valid_envelope = {
            "request": approval_req,
            "signatures": [{"alg": "ES256", "keyId": "dev-es256-1", "sig": _b64url(sig_raw)}],
        }

        steward_cookie = await _create_session_cookie(sf, steward_user)

        # Adversarial bypass attempt: attacker generates a throwaway P-256 keypair, signs
        # the envelope with it, and supplies attacker-controlled enrolled_keys + required_algorithms
        # in the HTTP body. Server MUST ignore request-supplied enrolled_keys and reject (422).
        rogue_priv, rogue_pub_bytes, _ = _generate_es256_jwk("rogue-throwaway-1")
        rogue_keys = [
            {
                "alg": "ES256",
                "keyId": "rogue-throwaway-1",
                "publicKey": _b64url(rogue_pub_bytes),
            }
        ]
        rogue_req = json.loads(json.dumps(approval_req))
        rogue_req["keySetDigest"] = compute_key_set_digest(rogue_keys)
        rogue_sig = _sign_es256_p1363(rogue_priv, canonical_json(rogue_req).encode("utf-8"))
        rogue_envelope = {
            "request": rogue_req,
            "signatures": [{"alg": "ES256", "keyId": "rogue-throwaway-1", "sig": _b64url(rogue_sig)}],
        }
        _, bypass_resp = await app.asgi_client.post(
            f"/api/v1/azoa/outbox/{outbox_id}/stepup",
            json={
                "envelope": rogue_envelope,
                "enrolled_keys": rogue_keys,
                "required_algorithms": ["ES256"],
                "expected_audience": "neos-node",
            },
            headers={"cookie": f"neos_session={steward_cookie}"},
        )
        assert bypass_resp.status_code == 422
        assert bypass_resp.json["reason"] == "KEYSET_MISMATCH"

        # Unhappy path: tampered keySetDigest is rejected with 422
        tampered = json.loads(json.dumps(valid_envelope))
        tampered["request"]["keySetDigest"] = "sha3-256:" + ("0" * 64)
        _, bad_resp = await app.asgi_client.post(
            f"/api/v1/azoa/outbox/{outbox_id}/stepup",
            json={"envelope": tampered},
            headers={"cookie": f"neos_session={steward_cookie}"},
        )
        assert bad_resp.status_code == 422
        assert bad_resp.json["reason"] == "KEYSET_MISMATCH"

        # Happy path: valid AZOA-APPROVE-v2 envelope (verified against server-stored keys) releases row to pending
        _, ok_resp = await app.asgi_client.post(
            f"/api/v1/azoa/outbox/{outbox_id}/stepup",
            json={"envelope": valid_envelope},
            headers={"cookie": f"neos_session={steward_cookie}"},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json["released"] is True
        assert ok_resp.json["outbox"]["state"] == "pending"

        # Worker now dispatches the released escrow_hold with stepup_envelope attached
        seen_bodies: list[dict] = []

        def mock_hold(request: httpx.Request) -> httpx.Response:
            seen_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"resource_id": "hold-xyz-1"})

        async with sf() as s:
            async with httpx.AsyncClient(transport=httpx.MockTransport(mock_hold)) as client:
                stats = await drain_azoa_outbox(s, http_client=client)
            await s.commit()

        assert stats["applied"] == 1
        assert seen_bodies[0]["stepup_envelope"]["request"]["context"] == APPROVAL_CONTEXT_V2
    finally:
        unregister_azoa_hooks()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. Automatic Revocation Symmetry (Consent Withdrawal, Exit, Sunset) +
#    Workflow Signals on TestReport(passed) & ReviewRecord(renewed)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_revocation_symmetry_and_workflow_signals():
    engine, sf, eco_id = await _setup_db()
    settings = _make_settings(AZOA_ENFORCEMENT_ENABLED=True)
    register_azoa_hooks()

    try:
        user_id = uuid.uuid4()
        member_id = uuid.uuid4()
        agr1_id = uuid.uuid4()
        agr2_id = uuid.uuid4()
        prop_id = uuid.uuid4()

        async with sf() as s:
            s.info["settings"] = settings
            user = User(id=user_id, did="did:key:z6MkExitMember", display_name="Sage")
            s.add(user)
            await s.flush()
            member = Member(
                id=member_id,
                ecosystem_id=eco_id,
                user_id=user_id,
                member_id="mem-sage",
                display_name="Sage",
                current_status="active",
                role="user",
            )
            s.add(member)
            s.add(
                UserExternalIdentity(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    provider="azoa",
                    issuer=AZOA_ISSUER,
                    subject="azoa-sub-sage",
                    correlation_id="azoa-id-sage",
                )
            )
            s.add(
                AzoaEcosystemConfig(
                    id=uuid.uuid4(),
                    ecosystem_id=eco_id,
                    enabled=True,
                    azoa_base_url="https://azoa.example.org",
                    azoa_tenant_id="tenant-eco-rev",
                )
            )
            agr1 = Agreement(
                id=agr1_id,
                ecosystem_id=eco_id,
                agreement_id="AGR-INV-1",
                type="access",
                title="Zone Access",
                version="1.0",
                status="active",
            )
            agr2 = Agreement(
                id=agr2_id,
                ecosystem_id=eco_id,
                agreement_id="AGR-ROLE-2",
                type="role",
                title="Role Access",
                version="1.0",
                status="active",
            )
            s.add_all([agr1, agr2])
            await s.flush()

            b1 = AzoaAgreementBinding(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                agreement_id=agr1_id,
                binding_type="action_invite",
                config_json={"action_id": "zone-alpha"},
                is_active=True,
            )
            b2 = AzoaAgreementBinding(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                agreement_id=agr2_id,
                binding_type="role_credential",
                config_json={"role": "builder"},
                is_active=True,
            )
            prop = Proposal(
                id=prop_id,
                ecosystem_id=eco_id,
                proposal_id="PROP-SIG-1",
                type="agreement",
                title="Signal Proposal",
                status="testing",
                registered_agreement_id=agr2_id,
            )
            s.add_all([b1, b2, prop])
            await s.flush()

            b_sig = AzoaAgreementBinding(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                proposal_id=prop_id,
                agreement_id=agr2_id,
                binding_type="workflow_signal",
                config_json={"run_id": "run-77", "signal_name": "gate_cleared"},
                is_active=True,
            )
            eff1 = AzoaActiveEffect(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                agreement_id=agr1_id,
                agreement_version="1.0",
                binding_id=b1.id,
                member_id=member_id,
                effect_kind="action_invite",
                external_resource_id="invite-alpha-1",
            )
            eff2 = AzoaActiveEffect(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                agreement_id=agr2_id,
                agreement_version="1.0",
                binding_id=b2.id,
                member_id=member_id,
                effect_kind="role_credential",
                external_resource_id="cred-builder-2",
            )
            s.add_all([b_sig, eff1, eff2])
            await s.flush()

            # A. Consent withdrawal on agr1 revokes eff1 only
            await emit_domain_occurrence(
                s,
                DomainOccurrence(
                    kind="agreement_consent",
                    action="withdrawn",
                    source=agr1,
                    ecosystem_id=eco_id,
                    actor_user_id=user_id,
                    member_id=member_id,
                    metadata={"agreement_id": str(agr1_id)},
                ),
            )

            # B. TestReport(outcome="passed") and ReviewRecord(outcome="renewed") enqueue workflow_signal
            tr = ProposalTestReport(id=uuid.uuid4(), proposal_id=prop_id, outcome="passed")
            rr = ReviewRecord(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                review_id="REV-1",
                agreement_id=agr2_id,
                review_type="scheduled",
                outcome="renewed",
            )
            s.add_all([tr, rr])
            await s.flush()
            await emit_domain_occurrence(
                s,
                DomainOccurrence(kind="test_report", action="passed", source=tr, ecosystem_id=eco_id),
            )
            await emit_domain_occurrence(
                s,
                DomainOccurrence(kind="agreement_review", action="renewed", source=rr, ecosystem_id=eco_id),
            )

            # C. end_membership revokes remaining active effects AND tenant participation consent!
            await end_membership(s, member, actor=None, notes="Voluntary exit")
            await s.commit()

        calls: list[tuple[str, str]] = []

        def mock_azoa(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path))
            return httpx.Response(200, json={"ok": True})

        async with sf() as s:
            async with httpx.AsyncClient(transport=httpx.MockTransport(mock_azoa)) as client:
                stats = await drain_azoa_outbox(s, http_client=client)
            await s.commit()

        assert stats["applied"] >= 4
        assert ("DELETE", "/api/action/zone-alpha/invite/azoa-sub-sage") in calls
        assert ("POST", "/api/tenant/effects/cred-builder-2/revoke") in calls
        assert ("DELETE", "/api/tenant/consent/azoa-sub-sage") in calls
        assert calls.count(("POST", "/api/action/runs/run-77/signal")) == 2

        async with sf() as s:
            e1 = await s.get(AzoaActiveEffect, eff1.id)
            e2 = await s.get(AzoaActiveEffect, eff2.id)
            assert e1.revoked_at is not None
            assert e2.revoked_at is not None
    finally:
        unregister_azoa_hooks()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 7. Cross-Tenant Binding Isolation, DecisionRecord.record_id Lookup,
#    and Server-Enforced Step-Up Algorithm Policy (Adversarial Verifier fixes)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cross_tenant_binding_rejected_decision_record_id_populated_and_alg_policy_enforced():
    engine, sf, eco_a_id = await _setup_db()
    settings = _make_settings(
        AZOA_ENFORCEMENT_ENABLED=True,
        AZOA_STEPUP_REQUIRED_ALGORITHMS="ES256,ML-DSA-65",
    )
    app = _create_app(sf, settings)
    register_azoa_hooks()

    try:
        eco_b_id = uuid.uuid4()
        steward_a_uid = uuid.uuid4()
        agr_a_id = uuid.uuid4()
        agr_b_id = uuid.uuid4()
        prop_a_id = uuid.uuid4()
        prop_b_id = uuid.uuid4()

        es256_priv, es256_pub_bytes, _ = _generate_es256_jwk("steward-es256-only")
        steward_keys = [
            {"alg": "ES256", "keyId": "steward-es256-only", "publicKey": _b64url(es256_pub_bytes)}
        ]

        async with sf() as s:
            s.info["settings"] = settings
            s.add(Ecosystem(id=eco_b_id, name="Other Eco B", status="active", visibility="private"))
            steward_a = User(id=steward_a_uid, did="did:key:z6MkStewardEcoA", display_name="Steward A")
            s.add(steward_a)
            await s.flush()
            s.add(
                Member(
                    id=uuid.uuid4(),
                    ecosystem_id=eco_a_id,
                    user_id=steward_a_uid,
                    member_id="mem-steward-a",
                    display_name="Steward A",
                    current_status="active",
                    role="admin",
                )
            )
            s.add(
                UserExternalIdentity(
                    id=uuid.uuid4(),
                    user_id=steward_a_uid,
                    provider="azoa",
                    issuer=AZOA_ISSUER,
                    subject="azoa-sub-steward-a",
                    metadata_json={"enrolled_keys": steward_keys},
                )
            )
            s.add(
                AzoaEcosystemConfig(
                    id=uuid.uuid4(),
                    ecosystem_id=eco_a_id,
                    enabled=True,
                    azoa_base_url="https://azoa.example.org",
                    azoa_tenant_id="tenant-eco-a",
                )
            )
            agr_a = Agreement(
                id=agr_a_id,
                ecosystem_id=eco_a_id,
                agreement_id="AGR-A-1",
                type="treasury",
                title="Eco A Treasury",
                version="1.0",
                status="draft",
                version_fingerprint="fp-a-1",
            )
            agr_b = Agreement(
                id=agr_b_id,
                ecosystem_id=eco_b_id,
                agreement_id="AGR-B-1",
                type="treasury",
                title="Eco B Treasury",
                version="1.0",
                status="active",
            )
            prop_a = Proposal(
                id=prop_a_id,
                ecosystem_id=eco_a_id,
                proposal_id="PROP-A-1",
                type="agreement",
                title="Eco A Proposal",
                status="ratified",
                registered_agreement_id=agr_a_id,
            )
            prop_b = Proposal(
                id=prop_b_id,
                ecosystem_id=eco_b_id,
                proposal_id="PROP-B-1",
                type="agreement",
                title="Eco B Proposal",
                status="ratified",
                registered_agreement_id=agr_b_id,
            )
            s.add_all([agr_a, agr_b, prop_a, prop_b])
            await s.flush()
            s.add(
                DecisionRecord(
                    id=uuid.uuid4(),
                    ecosystem_id=eco_a_id,
                    record_id="DEC-2026-AZOA-01",
                    source_proposal_id=prop_a_id,
                    source_agreement_id=agr_a_id,
                    status="active",
                )
            )
            await s.commit()

        steward_cookie = await _create_session_cookie(sf, steward_a)

        # 1. Cross-tenant agreement_id and proposal_id MUST be rejected with 404
        _, cross_agr = await app.asgi_client.post(
            f"/api/v1/azoa/ecosystems/{eco_a_id}/bindings",
            json={"agreement_id": str(agr_b_id), "binding_type": "escrow_hold"},
            headers={"cookie": f"neos_session={steward_cookie}"},
        )
        assert cross_agr.status_code == 404

        _, cross_prop = await app.asgi_client.post(
            f"/api/v1/azoa/ecosystems/{eco_a_id}/bindings",
            json={"proposal_id": str(prop_b_id), "binding_type": "workflow_signal"},
            headers={"cookie": f"neos_session={steward_cookie}"},
        )
        assert cross_prop.status_code == 404

        # 2. Same-ecosystem binding creation succeeds (201)
        _, ok_bind = await app.asgi_client.post(
            f"/api/v1/azoa/ecosystems/{eco_a_id}/bindings",
            json={
                "agreement_id": str(agr_a_id),
                "proposal_id": str(prop_a_id),
                "binding_type": "escrow_hold",
                "config_json": {"amount": 250, "currency": "USD"},
                "require_stepup": True,
            },
            headers={"cookie": f"neos_session={steward_cookie}"},
        )
        assert ok_bind.status_code == 201
        binding_id = uuid.UUID(ok_bind.json["id"])

        # 3. Activating proposal-registered agreement looks up DecisionRecord.record_id without AttributeError
        async with sf() as s:
            s.info["settings"] = settings
            agr = await s.get(Agreement, agr_a_id)
            agr.status = "active"
            for listener in list(act_gates._TRANSITION_LISTENERS):
                await listener(s, act_gates.Transition(agr, "draft", "active", False, None))
            await s.commit()

        async with sf() as s:
            outbox = await s.scalar(
                select(AzoaEnforcementOutbox).where(AzoaEnforcementOutbox.binding_id == binding_id)
            )
            assert outbox is not None
            assert outbox.state == "awaiting_stepup"
            assert outbox.payload_json["decision_record_id"] == "DEC-2026-AZOA-01"
            outbox_id = outbox.id

        # 4. Server-enforced AZOA_STEPUP_REQUIRED_ALGORITHMS="ES256,ML-DSA-65" cannot be
        #    downgraded by passing required_algorithms=["ES256"] in the HTTP body.
        detail = {
            "decision_record_id": "DEC-2026-AZOA-01",
            "agreement_id": str(agr_a_id),
            "version_fingerprint": "fp-a-1",
        }
        req = {
            "context": APPROVAL_CONTEXT_V2,
            "requestId": "req-downgrade-1",
            "issuer": AZOA_ISSUER,
            "audience": "neos-node",
            "subject": "azoa-sub-steward-a",
            "deviceId": "dev-a",
            "keySetDigest": compute_key_set_digest(steward_keys),
            "action": {
                "kind": "escrow_hold",
                "summary": "Attempt downgrade",
                "detail": detail,
                "digest": digest_action_detail(detail),
            },
            "issuedAt": int(time.time()) - 5,
            "expiresAt": int(time.time()) + 300,
        }
        sig_raw = _sign_es256_p1363(es256_priv, canonical_json(req).encode("utf-8"))
        env = {
            "request": req,
            "signatures": [{"alg": "ES256", "keyId": "steward-es256-only", "sig": _b64url(sig_raw)}],
        }
        _, downgrade_resp = await app.asgi_client.post(
            f"/api/v1/azoa/outbox/{outbox_id}/stepup",
            json={"envelope": env, "required_algorithms": ["ES256"]},
            headers={"cookie": f"neos_session={steward_cookie}"},
        )
        assert downgrade_resp.status_code == 422
        assert downgrade_resp.json["reason"] == "POLICY_UNMET:ML-DSA-65"
    finally:
        unregister_azoa_hooks()
        await engine.dispose()


def test_azoa_approve_v2_matches_cross_runtime_kat_fixture():
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "azoa-approve-v2-kat.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))

    enrolled_keys = [
        {
            "alg": entry["alg"],
            "keyId": entry["keyId"],
            "publicKey": entry["publicKeyBase64Url"],
        }
        for entry in fixture["enrolledKeys"]
    ]

    expected = fixture["expected"]
    assert compute_key_set_digest(enrolled_keys) == expected["keySetDigest"]
    assert digest_action_detail(fixture["detail"]) == expected["actionDigest"]

    for case_name in ("withAudience", "withoutAudience"):
        case = expected["cases"][case_name]
        canonical = canonical_json(case["request"])
        assert canonical == case["canonicalJson"]
        payload_digest = f"sha3-256:{hashlib.sha3_256(canonical.encode('utf-8')).hexdigest()}"
        assert payload_digest == case["signingPayloadSha3_256"]
