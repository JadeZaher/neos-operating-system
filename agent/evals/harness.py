"""Shared eval world: real Sanic REST blueprints + real MCP tool handlers over one in-memory database.

Only the process edge is faked: SQLite instead of Postgres and a header-less request context for the MCP tools.
See evals/AGENTS.md.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sanic import Sanic
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import text
from sqlalchemy.engine import make_url

from neos_agent import mcp_server
from neos_agent.api.agent_tokens import agent_tokens_api_bp
from neos_agent.api.auth import auth_api_bp
from neos_agent.api.ecosystems import ecosystems_api_bp
from neos_agent.api.errors import register_api_errors
from neos_agent.api.members import members_api_bp
from neos_agent.auth.middleware import make_session_cookie, verify_session_cookie
from neos_agent.config import get_settings
from neos_agent.db.session import utc_connect_args
from neos_agent.db.models import AuthSession, Base, Ecosystem, Member, User


@dataclass
class ToolResult:
    ok: bool
    value: Any = None
    error: str | None = None
    status: int | None = None
    elapsed_ms: float = 0.0


@dataclass
class Actor:
    """A signed-in person: a real AuthSession, its signed cookie and (after mint_token) an agent bearer token."""

    world: "World"
    name: str
    user_id: uuid.UUID
    session_id: uuid.UUID
    cookie: str
    token: str | None = None
    token_id: str | None = None

    async def rest(self, method: str, path: str, body: dict | None = None) -> ToolResult:
        started = time.perf_counter()
        options = {"json": body} if body is not None else {}
        _, response = await getattr(self.world.app.asgi_client, method.lower())(
            path, headers={"cookie": f"neos_session={self.cookie}"}, **options,
        )
        elapsed = (time.perf_counter() - started) * 1000
        try:
            payload = response.json
        except Exception:
            payload = response.text
        ok = 200 <= response.status < 300
        error = None if ok else (payload.get("error") or payload.get("message") if isinstance(payload, dict) else str(payload))
        return ToolResult(ok, payload, error and str(error), response.status, elapsed)

    async def mcp(self, tool: str, token: str | None = None, **arguments) -> ToolResult:
        """Call an MCP tool handler as the bearer-token holder (the real _caller resolves the header)."""
        bearer = token if token is not None else self.token
        headers = {"authorization": f"Bearer {bearer}"} if bearer else {}
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))
        started = time.perf_counter()
        try:
            value = await getattr(mcp_server, tool)(ctx=ctx, **arguments)
            return ToolResult(True, value, elapsed_ms=(time.perf_counter() - started) * 1000)
        except Exception as exc:  # tool refusals are ValueError; anything else is still an observable outcome
            return ToolResult(False, error=f"{type(exc).__name__}: {exc}", elapsed_ms=(time.perf_counter() - started) * 1000)

    async def member_id_in(self, ecosystem_id: str) -> str:
        async with self.world.factory() as db:
            return str(await db.scalar(select(Member.id).where(
                Member.user_id == self.user_id, Member.ecosystem_id == uuid.UUID(ecosystem_id))))

    async def bootstrap_owner(self, ecosystem_id: str) -> ToolResult:
        """The founder makes themself owner through the real role endpoint (no owner exists yet)."""
        member_id = await self.member_id_in(ecosystem_id)
        return await self.rest("PUT", f"/api/v1/members/{member_id}/role", {"role": "owner"})

    async def mint_token(self) -> ToolResult:
        result = await self.rest("POST", "/api/v1/agent-tokens/", {"label": f"{self.name} agent"})
        if result.ok:
            self.token, self.token_id = result.value["token"], result.value["id"]
        return result


@dataclass
class World:
    engine: Any
    factory: async_sessionmaker
    app: Sanic
    secret: str
    actors: dict[str, Actor] = field(default_factory=dict)
    _previous_factory: Any = None
    _drop: tuple | None = None

    async def signup(self, name: str) -> Actor:
        """A user with a live session and a home ecosystem membership (what registration creates)."""
        user_id, session_id, home_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with self.factory() as db:
            db.add_all([User(id=user_id, display_name=name), Ecosystem(id=home_id, name=f"{name} home", status="active")])
            await db.flush()
            db.add_all([
                Member(id=uuid.uuid4(), ecosystem_id=home_id, user_id=user_id, member_id=f"MEM-{uuid.uuid4().hex[:8]}",
                       display_name=name, current_status="active", role="user"),
                AuthSession(id=session_id, user_id=user_id, expires_at=datetime.now(timezone.utc) + timedelta(days=1)),
            ])
            await db.commit()
        actor = Actor(self, name, user_id, session_id, make_session_cookie(str(session_id), self.secret))
        self.actors[name] = actor
        return actor

    async def close(self) -> None:
        mcp_server._session_factory = self._previous_factory
        await self.engine.dispose()
        if self._drop:
            admin, database = self._drop
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
            await admin.dispose()


def _build_app(factory: async_sessionmaker, settings) -> Sanic:
    app = Sanic(f"neos-evals-{uuid.uuid4().hex[:8]}")
    app.ctx.settings = settings
    app.ctx.db = factory
    register_api_errors(app)

    @app.on_request
    async def resolve_session(request):
        """Cookie -> live AuthSession -> user + first membership (the production middleware's contract)."""
        cookie = request.cookies.get("neos_session")
        session_id = verify_session_cookie(cookie, settings.SESSION_SECRET) if cookie else None
        if not session_id or request.path.endswith("/auth/logout"):
            return
        async with factory() as db:
            auth_session = await db.scalar(select(AuthSession).where(
                AuthSession.id == uuid.UUID(session_id), AuthSession.expires_at > datetime.now(timezone.utc)))
            if auth_session is None:
                return
            user = await db.get(User, auth_session.user_id)
            members = (await db.scalars(select(Member).where(Member.user_id == user.id).order_by(Member.created_at))).all()
            request.ctx.user, request.ctx.member = user, (members[0] if members else None)
            request.ctx.selected_ecosystem_ids = [m.ecosystem_id for m in members]
            request.ctx.authorized_ecosystem_ids = request.ctx.selected_ecosystem_ids

    for blueprint in (ecosystems_api_bp, agent_tokens_api_bp, auth_api_bp, members_api_bp):
        app.blueprint(blueprint)
    return app


ADMIN_URL_ENV = "NEOS_EVAL_PG_ADMIN_URL"  # e.g. postgresql+asyncpg://user:pass@127.0.0.1:5433/postgres


async def create_world() -> World:
    """A throwaway Postgres database per run (timestamptz semantics match production; SQLite breaks token minting)."""
    admin_url = os.environ.get(ADMIN_URL_ENV)
    if not admin_url:
        raise SystemExit(f"Set {ADMIN_URL_ENV} to a Postgres admin URL (a scratch database is created and dropped per run).")
    database = f"neos_evals_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{database}"'))
    url = make_url(admin_url).set(database=database).render_as_string(hide_password=False)
    engine = create_async_engine(url, connect_args=utc_connect_args(url))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    settings = get_settings()
    world = World(engine, factory, _build_app(factory, settings), settings.SESSION_SECRET)
    world._previous_factory = mcp_server._session_factory
    world._drop = (admin, database)
    mcp_server._session_factory = factory  # mcp_server._db() now serves the eval database
    return world
