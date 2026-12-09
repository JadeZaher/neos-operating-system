"""DB-verified current-page/record FACTS injection for AI chat (`api/chat.py`)."""
from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import select

from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.models import Agreement, AgreementMemberConsent, Domain, Ecosystem, Proposal
from neos_agent.services.bridge_link import room_quarantine_filter

_UUID_RE = r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
_PROPOSAL_PATH_RE = re.compile(rf"/(?:dashboard/)?proposals/{_UUID_RE}(?:/|$)")
_AGREEMENT_PATH_RE = re.compile(rf"/(?:dashboard/)?agreements/{_UUID_RE}(?:/|$)")
_DOMAIN_PATH_RE = re.compile(rf"/(?:dashboard/)?domains/{_UUID_RE}(?:/|$)")
_ECOSYSTEM_PATH_RE = re.compile(rf"/(?:dashboard/)?ecosystems/{_UUID_RE}(?:/|$)")


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, TypeError):
        return None


async def build_route_facts(
    session,
    page_context: dict[str, Any] | None,
    *,
    ecosystem_ids: list[uuid.UUID],
    caller_member_id: uuid.UUID | None = None,
) -> str:
    """Return a concise DB-verified FACTS block for the record on the user's current route.

    Strictly scoped to `ecosystem_ids` and respects Bridge room-draft quarantine.
    """
    if not page_context or not isinstance(page_context, dict) or not ecosystem_ids:
        return ""

    path = str(page_context.get("path") or "").strip()
    entity_type = str(page_context.get("entity_type") or "").strip().lower()
    entity_id = _parse_uuid(page_context.get("entity_id") or page_context.get("record_id"))

    if not entity_id and path:
        if m := _PROPOSAL_PATH_RE.search(path):
            entity_type, entity_id = "proposal", _parse_uuid(m.group(1))
        elif m := _AGREEMENT_PATH_RE.search(path):
            entity_type, entity_id = "agreement", _parse_uuid(m.group(1))
        elif m := _DOMAIN_PATH_RE.search(path):
            entity_type, entity_id = "domain", _parse_uuid(m.group(1))
        elif m := _ECOSYSTEM_PATH_RE.search(path):
            entity_type, entity_id = "ecosystem", _parse_uuid(m.group(1))

    if not entity_id:
        return ""

    lines: list[str] = []

    if entity_type == "proposal":
        prop = await session.scalar(
            restrict_to_ecosystems(
                select(Proposal).where(
                    Proposal.id == entity_id,
                    room_quarantine_filter(caller_member_id),
                ),
                Proposal,
                ecosystem_ids,
            )
        )
        if prop is None:
            return ""
        lines.append(f"Current Proposal: {prop.title} ({prop.proposal_id})")
        lines.append(f"Status: {prop.status} | Version: {prop.version} | Type: {prop.type}")
        if prop.affected_domain:
            lines.append(f"Affected Domain: {prop.affected_domain}")
        if prop.from_room:
            state = "accepted by author" if prop.room_accepted_at else "quarantined room draft (author-only)"
            lines.append(f"Bridge Origin: {prop.room_ref or 'room'} ({state})")
        if prop.advice_deadline:
            lines.append(f"Advice Deadline: {prop.advice_deadline.isoformat()}")
        if prop.consent_deadline:
            lines.append(f"Consent Deadline: {prop.consent_deadline.isoformat()}")

    elif entity_type == "agreement":
        agr = await session.scalar(
            restrict_to_ecosystems(
                select(Agreement).where(Agreement.id == entity_id),
                Agreement,
                ecosystem_ids,
            )
        )
        if agr is None:
            return ""
        lines.append(f"Current Agreement: {agr.title} ({agr.agreement_id})")
        lines.append(f"Status: {agr.status} | Version: {agr.version} | Hierarchy: {agr.hierarchy_level}")
        if agr.domain:
            lines.append(f"Domain: {agr.domain}")
        if agr.plain_summary:
            lines.append(f"Plain-Language Summary: {agr.plain_summary[:400]}")
        if caller_member_id is not None:
            consent = await session.scalar(
                select(AgreementMemberConsent).where(
                    AgreementMemberConsent.agreement_id == agr.id,
                    AgreementMemberConsent.member_id == caller_member_id,
                    AgreementMemberConsent.agreement_version == agr.version,
                )
            )
            if consent is not None:
                stance = consent.consent_stance
                lines.append(f"Caller Consent Stance: {stance}")
                if stance == "lets_talk" and consent.talk_note:
                    lines.append(f"Caller Question Note: {consent.talk_note[:240]}")

    elif entity_type == "domain":
        dom = await session.scalar(
            restrict_to_ecosystems(
                select(Domain).where(Domain.id == entity_id),
                Domain,
                ecosystem_ids,
                include_shared=False,
            )
        )
        if dom is None:
            return ""
        lines.append(f"Current Domain: {dom.name} ({dom.domain_id})")
        lines.append(f"Status: {dom.status}")
        if dom.purpose:
            lines.append(f"Purpose: {dom.purpose[:300]}")

    elif entity_type == "ecosystem":
        if entity_id not in ecosystem_ids:
            return ""
        eco = await session.get(Ecosystem, entity_id)
        if eco is None:
            return ""
        lines.append(f"Current Ecosystem: {eco.name} (visibility: {eco.visibility}, status: {eco.status})")
        if eco.description:
            lines.append(f"Description: {eco.description[:300]}")

    if not lines:
        return ""
    return "Verified DB FACTS for current route (authoritative, do not contradict):\n" + "\n".join(
        f"- {line}" for line in lines
    )
