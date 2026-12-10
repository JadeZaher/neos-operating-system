"""Who is calling: the authentication guard and per-ecosystem caller lookup; see api/AGENTS.md "Handler contracts"."""
from __future__ import annotations

import uuid
from functools import wraps
from typing import Awaitable, Callable, Concatenate, ParamSpec

from sanic.request import Request
from sanic.response import HTTPResponse
from sqlalchemy import select

from neos_agent.api.errors import ApiError
from neos_agent.api.helpers import get_authorized_ecosystem_ids, require_admin, require_auth
from neos_agent.api.policy import can_manage_onboarding
from neos_agent.db.models import Ecosystem, Member

HandlerArguments = ParamSpec("HandlerArguments")

# Machine code for "the ecosystem exists but the caller holds no row there": the client joins, then acts.
JOIN_REQUIRED = "JOIN_REQUIRED"
Handler = Callable[Concatenate[Request, HandlerArguments], Awaitable[HTTPResponse]]


# Decorator: authentication guard.
def authenticated(handler: Handler[HandlerArguments]) -> Handler[HandlerArguments]:
    """401 {"error": "Authentication required"} without a signed-in member; the handler reads request.ctx.member."""

    @wraps(handler)  # keeps __name__, which Sanic uses as the route name
    async def guarded(request: Request, *args: HandlerArguments.args, **kwargs: HandlerArguments.kwargs) -> HTTPResponse:
        _, unauthenticated = require_auth(request)
        if unauthenticated is not None:
            return unauthenticated
        return await handler(request, *args, **kwargs)

    return guarded


def _caller_user_id(request: Request) -> uuid.UUID | None:
    user = getattr(request.ctx, "user", None)
    if user is not None:
        return user.id
    member = getattr(request.ctx, "member", None)
    return member.user_id if member is not None else None


def caller_user_id(request: Request) -> uuid.UUID | None:
    """The signed-in user's id, for request-free services that resolve rows themselves."""
    return _caller_user_id(request)


# Per-ecosystem identity lookup: the only correct input to policy.py predicates.
async def caller_in(session, request: Request, ecosystem_id: uuid.UUID | None) -> Member | None:
    """The signed-in user's Member row in `ecosystem_id`, or None when they hold none there."""
    user_id = _caller_user_id(request)
    if user_id is None or ecosystem_id is None:
        return None
    return await session.scalar(select(Member).where(
        Member.user_id == user_id,
        Member.ecosystem_id == ecosystem_id,
    ))


# Join-first refusal for per-ecosystem self-service writes (orientation progress, ethos consent).
async def caller_in_or_join_required(
    session, request: Request, ecosystem_id: uuid.UUID, *, not_found: str, join_message: str,
) -> Member:
    """The caller's row (any status) in `ecosystem_id`; 404 `not_found` without the ecosystem, 409 JOIN_REQUIRED without a row."""
    if await session.get(Ecosystem, ecosystem_id) is None:
        raise ApiError(404, not_found)
    member = await caller_in(session, request, ecosystem_id)
    if member is None:
        raise ApiError(409, join_message, {"code": JOIN_REQUIRED})
    return member


# Scope widening for the consent gate: a pending newcomer reads and consents to agreements before they are active.
async def reachable_ecosystem_ids(session, request: Request, *, include_pending: bool = False) -> list[uuid.UUID]:
    """The caller's authorized (active) ecosystems, plus the ones whose membership awaits consent when `include_pending`."""
    authorized = list(get_authorized_ecosystem_ids(request))
    user_id = _caller_user_id(request)
    if not include_pending or user_id is None:
        return authorized
    pending = (await session.scalars(select(Member.ecosystem_id).where(
        Member.user_id == user_id,
        Member.current_status == "pending_consent",
    ))).all()
    return authorized + [ecosystem_id for ecosystem_id in pending if ecosystem_id not in authorized]


# Deterministic default: the row the auth middleware stores as request.ctx.member.
async def default_member(
    session,
    user_id: uuid.UUID,
    *,
    selected_ids: list[uuid.UUID],
    authorized_ids: list[uuid.UUID],
) -> Member | None:
    """The oldest active row in the selected ecosystems, else the oldest active membership, else the oldest at all."""
    oldest_first = (Member.current_status != "active", Member.created_at.asc(), Member.id.asc())
    in_scope = [ecosystem_id for ecosystem_id in selected_ids if ecosystem_id in authorized_ids]
    if in_scope:
        selected = await session.scalar(
            select(Member)
            .where(Member.user_id == user_id, Member.ecosystem_id.in_(in_scope))
            .order_by(*oldest_first)
            .limit(1)
        )
        if selected is not None:
            return selected
    return await session.scalar(
        select(Member).where(Member.user_id == user_id).order_by(*oldest_first).limit(1)
    )


QUIZ_STEWARDS_ONLY = "Only an active steward of this quiz's ecosystem can change it or read its results"
GLOBAL_QUIZ_ADMINS_ONLY = "A quiz shared by every ecosystem is changed only by a platform admin"


async def quiz_steward_or_error(session, request: Request, ecosystem_id: uuid.UUID | None, *, creating: bool = False) -> Member:
    """The row that may write a quiz of `ecosystem_id` or read its results: a steward there (can_manage_onboarding),
    or for a global quiz (no ecosystem) a platform admin; else 403.

    Creating is the exception when the ecosystem has no active admin: any active member may create one.
    Update, delete, and results stay with the steward.
    """
    if ecosystem_id is None:
        administrator, error = await require_admin(request)
        if error is not None:
            raise ApiError(403, GLOBAL_QUIZ_ADMINS_ONLY)
        return administrator
    caller = await caller_in(session, request, ecosystem_id)
    if creating and caller is not None and caller.current_status == "active":
        from neos_agent.services.ecosystem_admins import has_active_admin
        if not await has_active_admin(session, ecosystem_id):
            return caller
    if not can_manage_onboarding(caller, ecosystem_id):
        raise ApiError(403, QUIZ_STEWARDS_ONLY)
    return caller
