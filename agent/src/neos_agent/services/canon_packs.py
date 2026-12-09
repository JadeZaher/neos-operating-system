"""Importable governance Canon Packs (e.g., OmniOne Canon Pack).

Design invariants:
- Strictly scoped to the requested `ecosystem_id` (NEVER mutates other ecosystems
  on the server and NEVER runs uninvited at server boot).
- Idempotent upsert of canon agreements (with AgreementVersion '1.0', plain_summary
  walkthrough notes, and canon_pack_slug), strictly preserving any extra agreements
  created via proposal in that ecosystem.
- Idempotently creates nested Domains + starting 9-section Primary CircleCharters
  for all 14 ETHOS teams (12 primary across 6 layers + 2 sub-teams under
  `system-overview-coordination`), without overwriting existing customized charters.
- Optionally locks direct agreement edits on the ecosystem and records an immutable
  DecisionRecord for the import.
"""
from __future__ import annotations

import copy
import hashlib
import json
import uuid
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.db.models import (
    Agreement,
    AgreementVersion,
    CircleCharter,
    DecisionRecord,
    Domain,
    Ecosystem,
    Member,
)
from neos_agent.services.charter_pool import (
    compute_charter_completeness,
    ensure_charter_member,
)

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"

_PACK_FILES: dict[str, Path] = {
    "omnione": _DATA_DIR / "omnione_canon_pack.json",
}


class CanonPackNotFoundError(LookupError):
    """Raised when a requested canon pack slug does not exist."""


@lru_cache(maxsize=8)
def _load_pack_cached(pack_slug: str) -> dict[str, Any]:
    path = _PACK_FILES.get(pack_slug)
    if path is None or not path.exists():
        raise CanonPackNotFoundError(f"Unknown canon pack: {pack_slug!r}")
    return json.loads(path.read_text(encoding="utf-8"))


def get_canon_pack(pack_slug: str) -> dict[str, Any]:
    """Return a deep copy of the canon pack payload for `pack_slug`."""
    return copy.deepcopy(_load_pack_cached(pack_slug))


def list_canon_packs() -> list[dict[str, Any]]:
    """Return summary metadata for all available canon packs."""
    packs: list[dict[str, Any]] = []
    for slug in sorted(_PACK_FILES):
        data = _load_pack_cached(slug)
        agreements = data.get("agreements") or []
        teams = data.get("ethos_teams") or []
        packs.append(
            {
                "slug": data["slug"],
                "name": data["name"],
                "version": data.get("version", "1.0"),
                "canon_commit": data.get("canon_commit"),
                "description": data.get("description", ""),
                "agreement_count": len(agreements),
                "walkthrough_note_count": sum(1 for a in agreements if a.get("plain_summary")),
                "ethos_team_count": len(teams),
                "solution_count": sum(len(t.get("solutions") or []) for t in teams),
            }
        )
    return packs


def _fingerprint(code: str, text: str, version: str = "1.0") -> str:
    return hashlib.sha256(f"{code}|{version}|{text}".encode("utf-8")).hexdigest()


async def import_canon_pack(
    session: AsyncSession,
    ecosystem_id: uuid.UUID,
    actor_member: Member,
    pack_slug: str = "omnione",
    lock_agreements: bool = True,
) -> dict[str, Any]:
    """Import a canon pack into a single ecosystem idempotently.

    Preserves all non-pack (e.g., proposal-created) agreements in `ecosystem_id`
    and never reads or writes any rows belonging to other ecosystems.
    """
    if actor_member.ecosystem_id != ecosystem_id:
        raise PermissionError("actor_member does not belong to target ecosystem")

    ecosystem = await session.get(Ecosystem, ecosystem_id)
    if ecosystem is None:
        raise LookupError(f"Ecosystem {ecosystem_id} not found")

    pack = _load_pack_cached(pack_slug)
    today = date.today()

    # ------------------------------------------------------------------
    # 1. Idempotently upsert all canon agreements (never deleting extras)
    # ------------------------------------------------------------------
    existing_agreements = (
        await session.scalars(
            select(Agreement).where(Agreement.ecosystem_id == ecosystem_id)
        )
    ).all()
    by_code: dict[str, Agreement] = {a.agreement_id: a for a in existing_agreements}

    agreements_created = 0
    agreements_updated = 0

    for item in pack.get("agreements") or []:
        code = item["code"]
        fp = _fingerprint(code, item["text"], "1.0")
        existing = by_code.get(code)
        if existing is None:
            agr = Agreement(
                id=uuid.uuid4(),
                ecosystem_id=ecosystem_id,
                agreement_id=code,
                type=item.get("layer") or "ethos",
                title=item["title"],
                version="1.0",
                status="active",
                proposer=actor_member.display_name,
                domain=item.get("cluster_name"),
                text=item["text"],
                hierarchy_level=item.get("field") or "universal",
                ratification_date=today,
                created_date=today,
                version_fingerprint=fp,
                plain_summary=item.get("plain_summary"),
                canon_pack_slug=pack_slug,
            )
            session.add(agr)
            await session.flush()

            session.add(
                AgreementVersion(
                    id=uuid.uuid4(),
                    agreement_id=agr.id,
                    version="1.0",
                    status="active",
                    title=agr.title,
                    text=agr.text,
                    type=agr.type,
                    proposer=agr.proposer,
                    domain=agr.domain,
                    hierarchy_level=agr.hierarchy_level,
                    ratification_date=today,
                    version_fingerprint=fp,
                    change_reason=f"Imported from canon pack '{pack_slug}'",
                    changed_by=actor_member.display_name,
                )
            )
            by_code[code] = agr
            agreements_created += 1
        else:
            existing.title = item["title"]
            existing.text = item["text"]
            existing.type = item.get("layer") or existing.type
            existing.domain = item.get("cluster_name") or existing.domain
            existing.hierarchy_level = item.get("field") or existing.hierarchy_level
            existing.plain_summary = item.get("plain_summary")
            existing.canon_pack_slug = pack_slug
            existing.version_fingerprint = fp

            # Ensure a 1.0 AgreementVersion exists without creating duplicates.
            has_v1 = await session.scalar(
                select(AgreementVersion.id).where(
                    AgreementVersion.agreement_id == existing.id,
                    AgreementVersion.version == "1.0",
                )
            )
            if has_v1 is None:
                session.add(
                    AgreementVersion(
                        id=uuid.uuid4(),
                        agreement_id=existing.id,
                        version="1.0",
                        status=existing.status,
                        title=existing.title,
                        text=existing.text,
                        type=existing.type,
                        proposer=existing.proposer,
                        domain=existing.domain,
                        hierarchy_level=existing.hierarchy_level,
                        ratification_date=existing.ratification_date or today,
                        version_fingerprint=fp,
                        change_reason=f"Synchronized from canon pack '{pack_slug}'",
                        changed_by=actor_member.display_name,
                    )
                )
            agreements_updated += 1

    # ------------------------------------------------------------------
    # 2. Idempotently create nested Domains + Primary CircleCharters
    # ------------------------------------------------------------------
    existing_domains = (
        await session.scalars(
            select(Domain).where(Domain.ecosystem_id == ecosystem_id)
        )
    ).all()
    domains_by_slug: dict[str, Domain] = {d.domain_id: d for d in existing_domains}

    teams = list(pack.get("ethos_teams") or [])
    # Primary teams first so parent_domain_id is resolvable for sub-teams.
    ordered_teams = [t for t in teams if not t.get("parent_slug")] + [
        t for t in teams if t.get("parent_slug")
    ]

    domains_created = 0
    domains_existing = 0
    charters_created = 0
    charters_existing = 0

    for team in ordered_teams:
        slug = team["slug"]
        parent_slug = team.get("parent_slug")
        parent_dom = domains_by_slug.get(parent_slug) if parent_slug else None

        domain = domains_by_slug.get(slug)
        if domain is None:
            domain = Domain(
                id=uuid.uuid4(),
                ecosystem_id=ecosystem_id,
                domain_id=slug,
                name=team["name"],
                version="1.0",
                status="active",
                purpose=team.get("mission") or team.get("description"),
                current_steward=actor_member.display_name,
                steward_id=actor_member.id,
                parent_domain_id=parent_dom.id if parent_dom is not None else None,
                created_by=actor_member.display_name,
                elements={
                    "layer": team.get("layer"),
                    "is_global": bool(team.get("is_global")),
                    "is_sub_team": bool(team.get("is_sub_team")),
                    "kind": team.get("kind"),
                    "description": team.get("description"),
                    "legacy_names": list(team.get("legacy_names") or []),
                    "solutions": copy.deepcopy(team.get("solutions") or []),
                    "canon_pack_slug": pack_slug,
                },
            )
            session.add(domain)
            await session.flush()
            domains_by_slug[slug] = domain
            domains_created += 1
        else:
            if parent_dom is not None and domain.parent_domain_id is None:
                domain.parent_domain_id = parent_dom.id
            domains_existing += 1

        existing_primary = await session.scalar(
            select(CircleCharter).where(
                CircleCharter.ecosystem_id == ecosystem_id,
                CircleCharter.domain_id == domain.id,
                CircleCharter.is_primary.is_(True),
            )
        )
        if existing_primary is None:
            sections = copy.deepcopy(team.get("default_charter_sections") or {})
            charter = CircleCharter(
                id=uuid.uuid4(),
                ecosystem_id=ecosystem_id,
                domain_id=domain.id,
                author_member_id=actor_member.id,
                title=team.get("default_charter_title") or f"{team['name']} — Official Circle Charter",
                status="primary",
                is_primary=True,
                version=1,
                sections=sections,
                completeness=compute_charter_completeness(sections),
            )
            session.add(charter)
            await session.flush()
            await ensure_charter_member(session, charter.id, actor_member.id, role="steward")
            charters_created += 1
        else:
            charters_existing += 1

    # ------------------------------------------------------------------
    # 3. Ecosystem flags + Immutable DecisionRecord
    # ------------------------------------------------------------------
    ecosystem.canon_pack_slug = pack_slug
    if lock_agreements:
        ecosystem.lock_direct_agreement_edits = True

    decision = DecisionRecord(
        id=uuid.uuid4(),
        ecosystem_id=ecosystem_id,
        record_id=f"DEC-CANON-{pack_slug.upper()}-{uuid.uuid4().hex[:8].upper()}",
        date=today,
        holding=(
            f"Imported canon pack '{pack_slug}' ({pack.get('name', pack_slug)} v{pack.get('version', '1.0')}): "
            f"{agreements_created} agreements created, {agreements_updated} updated; "
            f"{domains_created} domains created, {charters_created} primary circle charters created; "
            f"lock_direct_agreement_edits={bool(ecosystem.lock_direct_agreement_edits)}."
        ),
        ratio_decidendi=(
            "Explicit steward-initiated canon pack import scoped strictly to this ecosystem; "
            "existing non-pack agreements and customized charters preserved."
        ),
        source_skill="canon-pack-import",
        artifact_type="canon_pack_import",
        artifact_reference=pack_slug,
        domain="Ecosystem Global",
        precedent_level="ecosystem",
        status="active",
        recorder=actor_member.display_name,
        recorder_role=actor_member.role,
    )
    session.add(decision)
    await session.flush()

    return {
        "pack_slug": pack_slug,
        "ecosystem_id": str(ecosystem_id),
        "agreements_created": agreements_created,
        "agreements_updated": agreements_updated,
        "domains_created": domains_created,
        "domains_existing": domains_existing,
        "charters_created": charters_created,
        "charters_existing": charters_existing,
        "lock_direct_agreement_edits": bool(ecosystem.lock_direct_agreement_edits),
        "decision_record_id": str(decision.id),
    }
