"""Wave 0 security & tenancy regression tests through real Sanic public seams.

Covers:
1. `api/decisions.py` fail-closed tenancy (cross-ecosystem list & detail + spoofed cookie)
2. CSRF Origin / Sec-Fetch-Site enforcement and `SameSite=Lax` session cookies
3. Auth sliding-window rate-limiting (429 + Retry-After, per-IP isolation)
4. Steward-only vacant admin seat claim (`POST /api/v1/ecosystems/:id/admins/claim`)
5. Stage 2 blueprint wiring on `create_app()` & fail-closed AZOA disabled status
"""

from __future__ import annotations

import datetime as dt
import json as json_lib
import uuid
from urllib.parse import unquote

import pytest
from sanic import Sanic
from sanic.response import json as json_response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import neos_agent.db.course_models  # noqa: F401 — register course/quiz tables
from neos_agent.api.auth import auth_api_bp, auth_rate_limiter
from neos_agent.api.bridge import bridge_api_bp
from neos_agent.api.charter_pool import charter_pool_api_bp
from neos_agent.api.decisions import decisions_api_bp
from neos_agent.api.device_journey import device_journey_api_bp
from neos_agent.api.ecosystems import ecosystems_api_bp
from neos_agent.api.errors import register_api_errors
from neos_agent.api.guards import default_member
from neos_agent.api.rooms import rooms_api_bp
from neos_agent.auth.ecosystem_scope import EcosystemScope
from neos_agent.auth.middleware import (
    is_public_route,
    make_session_cookie,
    verify_csrf_request,
    verify_session_cookie,
)
from neos_agent.config import Settings
from neos_agent.db.models import (
    AuthSession,
    Base,
    DecisionRecord,
    Ecosystem,
    Member,
    User,
)
from neos_agent.db.session import create_db_engine
from neos_agent.integrations.azoa import azoa_api_bp
from neos_agent.main import create_app


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    auth_rate_limiter.clear()
    yield
    auth_rate_limiter.clear()


async def _make_test_app(*, azoa_enabled: bool = False):
    """Build a fast Sanic app with the real blueprints, error handler, and auth/CSRF middleware."""
    engine = await create_db_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    settings = Settings(
        DATABASE_URL="sqlite+aiosqlite://",
        SESSION_SECRET="wave0-test-secret-0123456789abcdef",
        CORS_ORIGINS="http://localhost:5173",
        FRONTEND_URL="http://localhost:5173",
        AZOA_ENFORCEMENT_ENABLED=azoa_enabled,
    )
    app = Sanic(f"wave0-test-{uuid.uuid4().hex[:8]}")
    app.ctx.db = sf
    app.ctx.db_engine = engine
    app.ctx.settings = settings

    for bp in (
        auth_api_bp,
        decisions_api_bp,
        ecosystems_api_bp,
        rooms_api_bp,
        bridge_api_bp,
        device_journey_api_bp,
        charter_pool_api_bp,
        azoa_api_bp,
    ):
        app.blueprint(bp)
    register_api_errors(app)

    @app.on_request
    async def _auth_and_csrf_middleware(request):
        request.ctx.platform_admin = False
        request.ctx.node_admin = False
        request.ctx.platform_admin_member = None
        request.ctx.user = None
        request.ctx.member = None
        request.ctx.ecosystems = []
        request.ctx.selected_ecosystem_ids = []
        request.ctx.authorized_ecosystem_ids = []
        request.ctx.ecosystem_scope = EcosystemScope.empty()

        if request.method == "OPTIONS":
            return None

        csrf_error = verify_csrf_request(request, settings)
        if csrf_error is not None:
            return json_response({"error": csrf_error, "code": "CSRF_ORIGIN_DENIED"}, status=403)

        cookie = request.cookies.get("neos_session")
        user = None
        if cookie:
            sid = verify_session_cookie(cookie, settings.SESSION_SECRET)
            if sid:
                async with sf() as db:
                    auth_session = await db.scalar(
                        select(AuthSession).where(
                            AuthSession.id == uuid.UUID(sid),
                            AuthSession.expires_at > dt.datetime.now(dt.timezone.utc),
                        )
                    )
                    if auth_session is not None:
                        u = await db.get(User, auth_session.user_id)
                        if u is not None and u.disabled_at is None:
                            user = u

        if not is_public_route(request.path, request.method) and user is None:
            return json_response({"error": "Unauthorized"}, status=401)

        if user is not None:
            request.ctx.user = user
            raw_sel = request.cookies.get("neos_selected_ecosystems")
            selected_ids: list[uuid.UUID] = []
            if raw_sel:
                try:
                    parsed = json_lib.loads(unquote(raw_sel))
                    if isinstance(parsed, list):
                        selected_ids = [uuid.UUID(i) for i in parsed[:10]]
                except (json_lib.JSONDecodeError, ValueError):
                    selected_ids = []
            async with sf() as db:
                active_ids = list(
                    (
                        await db.execute(
                            select(Member.ecosystem_id)
                            .where(Member.user_id == user.id, Member.current_status == "active")
                            .order_by(Member.created_at, Member.id)
                        )
                    ).scalars().all()
                )
                all_auth = set(active_ids)
                valid_selected = [eid for eid in selected_ids if eid in all_auth]
                if not valid_selected and active_ids:
                    valid_selected = [active_ids[0]]
                ecos = (
                    list((await db.execute(select(Ecosystem).where(Ecosystem.id.in_(valid_selected)))).scalars().all())
                    if valid_selected
                    else []
                )
                eco_ids = [e.id for e in ecos]
                request.ctx.member = await default_member(
                    db, user.id, selected_ids=eco_ids, authorized_ids=list(all_auth)
                )
                request.ctx.ecosystems = ecos
                request.ctx.selected_ecosystem_ids = eco_ids
                request.ctx.authorized_ecosystem_ids = list(all_auth)
                request.ctx.ecosystem_scope = EcosystemScope.from_ecosystems(ecos, eco_ids)
        return None

    return app, sf, engine, settings


async def _seed_user_and_session(
    sf,
    settings: Settings,
    *,
    ecosystem_id: uuid.UUID,
    display_name: str,
    role: str = "user",
    profile: str = "member",
    status: str = "active",
) -> tuple[User, Member, str]:
    user_id = uuid.uuid4()
    member_id = uuid.uuid4()
    session_id = uuid.uuid4()
    user = User(
        id=user_id,
        did=f"did:key:zWave0{user_id.hex[:16]}",
        display_name=display_name,
        username=f"user_{user_id.hex[:10]}",
    )
    member = Member(
        id=member_id,
        ecosystem_id=ecosystem_id,
        user_id=user_id,
        member_id=f"MEM-{member_id.hex[:8]}",
        display_name=display_name,
        role=role,
        profile=profile,
        current_status=status,
    )
    auth_session = AuthSession(
        id=session_id,
        user_id=user_id,
        expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=4),
    )
    async with sf() as db:
        db.add_all([user, member, auth_session])
        await db.commit()
    cookie = make_session_cookie(str(session_id), settings.SESSION_SECRET)
    return user, member, cookie


@pytest.mark.asyncio
async def test_decisions_fail_closed_tenancy():
    app, sf, engine, settings = await _make_test_app()
    try:
        eco_a = Ecosystem(id=uuid.uuid4(), name="Eco Alpha", status="active", visibility="private")
        eco_b = Ecosystem(id=uuid.uuid4(), name="Eco Beta", status="active", visibility="private")
        dec_a = DecisionRecord(
            id=uuid.uuid4(),
            ecosystem_id=eco_a.id,
            record_id="DEC-ALPHA-1",
            date=dt.date(2026, 1, 10),
            holding="Alpha holding",
            status="active",
        )
        dec_b = DecisionRecord(
            id=uuid.uuid4(),
            ecosystem_id=eco_b.id,
            record_id="DEC-BETA-1",
            date=dt.date(2026, 1, 11),
            holding="Beta secret holding",
            status="active",
        )
        async with sf() as db:
            db.add_all([eco_a, eco_b, dec_a, dec_b])
            await db.commit()

        _, _, cookie_a = await _seed_user_and_session(
            sf, settings, ecosystem_id=eco_a.id, display_name="Alice"
        )

        # List only returns Eco Alpha's decision
        _, resp_list = await app.asgi_client.get(
            "/api/v1/decisions",
            headers={"Cookie": f"neos_session={cookie_a}"},
        )
        assert resp_list.status == 200, resp_list.text
        ids = [item["id"] for item in resp_list.json["items"]]
        assert ids == [str(dec_a.id)]

        # Spoofing neos_selected_ecosystems with Eco Beta fails closed to Eco Alpha
        spoofed = json_lib.dumps([str(eco_b.id)])
        _, resp_spoof = await app.asgi_client.get(
            "/api/v1/decisions",
            headers={"Cookie": f"neos_session={cookie_a}; neos_selected_ecosystems={spoofed}"},
        )
        assert resp_spoof.status == 200
        assert [item["id"] for item in resp_spoof.json["items"]] == [str(dec_a.id)]

        # Direct detail fetch of Eco Beta's decision fails closed with 404
        _, resp_detail_b = await app.asgi_client.get(
            f"/api/v1/decisions/{dec_b.id}",
            headers={"Cookie": f"neos_session={cookie_a}"},
        )
        assert resp_detail_b.status == 404

        # Direct detail fetch of own ecosystem's decision succeeds
        _, resp_detail_a = await app.asgi_client.get(
            f"/api/v1/decisions/{dec_a.id}",
            headers={"Cookie": f"neos_session={cookie_a}"},
        )
        assert resp_detail_a.status == 200
        assert resp_detail_a.json["record_id"] == "DEC-ALPHA-1"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_csrf_and_samesite_lax_cookies():
    app, sf, engine, settings = await _make_test_app()
    try:
        eco = Ecosystem(id=uuid.uuid4(), name="OmniOne", status="active", visibility="public")
        async with sf() as db:
            db.add(eco)
            await db.commit()

        # 1. Registration sets neos_session with SameSite=Lax and HttpOnly
        _, reg_resp = await app.asgi_client.post(
            "/api/v1/auth/register",
            json={
                "username": "csrf_tester",
                "password": "StrongPassword!123",
                "display_name": "CSRF Tester",
            },
            headers={"X-Real-IP": "10.0.0.10"},
        )
        assert reg_resp.status in (200, 201), reg_resp.text
        set_cookie_headers = reg_resp.headers.get_list("set-cookie")
        session_cookie_hdr = next(
            (h for h in set_cookie_headers if h.startswith("neos_session=")), ""
        )
        assert "SameSite=Lax" in session_cookie_hdr
        assert "HttpOnly" in session_cookie_hdr

        _, _, cookie = await _seed_user_and_session(
            sf, settings, ecosystem_id=eco.id, display_name="Steward", role="mod"
        )

        # 2. Untrusted Origin on cookie-authenticated POST is blocked with 403 CSRF_ORIGIN_DENIED
        _, resp_evil_origin = await app.asgi_client.post(
            f"/api/v1/ecosystems/{eco.id}/admins/claim",
            json={"designation": "internal"},
            headers={
                "Cookie": f"neos_session={cookie}",
                "Origin": "https://evil.attacker.example",
            },
        )
        assert resp_evil_origin.status == 403
        assert resp_evil_origin.json["code"] == "CSRF_ORIGIN_DENIED"

        # 3. Sec-Fetch-Site: cross-site without Origin is also blocked with 403
        _, resp_cross_site = await app.asgi_client.post(
            f"/api/v1/ecosystems/{eco.id}/admins/claim",
            json={"designation": "internal"},
            headers={
                "Cookie": f"neos_session={cookie}",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert resp_cross_site.status == 403
        assert resp_cross_site.json["code"] == "CSRF_ORIGIN_DENIED"

        # 4. Trusted Origin (FRONTEND_URL) passes CSRF and executes handler
        _, resp_good_origin = await app.asgi_client.post(
            f"/api/v1/ecosystems/{eco.id}/admins/claim",
            json={"designation": "internal"},
            headers={
                "Cookie": f"neos_session={cookie}",
                "Origin": "http://localhost:5173",
            },
        )
        assert resp_good_origin.status in (200, 201), resp_good_origin.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_auth_rate_limiting_blocks_after_threshold():
    app, sf, engine, _ = await _make_test_app()
    try:
        # Login limit is 10 per 60s per client IP
        for i in range(10):
            _, resp = await app.asgi_client.post(
                "/api/v1/auth/login",
                json={"username": f"nobody_{i}", "password": "wrong-password"},
                headers={"X-Real-IP": "198.51.100.42"},
            )
            assert resp.status == 401

        # 11th request from the same IP is rate-limited with 429 + Retry-After
        _, resp_limited = await app.asgi_client.post(
            "/api/v1/auth/login",
            json={"username": "nobody_11", "password": "wrong-password"},
            headers={"X-Real-IP": "198.51.100.42"},
        )
        assert resp_limited.status == 429
        assert int(resp_limited.headers.get("retry-after", "0")) >= 1
        assert resp_limited.json["retry_after"] >= 1

        # A different client IP is isolated and not rate-limited
        _, resp_other_ip = await app.asgi_client.post(
            "/api/v1/auth/login",
            json={"username": "nobody_other", "password": "wrong-password"},
            headers={"X-Real-IP": "198.51.100.99"},
        )
        assert resp_other_ip.status == 401
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_steward_only_admin_claim():
    app, sf, engine, settings = await _make_test_app()
    try:
        eco = Ecosystem(id=uuid.uuid4(), name="Vacant Seat Eco", status="active", visibility="public")
        async with sf() as db:
            db.add(eco)
            await db.commit()

        _, _, member_cookie = await _seed_user_and_session(
            sf, settings, ecosystem_id=eco.id, display_name="Regular Member", role="user", profile="member"
        )
        _, _, steward1_cookie = await _seed_user_and_session(
            sf, settings, ecosystem_id=eco.id, display_name="Steward One", role="mod", profile="member"
        )
        _, _, steward2_cookie = await _seed_user_and_session(
            sf, settings, ecosystem_id=eco.id, display_name="Steward Two", role="admin", profile="member"
        )

        # Ordinary member is refused with 403 ADMIN_REQUIRED
        _, resp_member = await app.asgi_client.post(
            f"/api/v1/ecosystems/{eco.id}/admins/claim",
            json={"designation": "internal"},
            headers={"Cookie": f"neos_session={member_cookie}"},
        )
        assert resp_member.status == 403
        assert resp_member.json["code"] == "ADMIN_REQUIRED"

        # Active steward claims the vacant internal seat
        _, resp_steward1 = await app.asgi_client.post(
            f"/api/v1/ecosystems/{eco.id}/admins/claim",
            json={"designation": "internal"},
            headers={"Cookie": f"neos_session={steward1_cookie}"},
        )
        assert resp_steward1.status == 201, resp_steward1.text

        # Second steward attempting to claim the now-held seat is refused with 403 SEAT_HELD
        _, resp_steward2 = await app.asgi_client.post(
            f"/api/v1/ecosystems/{eco.id}/admins/claim",
            json={"designation": "internal"},
            headers={"Cookie": f"neos_session={steward2_cookie}"},
        )
        assert resp_steward2.status == 403
        assert resp_steward2.json["code"] == "SEAT_HELD"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stage2_blueprints_and_azoa_fail_closed_wiring():
    # 1. Verify create_app() registers all Stage 2 blueprints
    Sanic._app_registry.pop("neos-agent", None)
    wired = create_app(
        settings=Settings(
            DATABASE_URL="sqlite+aiosqlite://",
            SESSION_SECRET="wave0-wiring-check-secret-01234567",
            AZOA_ENFORCEMENT_ENABLED=False,
        )
    )
    bp_names = set(wired.blueprints.keys())
    for expected in ("rooms_api", "bridge_api", "device_journey_api", "charter_pool_api", "azoa_api"):
        assert expected in bp_names, f"Missing Stage 2 blueprint: {expected}"

    # 2. Verify public/protected middleware boundaries and fail-closed AZOA disabled status
    app, sf, engine, settings = await _make_test_app(azoa_enabled=False)
    try:
        eco = Ecosystem(id=uuid.uuid4(), name="Wired Eco", status="active", visibility="public")
        async with sf() as db:
            db.add(eco)
            await db.commit()

        _, _, cookie = await _seed_user_and_session(
            sf, settings, ecosystem_id=eco.id, display_name="Alice", role="admin"
        )

        # /api/v1/rooms/* is public at middleware layer, then fails closed on missing Bearer token
        _, resp_rooms = await app.asgi_client.get("/api/v1/rooms/agreements")
        assert resp_rooms.status in (401, 403)

        # /api/v1/journey-device/challenge is public (returns 400 on missing did, not 401)
        _, resp_challenge = await app.asgi_client.post("/api/v1/journey-device/challenge", json={})
        assert resp_challenge.status == 400

        # /api/v1/journey-device/keys remains protected by session auth
        _, resp_keys_unauth = await app.asgi_client.get("/api/v1/journey-device/keys")
        assert resp_keys_unauth.status == 401

        # /api/v1/azoa/* fails closed with 404 when AZOA_ENFORCEMENT_ENABLED=False
        _, resp_azoa = await app.asgi_client.get(
            f"/api/v1/azoa/ecosystems/{eco.id}/config",
            headers={"Cookie": f"neos_session={cookie}"},
        )
        assert resp_azoa.status == 404
        assert resp_azoa.json["code"] == "AZOA_ENFORCEMENT_DISABLED"

        # /api/v1/charters/* is mounted and responds for authenticated callers
        _, resp_charters = await app.asgi_client.get(
            "/api/v1/charters/canon-packs",
            headers={"Cookie": f"neos_session={cookie}"},
        )
        assert resp_charters.status == 200
    finally:
        await engine.dispose()
