"""Audited A2A + MCP governance execution bridge for live NEOS meetings.

Governance actions from live meetings are executed via A2A under a dedicated
deployment-configured system User (`MEET_SYSTEM_AGENT_USER_ID`) that holds an
active `NodeAdmin` assignment. Every call:
1. Authorizes the system user via `node_admin.authorize(..., locked=True)` (fail-closed).
2. Writes an immutable `NodeAdminAction` (`source="agent"`) to the public audit log.
3. Mints a short-lived `AgentToken` bound to a live `AuthSession`, invokes
   `neos_agent.mcp_server` over streamable HTTP, and revokes the token immediately.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.config import get_settings
from neos_agent.db.models import AgentToken, AuthSession
from neos_agent.services import node_admin

logger = logging.getLogger(__name__)

# Tier 1: Non-destructive advice/notes — may auto-execute in "tiered" mode.
AUTO_LOG_TOOLS: frozenset[str] = frozenset({
    "record_proposal_advice",
    "list_node_admin_audit",
    "list_projects",
    "log_work_item_effort",
})

# Tier 2: Proposals, consent, agreements, and shares/needs — always require 1-tap Confirm.
CONFIRM_REQUIRED_TOOLS: frozenset[str] = frozenset({
    "create_proposal",
    "submit_proposal_consent",
    "submit_test_report",
    "transition_proposal",
    "create_agreement",
    "record_agreement_ceremony",
    "attest_agreement_consent",
    "transition_agreement",
    "post_share_need",
    "respond_to_share_need",
    "update_share_need_status",
    "approve_collaboration",
    "end_collaboration",
    "review_collaboration",
    "join_ecosystem",
    "create_governance_health_audit",
    "create_domain",
    "update_domain",
    "update_ecosystem_settings",
    "node_operator_inspect_resource",
    "create_project",
    "create_work_item",
    "update_work_item",
})

ALLOWED_MEETING_TOOLS: frozenset[str] = AUTO_LOG_TOOLS | CONFIRM_REQUIRED_TOOLS

# MCP tools that accept a `confirm: bool` parameter in mcp_server.py for irreversible moves.
CONFIRM_PARAM_TOOLS: frozenset[str] = frozenset({
    "record_agreement_ceremony",
    "attest_agreement_consent",
    "transition_agreement",
    "transition_proposal",
    "respond_to_share_need",
    "update_share_need_status",
    "end_collaboration",
    "join_ecosystem",
})


def classify_tool_tier(tool_name: str) -> str:
    """Return 'auto_log' or 'confirm_required', or raise ValueError if disallowed."""
    if tool_name in AUTO_LOG_TOOLS:
        return "auto_log"
    if tool_name in CONFIRM_REQUIRED_TOOLS:
        return "confirm_required"
    raise ValueError(f"Tool '{tool_name}' is not permitted for live meeting dispatch")


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _configured_system_agent_user_id() -> uuid.UUID:
    settings = get_settings()
    raw = (settings.MEET_SYSTEM_AGENT_USER_ID or "").strip()
    if not raw:
        bootstrap = (settings.NODE_ADMIN_BOOTSTRAP_USER_IDS or "").strip()
        first = next((part.strip() for part in bootstrap.split(",") if part.strip()), "")
        raw = first
    if not raw:
        raise PermissionError("MEET_SYSTEM_AGENT_USER_ID is not configured")
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise PermissionError("MEET_SYSTEM_AGENT_USER_ID is not a valid UUID") from exc


async def call_neos_mcp_tool(
    agent_token: str,
    tool_name: str,
    arguments: dict[str, Any],
    mcp_url: str | None = None,
) -> dict[str, Any]:
    """Invoke a NEOS FastMCP tool over streamable HTTP with the scoped bearer token."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    target_url = (mcp_url or get_settings().NEOS_MCP_URL).strip()
    if not target_url:
        raise RuntimeError("NEOS_MCP_URL is not configured")

    headers = {"Authorization": f"Bearer {agent_token}"}
    async with streamablehttp_client(target_url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool_name, arguments=arguments)

    parsed_items: list[Any] = []
    for item in result.content:
        dumped = item.model_dump() if hasattr(item, "model_dump") else {"text": str(item)}
        if isinstance(dumped, dict) and isinstance(dumped.get("text"), str):
            try:
                parsed_items.append(json.loads(dumped["text"]))
                continue
            except json.JSONDecodeError:
                pass
        parsed_items.append(dumped)

    needs_confirm_msg: str | None = None
    for item in parsed_items:
        if isinstance(item, dict) and item.get("needs_confirmation"):
            needs_confirm_msg = str(item["needs_confirmation"])
            break

    is_err = bool(getattr(result, "isError", False)) or (needs_confirm_msg is not None)
    return {
        "is_error": is_err,
        "needs_confirmation": needs_confirm_msg,
        "content": parsed_items,
    }


async def _mint_ephemeral_token(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    auth_session_id: uuid.UUID | None,
    label: str,
    allow_system_session: bool = False,
) -> tuple[AgentToken, str, AuthSession | None]:
    """Mint a 5-minute AgentToken bound to an active AuthSession (or ephemeral system session)."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ephemeral_session: AuthSession | None = None

    if auth_session_id is not None:
        auth_session = await db.scalar(
            select(AuthSession).where(
                AuthSession.id == auth_session_id,
                AuthSession.user_id == user_id,
                AuthSession.expires_at > now,
            )
        )
    else:
        auth_session = await db.scalar(
            select(AuthSession)
            .where(AuthSession.user_id == user_id, AuthSession.expires_at > now)
            .order_by(AuthSession.expires_at.desc())
        )

    if auth_session is None:
        if not allow_system_session:
            raise PermissionError("Active NEOS auth session required to invoke MCP tool")
        ephemeral_session = AuthSession(
            id=uuid.uuid4(),
            user_id=user_id,
            expires_at=now + timedelta(minutes=5),
        )
        db.add(ephemeral_session)
        await db.flush()
        auth_session = ephemeral_session

    raw_token = f"neos_agt_{secrets.token_urlsafe(32)}"
    sess_exp = auth_session.expires_at
    if sess_exp.tzinfo is not None:
        sess_exp = sess_exp.astimezone(timezone.utc).replace(tzinfo=None)
    expires_at = min(now + timedelta(minutes=5), sess_exp)
    token_row = AgentToken(
        id=uuid.uuid4(),
        user_id=user_id,
        auth_session_id=auth_session.id,
        label=label[:120],
        token_hash=_hash_token(raw_token),
        expires_at=expires_at,
    )
    db.add(token_row)
    await db.commit()
    return token_row, raw_token, ephemeral_session


async def execute_a2a_governance_action(
    db: AsyncSession,
    *,
    ecosystem_id: uuid.UUID,
    draft_id: uuid.UUID,
    on_behalf_of_user_id: uuid.UUID,
    on_behalf_of_auth_session_id: uuid.UUID | None,
    tool_name: str,
    arguments: dict[str, Any],
    tier: str,
    explicit_confirm: bool = False,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Execute a meeting governance action via A2A under the audited NodeAdmin system user.

    1. Verifies `MEET_SYSTEM_AGENT_USER_ID` is an active NodeAdmin (fail-closed).
    2. Records an immutable `NodeAdminAction` (`source="agent"`) in the public audit trail.
    3. Invokes `neos-mcp` using an ephemeral session-scoped `AgentToken` (using the
       attributed member's live session when available so membership/ACT gates apply,
       or the NodeAdmin system user's ephemeral session for system-level A2A execution).
    4. Immediately revokes the ephemeral token (and ephemeral session if created).
    """
    if tool_name not in ALLOWED_MEETING_TOOLS:
        raise ValueError(f"Disallowed meeting MCP tool: {tool_name}")

    corr_id = correlation_id or str(uuid.uuid4())
    system_user_id = _configured_system_agent_user_id()

    # Fail-closed NodeAdmin authorization & support lock
    system_actor = await node_admin.authorize(db, system_user_id, locked=True)

    # NEVER escalate to system_actor as the MCP token principal!
    # Always mint the ephemeral token strictly for on_behalf_of_user_id so MCP
    # enforces the speaker's exact role, ACT gates, and NodeAdmin permissions.
    from neos_agent.db.models import User

    speaker_user = await db.get(User, on_behalf_of_user_id)
    if speaker_user is None or speaker_user.disabled_at is not None:
        raise PermissionError("Speaker account is unavailable or disabled")

    token_row, raw_token, ephemeral_session = await _mint_ephemeral_token(
        db,
        user_id=on_behalf_of_user_id,
        auth_session_id=on_behalf_of_auth_session_id,
        label=f"a2a-meet:{tool_name}",
        allow_system_session=(not explicit_confirm and tier == "auto_log"),
    )
    token_principal_id = on_behalf_of_user_id

    call_args = dict(arguments)
    if explicit_confirm and tool_name in CONFIRM_PARAM_TOOLS:
        call_args["confirm"] = True

    try:
        mcp_result = await call_neos_mcp_tool(raw_token, tool_name, call_args)
        outcome = "failed" if mcp_result.get("is_error") else "completed"
        audit_row = node_admin.audit_event(
            system_actor,
            f"a2a_{tool_name}",
            "meeting_action_drafts",
            draft_id,
            organization_id=ecosystem_id,
            reason="Organization support",
            outcome=outcome,
            source="agent",
            fields=sorted(call_args.keys()),
            summary={
                "protocol": "a2a",
                "tier": tier,
                "mcp_tool": tool_name,
                "on_behalf_of_user_id": str(on_behalf_of_user_id),
                "token_principal_user_id": str(token_principal_id),
                "explicit_confirm": explicit_confirm,
            },
            correlation_id=corr_id,
        )
        db.add(audit_row)
        await db.commit()
        return {
            **mcp_result,
            "audit_event_id": str(audit_row.id),
            "correlation_id": corr_id,
        }
    except Exception:
        await db.rollback()
        db.add(
            node_admin.audit_event(
                system_actor,
                f"a2a_{tool_name}",
                "meeting_action_drafts",
                draft_id,
                organization_id=ecosystem_id,
                reason="Organization support",
                outcome="failed",
                source="agent",
                fields=sorted(call_args.keys()),
                summary={
                    "protocol": "a2a",
                    "tier": tier,
                    "mcp_tool": tool_name,
                    "on_behalf_of_user_id": str(on_behalf_of_user_id),
                },
                correlation_id=corr_id,
            )
        )
        await db.commit()
        raise
    finally:
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        token_row.revoked_at = now_utc
        if ephemeral_session is not None:
            ephemeral_session.expires_at = now_utc
        await db.commit()
