"""Sanic application factory with lifecycle hooks.

Creates a Sanic app that loads the skill registry and initializes
the database on startup, and cleans up on shutdown.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote

import uuid

from sanic import Sanic
from sanic.request import Request
from sanic.response import json as json_response, redirect
from sqlalchemy import select

if TYPE_CHECKING:
    from neos_agent.config import Settings

logger = logging.getLogger(__name__)


def create_app(settings: "Settings | None" = None) -> Sanic:
    """Create and configure the NEOS Agent Sanic application.

    Args:
        settings: Optional Settings instance. If None, loads from environment.

    Returns:
        Configured Sanic application.
    """
    app = Sanic("neos-agent")

    # Load settings — when invoked via ``sanic --factory``, Sanic passes its
    # own argparse.Namespace as the first argument, so we need to check the type.
    from neos_agent.config import Settings, get_settings
    if not isinstance(settings, Settings):
        settings = get_settings()

    app.ctx.settings = settings

    # Configure CORS — sanic-ext reads app.config.CORS_ORIGINS automatically.
    app.config.CORS_ORIGINS = settings.CORS_ORIGINS
    # Credentials cannot be used with wildcard origins per the CORS spec.
    app.config.CORS_SUPPORTS_CREDENTIALS = settings.CORS_ORIGINS != "*"
    app.config.CORS_ALLOW_HEADERS = "content-type,authorization,x-requested-with"
    app.config.CORS_ALLOW_METHODS = "GET,POST,PUT,DELETE,PATCH,OPTIONS"

    # Configure logging
    logging.basicConfig(level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO))

    # Register lifecycle hooks
    @app.before_server_start
    async def load_skills(app):
        """Load skill registry at startup."""
        from neos_agent.skills.registry import SkillRegistry

        registry = SkillRegistry()
        try:
            neos_path = Path(settings.NEOS_CORE_PATH).resolve()
            await registry.load_all(neos_path)
            logger.info("Loaded %d skills from %s", registry.count, neos_path)
        except Exception as e:
            logger.error("Failed to load skills (%s); running in degraded mode", type(e).__name__)

        app.ctx.skills = registry

    @app.before_server_start
    async def init_db(app):
        """Initialize database connection, create tables, and ensure a default ecosystem exists."""
        try:
            from neos_agent.db.session import setup_db
            from neos_agent.db.models import Base
            await setup_db(app, getattr(app, "loop", None))
            import neos_agent.db.course_models  # noqa: F401 — register course/quiz tables
            async with app.ctx.db_engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            logger.info("Database initialized")
            from neos_agent.services.node_admin import initialize_node_support
            await initialize_node_support(app.ctx.db, settings.NODE_ADMIN_BOOTSTRAP_USER_IDS)
        except Exception as e:
            logger.error("Failed to initialize database (%s)", type(e).__name__)
            app.ctx.db = None
            app.ctx.db_engine = None
            return

        # Ensure a default OmniOne ecosystem exists
        try:
            from sqlalchemy import select
            from neos_agent.api.helpers import PLATFORM_HOME_SETTING_KEY
            from neos_agent.db.models import AppSetting, Ecosystem

            async with app.ctx.db() as session:
                result = await session.execute(
                    select(Ecosystem).limit(1)
                )
                if result.scalar_one_or_none() is None:
                    import uuid
                    ecosystem = Ecosystem(
                        id=uuid.uuid4(),
                        name="OmniOne",
                        description="First NEOS ecosystem, stewarded by Green Earth Vision",
                        status="active",
                    )
                    session.add(ecosystem)
                    # G-Authority: the ecosystem the server founds on an empty database is the platform home, pinned by id.
                    if await session.scalar(select(AppSetting.id).where(AppSetting.key == PLATFORM_HOME_SETTING_KEY)) is None:
                        session.add(AppSetting(key=PLATFORM_HOME_SETTING_KEY, value={"ecosystem_id": str(ecosystem.id)}))
                    await session.commit()
                    logger.info("Created default OmniOne ecosystem")
        except Exception as e:
            logger.warning("Could not ensure default ecosystem (%s)", type(e).__name__)

    @app.after_server_stop
    async def close_db(app):
        """Clean up database connections."""
        try:
            from neos_agent.db.session import teardown_db
            await teardown_db(app, getattr(app, "loop", None))
        except Exception as e:
            logger.warning("Error during database cleanup (%s)", type(e).__name__)

    # Register API blueprints
    from neos_agent.api.health import health_bp
    from neos_agent.api.skills import skills_bp
    from neos_agent.api.auth import auth_api_bp
    from neos_agent.api.ecosystems import ecosystems_api_bp
    from neos_agent.api.dashboard import dashboard_api_bp
    from neos_agent.api.agreements import agreements_api_bp
    from neos_agent.api.proposals import proposals_api_bp
    from neos_agent.api.members import members_api_bp
    from neos_agent.api.domains import domains_api_bp
    from neos_agent.api.decisions import decisions_api_bp
    from neos_agent.api.onboarding import onboarding_api_bp
    from neos_agent.api.conflicts import conflicts_api_bp
    from neos_agent.api.messaging import messaging_api_bp
    from neos_agent.api.courses import courses_api_bp
    from neos_agent.api.quizzes import quizzes_api_bp
    from neos_agent.api.chat import chat_api_bp
    from neos_agent.api.emergency import emergency_api_bp
    from neos_agent.api.exit import exit_api_bp
    from neos_agent.api.safeguards import safeguards_api_bp
    from neos_agent.api.discover import discover_api_bp
    from neos_agent.api.ai_assist import ai_assist_bp
    from neos_agent.api.compliance import compliance_api_bp
    from neos_agent.api.notifications import notifications_api_bp
    from neos_agent.api.engagement import engagement_api_bp
    from neos_agent.api.engagement_delivery import engagement_delivery_api_bp
    from neos_agent.api.webhooks import webhooks_api_bp
    from neos_agent.api.communities import communities_api_bp
    from neos_agent.api.oauth import oauth_bp
    from neos_agent.api.orientation import orientation_api_bp
    from neos_agent.api.orientation_chat import orientation_chat_api_bp
    from neos_agent.api.matching import matching_api_bp
    from neos_agent.api.media import media_api_bp
    from neos_agent.api.ethos_access import ethos_access_api_bp
    from neos_agent.api.badges import badges_api_bp
    from neos_agent.api.teams import teams_api_bp
    from neos_agent.api.quiz_assignments import quiz_assignments_api_bp
    from neos_agent.api.settings import settings_api_bp
    from neos_agent.api.ctc_handoff import ctc_handoff_api_bp
    from neos_agent.api.profiles import profiles_api_bp
    from neos_agent.api.agent_tokens import agent_tokens_api_bp
    from neos_agent.api.calendar import automations_api_bp, calendar_api_bp
    from neos_agent.api.meet import meet_api_bp
    from neos_agent.api.projects import projects_api_bp
    from neos_agent.api.my_decisions import my_decisions_api_bp
    from neos_agent.api.next_steps import next_steps_api_bp
    from neos_agent.api.node_admin import node_admin_api_bp
    from neos_agent.api.rooms import rooms_api_bp
    from neos_agent.api.bridge import bridge_api_bp
    from neos_agent.api.device_journey import device_journey_api_bp
    from neos_agent.api.charter_pool import charter_pool_api_bp
    from neos_agent.integrations.azoa import azoa_api_bp, register_azoa_hooks
    from neos_agent.services.bridge_link import register_bridge_hooks

    app.blueprint(health_bp)
    app.blueprint(skills_bp)
    app.blueprint(auth_api_bp)
    app.blueprint(ecosystems_api_bp)
    app.blueprint(dashboard_api_bp)
    app.blueprint(agreements_api_bp)
    app.blueprint(proposals_api_bp)
    app.blueprint(members_api_bp)
    app.blueprint(domains_api_bp)
    app.blueprint(decisions_api_bp)
    app.blueprint(onboarding_api_bp)
    app.blueprint(conflicts_api_bp)
    app.blueprint(messaging_api_bp)
    app.blueprint(courses_api_bp)
    app.blueprint(quizzes_api_bp)
    app.blueprint(chat_api_bp)
    app.blueprint(emergency_api_bp)
    app.blueprint(exit_api_bp)
    app.blueprint(safeguards_api_bp)
    app.blueprint(discover_api_bp)
    app.blueprint(ai_assist_bp)
    app.blueprint(compliance_api_bp)
    app.blueprint(notifications_api_bp)
    app.blueprint(engagement_api_bp)
    app.blueprint(engagement_delivery_api_bp)
    app.blueprint(webhooks_api_bp)
    app.blueprint(communities_api_bp)
    app.blueprint(oauth_bp)
    app.blueprint(orientation_api_bp)
    app.blueprint(orientation_chat_api_bp)
    app.blueprint(matching_api_bp)
    app.blueprint(media_api_bp)
    app.blueprint(ethos_access_api_bp)
    app.blueprint(badges_api_bp)
    app.blueprint(teams_api_bp)
    app.blueprint(quiz_assignments_api_bp)
    app.blueprint(settings_api_bp)
    app.blueprint(ctc_handoff_api_bp)
    app.blueprint(profiles_api_bp)
    app.blueprint(agent_tokens_api_bp)
    app.blueprint(calendar_api_bp)
    app.blueprint(meet_api_bp)
    app.blueprint(projects_api_bp)
    app.blueprint(automations_api_bp)
    app.blueprint(my_decisions_api_bp)
    app.blueprint(next_steps_api_bp)
    app.blueprint(node_admin_api_bp)
    app.blueprint(rooms_api_bp)
    app.blueprint(bridge_api_bp)
    app.blueprint(device_journey_api_bp)
    app.blueprint(charter_pool_api_bp)
    app.blueprint(azoa_api_bp)

    # Register idempotent domain/transition hooks for Bridge notices and opt-in AZOA enforcement
    register_bridge_hooks()
    register_azoa_hooks()

    # Register dashboard view blueprints
    from neos_agent.views import register_views
    register_views(app)

    # Register ecosystem directory blueprint (public + auth routes)
    from neos_agent.views.ecosystems import ecosystems_bp
    app.blueprint(ecosystems_bp)

    # Register chat blueprint
    from neos_agent.views.chat import chat_bp
    app.blueprint(chat_bp)

    # Register auth blueprint
    from neos_agent.auth.routes import auth_bp
    app.blueprint(auth_bp)

    # Register messaging blueprint (WebSocket + REST)
    from neos_agent.messaging.routes import messaging_bp
    app.blueprint(messaging_bp)

    async def _ensure_mcp_mounted(app):
        """Initialize and start the FastMCP Streamable-HTTP ASGI lifespan once per Sanic app."""
        import asyncio
        from neos_agent.mcp_server import bind_session_factory, build_mcp_asgi_app

        if getattr(app.ctx, "db", None) is not None:
            bind_session_factory(app.ctx.db)
        existing = getattr(app.ctx, "mcp_asgi_app", None)
        if existing is not None:
            ready = getattr(app.ctx, "mcp_ready", None)
            if ready is not None:
                await ready.wait()
            return existing

        asgi_app = build_mcp_asgi_app(getattr(app.ctx, "db", None))
        ready = asyncio.Event()
        stop = asyncio.Event()
        app.ctx.mcp_asgi_app = asgi_app
        app.ctx.mcp_ready = ready
        app.ctx.mcp_stop = stop

        async def _lifespan_runner():
            queue: asyncio.Queue[dict] = asyncio.Queue()
            await queue.put({"type": "lifespan.startup"})

            async def _recv():
                return await queue.get()

            async def _snd(msg):
                if msg.get("type") in {"lifespan.startup.complete", "lifespan.startup.failed"}:
                    ready.set()

            lifespan_task = asyncio.create_task(
                asgi_app({"type": "lifespan", "asgi": {"version": "3.0"}}, _recv, _snd)
            )
            await ready.wait()
            try:
                await stop.wait()
            finally:
                await queue.put({"type": "lifespan.shutdown"})
                try:
                    await asyncio.wait_for(lifespan_task, timeout=5.0)
                except Exception:
                    lifespan_task.cancel()

        app.ctx.mcp_task = asyncio.create_task(_lifespan_runner())
        await ready.wait()
        return asgi_app

    @app.route("/mcp", methods=["GET", "POST", "DELETE", "OPTIONS"], name="mcp_root")
    @app.route("/mcp/<subpath:path>", methods=["GET", "POST", "DELETE", "OPTIONS"], name="mcp_subpath")
    async def mcp_streamable_http_bridge(request: Request, subpath: str = ""):
        """Bridge Sanic HTTP/SSE requests at /mcp directly into FastMCP's Streamable-HTTP ASGI app."""
        import asyncio

        asgi_app = await _ensure_mcp_mounted(request.app)
        target_path = "/mcp" if not subpath else f"/mcp/{subpath}"
        body_sent = False
        disconnect = asyncio.Event()

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": request.body or b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        resp_stream = None

        async def send(msg: dict):
            nonlocal resp_stream
            if msg["type"] == "http.response.start":
                headers: dict[str, str] = {}
                content_type: str | None = None
                for raw_k, raw_v in msg.get("headers", []):
                    k = raw_k.decode("latin-1")
                    v = raw_v.decode("latin-1")
                    kl = k.lower()
                    if kl == "content-type":
                        content_type = v
                    elif kl != "content-length":
                        headers[k] = v
                resp_stream = await request.respond(
                    status=msg["status"],
                    headers=headers,
                    content_type=content_type,
                )
            elif msg["type"] == "http.response.body" and resp_stream is not None:
                chunk = msg.get("body", b"")
                if chunk:
                    await resp_stream.send(chunk)
                if not msg.get("more_body", False):
                    disconnect.set()
                    await resp_stream.eof()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": request.scheme,
            "path": target_path,
            "raw_path": target_path.encode("latin-1"),
            "query_string": request.query_string.encode("latin-1"),
            "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in request.headers.items()],
            "client": (request.ip or "127.0.0.1", request.port or 0),
            "server": (request.server_name or "localhost", request.server_port or 80),
        }
        try:
            await asgi_app(scope, receive, send)
        finally:
            disconnect.set()

    # Start background cron service
    @app.after_server_start
    async def start_cron(app):
        """Start the background cron loop for governance deadlines and mount /mcp lifespan."""
        import asyncio
        await _ensure_mcp_mounted(app)
        from neos_agent.services.cron import run_cron_loop
        app.ctx.cron_task = asyncio.create_task(run_cron_loop(app))
        from neos_agent.services.engagement_delivery import run_engagement_loop
        app.ctx.engagement_stop = asyncio.Event()
        app.ctx.engagement_task = asyncio.create_task(run_engagement_loop(app))
        logger.info("Cron service started")

    @app.before_server_stop
    async def stop_cron(app):
        """Drain background work before the database shutdown listener runs."""
        import asyncio
        mcp_task = getattr(app.ctx, "mcp_task", None)
        if mcp_task:
            mcp_stop = getattr(app.ctx, "mcp_stop", None)
            if mcp_stop:
                mcp_stop.set()
            try:
                await mcp_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("MCP lifespan stopped with an error (%s)", type(exc).__name__)
            app.ctx.mcp_asgi_app = None
        task = getattr(app.ctx, "engagement_task", None)
        if task:
            app.ctx.engagement_stop.set()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Engagement worker stopped with an error (%s)", type(exc).__name__)
        cron_task = getattr(app.ctx, "cron_task", None)
        if cron_task:
            if not cron_task.done():
                cron_task.cancel()
            try:
                await cron_task
            except asyncio.CancelledError:
                pass
            logger.info("Cron service stopped")

    # Auth middleware — protect all non-public routes
    @app.on_request
    async def auth_middleware(request: Request):
        from neos_agent.auth.middleware import PWA_STATIC_PATHS, is_public_route, verify_csrf_request, verify_session_cookie
        from neos_agent.db.models import AuthSession, Ecosystem, Member as MemberModel, User as UserModel
        from neos_agent.auth.ecosystem_scope import EcosystemScope

        # Helper: parse selected ecosystem IDs from cookie
        def _parse_selected_cookie() -> list[uuid.UUID]:
            raw = request.cookies.get("neos_selected_ecosystems")
            if not raw:
                return []
            try:
                ids = json.loads(unquote(raw))
                if not isinstance(ids, list):
                    return []
                return [uuid.UUID(i) for i in ids[:10]]  # cap at 10
            except (json.JSONDecodeError, ValueError):
                return []

        # Helper: load ecosystem objects for given IDs (or user default)
        # Returns (selected_ecosystems, selected_ids, all_authorized_ids)
        async def _load_ecosystems(db, user, selected_ids):
            # First, determine ALL ecosystems the user is authorized for
            all_authorized_ids = set()
            primary_eco_id = None
            if user:
                member_result = await db.execute(
                    select(MemberModel.ecosystem_id).where(
                        MemberModel.user_id == user.id,
                        MemberModel.current_status == "active",
                    ).order_by(MemberModel.created_at, MemberModel.id)
                )
                active_ecosystem_ids = list(member_result.scalars().all())
                all_authorized_ids = set(active_ecosystem_ids)
                if active_ecosystem_ids:
                    # Oldest active membership: the same rule as guards.default_member, so scope and ctx.member agree.
                    primary_eco_id = active_ecosystem_ids[0]

            # Filter selected_ids to only authorized ones
            if selected_ids and user:
                selected_ids = [eid for eid in selected_ids if eid in all_authorized_ids]
            if selected_ids:
                result = await db.execute(
                    select(Ecosystem).where(Ecosystem.id.in_(selected_ids))
                )
                ecosystems = list(result.scalars().all())
                if ecosystems:
                    return ecosystems, [e.id for e in ecosystems], list(all_authorized_ids)
            # Nothing selectable (no cookie, or only stale/pending/foreign ids): the default, never an empty scope.
            if primary_eco_id:
                eco = await db.get(Ecosystem, primary_eco_id)
                if eco:
                    return [eco], [eco.id], list(all_authorized_ids)
            return [], [], list(all_authorized_ids)

        # Helper: request.ctx.member is a deterministic DEFAULT row, not the caller in any one
        # ecosystem; per-ecosystem code must use api.guards.caller_in (api/AGENTS.md "Handler contracts").
        async def _default_member(db, user, selected_ids, authorized_ids):
            from neos_agent.api.guards import default_member

            if user is None:
                return None
            return await default_member(db, user.id, selected_ids=selected_ids, authorized_ids=authorized_ids)

        # G-Authority: platform admin is decided once per request, never from ctx.member (api/AGENTS.md "Platform admin (G-Authority)").
        async def _resolve_platform_admin(db, user):
            from neos_agent.api.helpers import platform_admin_row

            row = await platform_admin_row(db, settings, user.id) if user is not None else None
            request.ctx.platform_admin_member = row
            request.ctx.platform_admin = row is not None
            request.ctx.node_admin = row is not None

        # Helper: resolve user from session cookie
        async def _try_resolve_user():
            cookie = request.cookies.get("neos_session")
            if not cookie:
                return None
            sid = verify_session_cookie(cookie, settings.SESSION_SECRET)
            if not sid:
                return None
            try:
                async with app.ctx.db() as db:
                    from datetime import datetime, timezone
                    result = await db.execute(
                        select(AuthSession).where(
                            AuthSession.id == uuid.UUID(sid),
                            AuthSession.expires_at > datetime.now(timezone.utc),
                        )
                    )
                    auth_session = result.scalar_one_or_none()
                    if auth_session:
                        user = await db.get(UserModel, auth_session.user_id)
                        return user if user is not None and user.disabled_at is None else None
                    return None
            except Exception:
                logger.debug("Session resolve failed on public route")
            return None

        # Anonymous, preflight and failed lookups are never platform admins.
        request.ctx.platform_admin = False
        request.ctx.node_admin = False
        request.ctx.platform_admin_member = None

        # CORS preflight requests (OPTIONS) never carry cookies — let them through
        if request.method == "OPTIONS":
            return None

        csrf_error = verify_csrf_request(request, settings)
        if csrf_error is not None:
            return json_response({"error": csrf_error, "code": "CSRF_ORIGIN_DENIED"}, status=403)

        if request.method in {"GET", "HEAD"} and request.path in PWA_STATIC_PATHS:
            return None

        if is_public_route(request.path, request.method):
            user = await _try_resolve_user()
            request.ctx.user = user
            selected_ids = _parse_selected_cookie()
            try:
                async with app.ctx.db() as db:
                    ecosystems, eco_ids, all_auth_ids = await _load_ecosystems(db, user, selected_ids)
                    request.ctx.member = await _default_member(db, user, eco_ids, all_auth_ids)
                    await _resolve_platform_admin(db, user)
            except Exception:
                request.ctx.platform_admin, request.ctx.platform_admin_member = False, None
                request.ctx.node_admin = False
                ecosystems, eco_ids, all_auth_ids = [], [], []
                request.ctx.member = None
                request.ctx.ecosystem_scope = EcosystemScope.empty()
            request.ctx.ecosystems = ecosystems
            request.ctx.selected_ecosystem_ids = eco_ids
            request.ctx.authorized_ecosystem_ids = all_auth_ids
            request.ctx.ecosystem_scope = EcosystemScope.from_ecosystems(ecosystems, eco_ids)
            return None

        def _unauth(delete_cookie: bool = False):
            """Return 401 JSON for API routes; redirect browsers to login."""
            if request.path.startswith("/api/"):
                resp = json_response({"error": "Unauthorized"}, status=401)
                if delete_cookie:
                    resp.delete_cookie("neos_session", path="/")
                return resp
            resp = redirect("/auth/login")
            if delete_cookie:
                resp.delete_cookie("neos_session", path="/")
            return resp

        cookie = request.cookies.get("neos_session")
        if not cookie:
            return _unauth()

        session_id = verify_session_cookie(cookie, settings.SESSION_SECRET)
        if not session_id:
            return _unauth(delete_cookie=True)

        try:
            async with app.ctx.db() as db:
                from datetime import datetime, timezone
                result = await db.execute(
                    select(AuthSession).where(
                        AuthSession.id == uuid.UUID(session_id),
                        AuthSession.expires_at > datetime.now(timezone.utc),
                    )
                )
                auth_session = result.scalar_one_or_none()
                if not auth_session:
                    return _unauth(delete_cookie=True)

                user = await db.get(UserModel, auth_session.user_id)
                if user is None or user.disabled_at is not None:
                    return _unauth(delete_cookie=True)
                request.ctx.user = user

                selected_ids = _parse_selected_cookie()
                ecosystems, eco_ids, all_auth_ids = await _load_ecosystems(db, user, selected_ids)
                request.ctx.member = await _default_member(db, user, eco_ids, all_auth_ids)
                await _resolve_platform_admin(db, user)
                request.ctx.ecosystems = ecosystems
                request.ctx.selected_ecosystem_ids = eco_ids
                request.ctx.authorized_ecosystem_ids = all_auth_ids
                request.ctx.ecosystem_scope = EcosystemScope.from_ecosystems(ecosystems, eco_ids)
        except Exception as exc:
            logger.warning("Auth middleware error (%s)", type(exc).__name__)
            return _unauth()

        return None

    @app.middleware("response")
    async def complete_legacy_admin_audit(request, response):
        attempt = getattr(request.ctx, "node_admin_legacy_attempt", None)
        if attempt:
            from neos_agent.services.node_admin import audit_event
            async with app.ctx.db() as session:
                metadata = request.ctx.node_admin_legacy_metadata
                event = audit_event(getattr(request.ctx, "user", None), metadata["action"], metadata["kind"], metadata["target"], fields=metadata["fields"],
                                    outcome="completed" if response.status < 400 else "failed", source="legacy", correlation_id=attempt)
                session.add(event)
                await session.commit()
        # Return None: Sanic stops running remaining response middlewares if any returns a response object.

    @app.middleware("response")
    async def add_security_headers(request, response):
        """Attach baseline HTTP security headers across API, error, and auth responses."""
        if response is None or not hasattr(response, "headers"):
            return

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
        response.headers.setdefault("Referrer-Policy", "no-referrer")

        forwarded_proto = (
            request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        )
        if getattr(request, "scheme", "") == "https" or forwarded_proto == "https":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )

        # Mutate in place and return None so earlier response middlewares (e.g., audit completion) still execute.

    # Root redirect
    @app.get("/")
    async def root(request: Request):
        if hasattr(request.ctx, "member") and request.ctx.member:
            return redirect("/dashboard")
        return redirect("/auth/login")

    # ApiError -> {"error": message, **extra} with its status, on every route
    from neos_agent.api.errors import register_api_errors
    register_api_errors(app)

    # Catch-all: unknown API paths are JSON 404s; unknown browser paths go to the dashboard
    from sanic.exceptions import NotFound
    @app.exception(NotFound)
    async def catch_not_found(request, exception):
        if request.path.startswith("/api/"):
            return json_response({"error": "Not found"}, status=404)
        return redirect("/dashboard")

    return app


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="NEOS Agent")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--dev", action="store_true", help="Enable debug + auto-reload")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--single-process", action="store_true", help="Run in single process")
    parser.add_argument("--ssl-cert", default=None, help="Path to TLS certificate file")
    parser.add_argument("--ssl-key", default=None, help="Path to TLS private key file")
    args = parser.parse_args()

    # Sanic's multiprocess reloader can't resolve the factory when the app is
    # instantiated inside __main__, so dev mode always runs single-process.
    single = args.single_process or args.dev

    ssl = None
    if args.ssl_cert and args.ssl_key:
        ssl = {"cert": args.ssl_cert, "key": args.ssl_key}

    app = create_app()
    if single:
        app.run(
            host=args.host,
            port=args.port,
            debug=args.dev,
            single_process=True,
            ssl=ssl,
        )
    else:
        app.run(
            host=args.host,
            port=args.port,
            dev=args.dev,
            workers=args.workers,
            ssl=ssl,
        )
