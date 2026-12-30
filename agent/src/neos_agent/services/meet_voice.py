"""Fast hybrid voice-command intent parser (deterministic fast-path + LiteLLM fallback)."""
from __future__ import annotations

import re
from typing import Any

from neos_agent.integrations.livekit_worker import extract_governance_actions

_WAKE_PREFIX = re.compile(r"^(?:hey\s+neos|okay\s+neos|neos)[,:\s]+", re.IGNORECASE)


def parse_fast_voice_command(
    text: str,
    *,
    ecosystem_id: str,
    linked_record_kind: str | None = None,
    linked_record_id: str | None = None,
) -> list[dict[str, Any]]:
    """Parse direct spoken governance/domain/operator commands in <5ms with zero LLM latency."""
    cleaned = _WAKE_PREFIX.sub("", text.strip()).strip()
    if not cleaned:
        return []

    # 1. Create domain: match explicit "with purpose" / "purpose" before bare "for"
    m = re.match(
        r"^(?:create|add|new)\s+domain\s+(.+?)(?:\s+(?:with\s+purpose|purpose)\s+(.+))?$",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        name = m.group(1).strip(" .,:;")
        purpose = (m.group(2) or f"Stewarding the {name} domain").strip()
        return [
            {
                "mcp_tool_name": "create_domain",
                "mcp_arguments": {
                    "ecosystem_id": ecosystem_id,
                    "name": name,
                    "purpose": purpose,
                },
                "summary": f"Create domain: {name}",
            }
        ]

    # 2. Run governance health audit
    m = re.match(
        r"^(?:run|start|create)\s+(?:a\s+)?(?:governance\s+)?(?:health\s+)?audit(?:\s+(?:on|for|about)\s+(.+))?$",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        scope = (m.group(1) or "Ecosystem governance health").strip(" .")
        return [
            {
                "mcp_tool_name": "create_governance_health_audit",
                "mcp_arguments": {
                    "ecosystem_id": ecosystem_id,
                    "audit_scope": scope,
                    "findings": f"Initiated via live voice command: {cleaned}",
                    "overall_health": "healthy",
                },
                "summary": f"Run governance audit: {scope}",
            }
        ]

    # 3. Node admin operator audit log
    if re.match(r"^(?:show|list|check|open)\s+(?:the\s+)?node(?:\s+admin|\s+operator)?\s+audit", cleaned, re.IGNORECASE):
        return [
            {
                "mcp_tool_name": "list_node_admin_audit",
                "mcp_arguments": {"limit": 10},
                "summary": "List recent NodeAdmin audit events",
            }
        ]

    # 4. Move ACT proposal status: handles both "PROP-42" and spoken "prop 42"
    m = re.match(
        r"^(?:move|transition|advance)\s+proposal\s+(?:prop[\s-]+)?([A-Za-z0-9_-]+)\s+to\s+(advice|consent|test|ratified|withdrawn)(?:\s+(?:because|reason)\s+(.+))?$",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        raw_pid = m.group(1)
        pid = f"PROP-{raw_pid}" if raw_pid.isdigit() else raw_pid
        status = m.group(2).lower()
        note = (m.group(3) or "Moved via live meeting voice command").strip()
        return [
            {
                "mcp_tool_name": "transition_proposal",
                "mcp_arguments": {
                    "proposal_id": pid,
                    "status": status,
                    "note": note,
                },
                "summary": f"Move proposal {pid} -> {status}",
            }
        ]

    # 5. Create proposal (exact mcp_server.py schema: type, proposed_change)
    m = re.match(r"^(?:create|draft|make|propose)\s+(?:a\s+)?proposal(?:\s+(?:for|to|about|called|titled))?\s+(.+)$", cleaned, re.IGNORECASE)
    if m:
        title = m.group(1).strip(" .")
        return [
            {
                "mcp_tool_name": "create_proposal",
                "mcp_arguments": {
                    "ecosystem_id": ecosystem_id,
                    "title": title[:160],
                    "type": "policy",
                    "proposed_change": title,
                },
                "summary": f"Create proposal: {title[:120]}",
            }
        ]

    # 6. Draft agreement
    m = re.match(r"^(?:create|draft|make)\s+(?:a\s+|an\s+)?agreement(?:\s+(?:for|on|about|called|titled))?\s+(.+)$", cleaned, re.IGNORECASE)
    if m:
        title = m.group(1).strip(" .")
        return [
            {
                "mcp_tool_name": "create_agreement",
                "mcp_arguments": {
                    "ecosystem_id": ecosystem_id,
                    "title": title[:160],
                    "type": "circle_agreement",
                    "text": title,
                },
                "summary": f"Draft agreement: {title[:120]}",
            }
        ]

    # 7. Post share or need
    m = re.match(r"^(?:post|add|offer|request)\s+(?:a\s+)?(share|need)(?:\s+(?:for|in|about))?\s+(.+)$", cleaned, re.IGNORECASE)
    if m:
        kind = m.group(1).lower()
        title = m.group(2).strip(" .")
        return [
            {
                "mcp_tool_name": "post_share_need",
                "mcp_arguments": {
                    "domain": "general",
                    "type": kind,
                    "title": title[:160],
                    "description": title,
                },
                "summary": f"Post {kind}: {title[:120]}",
            }
        ]

    # 8. Join / onboard to ecosystem
    if re.match(r"^(?:join|onboard(?:\s+me)?\s+to)\s+(?:this\s+)?ecosystem", cleaned, re.IGNORECASE):
        return [
            {
                "mcp_tool_name": "join_ecosystem",
                "mcp_arguments": {"ecosystem_id": ecosystem_id},
                "summary": "Join ecosystem via onboarding meeting",
            }
        ]

    # 9. Log effort hours on a work item: "log 2.5 hours on GOV-14 for ..."
    m = re.match(
        r"^(?:log|record)\s+(\d+(?:\.\d+)?)\s+hours?\s+on\s+([A-Za-z]+-\d+)(?:\s+(?:for|note)\s+(.+))?$",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        hrs = float(m.group(1))
        bid = m.group(2).upper()
        note = (m.group(3) or "").strip() or None
        return [
            {
                "mcp_tool_name": "log_work_item_effort",
                "mcp_arguments": {"item_id": bid, "hours": hrs, "note": note},
                "summary": f"Log {hrs}h on {bid}",
            }
        ]

    # 10. Move Kanban work item: "move task GOV-14 to in progress"
    m = re.match(
        r"^(?:move|set)\s+(?:task|item|card|feature|epic)\s+([A-Za-z]+-\d+)\s+to\s+([A-Za-z0-9_\s-]+)$",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        bid = m.group(1).upper()
        sk = re.sub(r"[\s-]+", "_", m.group(2).strip().lower())
        return [
            {
                "mcp_tool_name": "update_work_item",
                "mcp_arguments": {"item_id": bid, "status_key": sk},
                "summary": f"Move {bid} -> {sk}",
            }
        ]

    # 11. Create Kanban work item: "create task <title> in project <KEY>"
    m = re.match(
        r"^(?:create|add|new)\s+(epic|feature|task)\s+(.+?)\s+in\s+project\s+([A-Za-z0-9_-]+)$",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        itype = m.group(1).lower()
        title = m.group(2).strip(" .")
        proj_ref = m.group(3).strip().upper()
        return [
            {
                "mcp_tool_name": "create_work_item",
                "mcp_arguments": {"project_id": proj_ref, "item_type": itype, "title": title[:300]},
                "summary": f"Create {itype} in {proj_ref}: {title[:120]}",
            }
        ]

    # 12. Record advice on linked proposal
    m = re.match(r"^(?:log|record|add)\s+advice\s+(.+)$", cleaned, re.IGNORECASE)
    if m and linked_record_kind == "proposal" and linked_record_id:
        advice = m.group(1).strip()
        return [
            {
                "mcp_tool_name": "record_proposal_advice",
                "mcp_arguments": {
                    "proposal_id": linked_record_id,
                    "advice_text": advice,
                },
                "summary": f"Log advice: {advice[:120]}",
            }
        ]

    return []


async def parse_voice_utterance(
    *,
    text: str,
    speaker: dict[str, Any],
    recent_context: list[str],
) -> list[dict[str, Any]]:
    """Try zero-latency deterministic command parser first, then LiteLLM extraction."""
    fast = parse_fast_voice_command(
        text,
        ecosystem_id=str(speaker.get("ecosystem_id") or ""),
        linked_record_kind=speaker.get("linked_record_kind"),
        linked_record_id=speaker.get("linked_record_id"),
    )
    if fast:
        return fast
    return await extract_governance_actions(speaker, text, recent_context)
