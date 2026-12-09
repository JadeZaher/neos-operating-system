"""Sanic REST API blueprint for opt-in AZOA agreement enforcement.

Blueprint: azoa_api_bp, url_prefix="/api/v1/azoa"

Endpoints:
  - GET/PUT  /api/v1/azoa/ecosystems/<ecosystem_id:uuid>/config
  - GET/POST /api/v1/azoa/ecosystems/<ecosystem_id:uuid>/bindings
  - DELETE   /api/v1/azoa/ecosystems/<ecosystem_id:uuid>/bindings/<binding_id:uuid>
  - GET/PUT  /api/v1/azoa/me/preference
  - POST     /api/v1/azoa/me/replay-pending
  - GET      /api/v1/azoa/ecosystems/<ecosystem_id:uuid>/outbox
  - POST     /api/v1/azoa/outbox/<outbox_id:uuid>/stepup
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sanic import Blueprint, json
from sanic.request import Request
from sqlalchemy import select

from neos_agent.api.guards import authenticated, caller_in
from neos_agent.api.policy import is_steward_in
from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.models import (
    Agreement,
    AzoaActiveEffect,
    AzoaAgreementBinding,
    AzoaEcosystemConfig,
    AzoaEnforcementOutbox,
    AzoaMemberPreference,
    Proposal,
    UserExternalIdentity,
)

from .service import (
    ALL_BINDING_TYPES,
    AZOA_PROVIDER,
    load_steward_enrolled_stepup_keys,
    replay_pending_for_member,
    resolve_stepup_expected_audience,
    resolve_stepup_required_algorithms,
    submit_stepup_approval,
)

azoa_api_bp = Blueprint("azoa_api", url_prefix="/api/v1/azoa")


@azoa_api_bp.on_request
async def _require_azoa_enabled(request: Request):
    """Fail-closed 404 when global AZOA enforcement is disabled."""
    if request.method == "OPTIONS":
        return None
    settings = getattr(request.app.ctx, "settings", None)
    if not getattr(settings, "AZOA_ENFORCEMENT_ENABLED", False):
        return json(
            {"error": "AZOA enforcement is not enabled", "code": "AZOA_ENFORCEMENT_DISABLED"},
            status=404,
        )
    return None


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _serialize_config(cfg: AzoaEcosystemConfig) -> dict:
    return {
        "id": str(cfg.id),
        "ecosystem_id": str(cfg.ecosystem_id),
        "enabled": cfg.enabled,
        "azoa_base_url": cfg.azoa_base_url,
        "azoa_tenant_id": cfg.azoa_tenant_id,
        "azoa_oidc_client_id": cfg.azoa_oidc_client_id,
        "has_api_key": bool(cfg.azoa_api_key),
        "require_steward_stepup": cfg.require_steward_stepup,
    }


def _serialize_binding(b: AzoaAgreementBinding) -> dict:
    return {
        "id": str(b.id),
        "ecosystem_id": str(b.ecosystem_id),
        "proposal_id": str(b.proposal_id) if b.proposal_id else None,
        "agreement_id": str(b.agreement_id) if b.agreement_id else None,
        "min_version": b.min_version,
        "binding_type": b.binding_type,
        "config_json": b.config_json or {},
        "revoke_on": b.revoke_on or [],
        "require_stepup": b.require_stepup,
        "is_active": b.is_active,
    }


def _serialize_outbox(row: AzoaEnforcementOutbox) -> dict:
    return {
        "id": str(row.id),
        "ecosystem_id": str(row.ecosystem_id),
        "binding_id": str(row.binding_id) if row.binding_id else None,
        "member_id": str(row.member_id) if row.member_id else None,
        "idempotency_key": row.idempotency_key,
        "operation": row.operation,
        "state": row.state,
        "attempt_count": row.attempt_count,
        "last_error": row.last_error,
        "payload_json": row.payload_json or {},
        "has_stepup_envelope": row.stepup_envelope_json is not None,
        "azoa_receipt_json": row.azoa_receipt_json,
    }


@azoa_api_bp.get("/ecosystems/<ecosystem_id:uuid>/config")
@authenticated
async def get_ecosystem_config(request: Request, ecosystem_id: uuid.UUID):
    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, ecosystem_id)
        if caller is None:
            return json({"error": "Ecosystem membership required"}, status=403)
        cfg = await session.scalar(
            select(AzoaEcosystemConfig).where(AzoaEcosystemConfig.ecosystem_id == ecosystem_id)
        )
        if cfg is None:
            return json({"enabled": False, "configured": False})
        return json({"configured": True, **_serialize_config(cfg)})


@azoa_api_bp.put("/ecosystems/<ecosystem_id:uuid>/config")
@authenticated
async def upsert_ecosystem_config(request: Request, ecosystem_id: uuid.UUID):
    body = request.json if isinstance(request.json, dict) else {}
    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, ecosystem_id)
        if not is_steward_in(caller, ecosystem_id):
            return json({"error": "Only ecosystem stewards may configure AZOA enforcement"}, status=403)

        azoa_base_url = str(body.get("azoa_base_url") or "").strip()
        cfg = await session.scalar(
            select(AzoaEcosystemConfig).where(AzoaEcosystemConfig.ecosystem_id == ecosystem_id)
        )
        if cfg is None:
            if not azoa_base_url:
                return json({"error": "azoa_base_url is required"}, status=400)
            cfg = AzoaEcosystemConfig(
                id=uuid.uuid4(),
                ecosystem_id=ecosystem_id,
                enabled=bool(body.get("enabled", False)),
                azoa_base_url=azoa_base_url,
                azoa_tenant_id=body.get("azoa_tenant_id"),
                azoa_api_key=body.get("azoa_api_key"),
                azoa_oidc_client_id=body.get("azoa_oidc_client_id"),
                require_steward_stepup=bool(body.get("require_steward_stepup", False)),
            )
            session.add(cfg)
        else:
            if "enabled" in body:
                cfg.enabled = bool(body["enabled"])
            if azoa_base_url:
                cfg.azoa_base_url = azoa_base_url
            if "azoa_tenant_id" in body:
                cfg.azoa_tenant_id = body["azoa_tenant_id"]
            if "azoa_api_key" in body:
                cfg.azoa_api_key = body["azoa_api_key"]
            if "azoa_oidc_client_id" in body:
                cfg.azoa_oidc_client_id = body["azoa_oidc_client_id"]
            if "require_steward_stepup" in body:
                cfg.require_steward_stepup = bool(body["require_steward_stepup"])

        await session.commit()
        return json(_serialize_config(cfg))


@azoa_api_bp.get("/ecosystems/<ecosystem_id:uuid>/bindings")
@authenticated
async def list_bindings(request: Request, ecosystem_id: uuid.UUID):
    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, ecosystem_id)
        if caller is None:
            return json({"error": "Ecosystem membership required"}, status=403)
        stmt = select(AzoaAgreementBinding).where(AzoaAgreementBinding.ecosystem_id == ecosystem_id)
        agr_id = request.args.get("agreement_id")
        if agr_id:
            try:
                stmt = stmt.where(AzoaAgreementBinding.agreement_id == uuid.UUID(agr_id))
            except ValueError:
                return json({"error": "Invalid agreement_id"}, status=400)
        rows = list((await session.scalars(stmt)).all())
        return json({"bindings": [_serialize_binding(b) for b in rows]})


@azoa_api_bp.post("/ecosystems/<ecosystem_id:uuid>/bindings")
@authenticated
async def create_binding(request: Request, ecosystem_id: uuid.UUID):
    body = request.json if isinstance(request.json, dict) else {}
    binding_type = str(body.get("binding_type") or "").strip()
    if binding_type not in ALL_BINDING_TYPES:
        return json({"error": f"Unsupported binding_type: {binding_type}"}, status=400)

    proposal_id = None
    agreement_id = None
    try:
        if body.get("proposal_id"):
            proposal_id = uuid.UUID(str(body["proposal_id"]))
        if body.get("agreement_id"):
            agreement_id = uuid.UUID(str(body["agreement_id"]))
    except ValueError:
        return json({"error": "Invalid proposal_id or agreement_id"}, status=400)

    if proposal_id is None and agreement_id is None:
        return json({"error": "Either agreement_id or proposal_id is required"}, status=400)

    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, ecosystem_id)
        if not is_steward_in(caller, ecosystem_id):
            return json({"error": "Only ecosystem stewards may create AZOA bindings"}, status=403)

        if agreement_id is not None:
            agreement = await session.scalar(
                restrict_to_ecosystems(
                    select(Agreement).where(Agreement.id == agreement_id),
                    Agreement,
                    [ecosystem_id],
                    include_shared=False,
                )
            )
            if agreement is None:
                return json({"error": "Agreement not found in this ecosystem"}, status=404)

        if proposal_id is not None:
            proposal = await session.scalar(
                restrict_to_ecosystems(
                    select(Proposal).where(Proposal.id == proposal_id),
                    Proposal,
                    [ecosystem_id],
                    include_shared=False,
                )
            )
            if proposal is None:
                return json({"error": "Proposal not found in this ecosystem"}, status=404)

        binding = AzoaAgreementBinding(
            id=uuid.uuid4(),
            ecosystem_id=ecosystem_id,
            proposal_id=proposal_id,
            agreement_id=agreement_id,
            min_version=str(body.get("min_version") or "1.0"),
            binding_type=binding_type,
            config_json=body.get("config_json") if isinstance(body.get("config_json"), dict) else {},
            revoke_on=body.get("revoke_on") if isinstance(body.get("revoke_on"), list) else [],
            require_stepup=bool(body.get("require_stepup", False)),
            is_active=bool(body.get("is_active", True)),
        )
        session.add(binding)
        await session.commit()
        return json(_serialize_binding(binding), status=201)


@azoa_api_bp.delete("/ecosystems/<ecosystem_id:uuid>/bindings/<binding_id:uuid>")
@authenticated
async def deactivate_binding(request: Request, ecosystem_id: uuid.UUID, binding_id: uuid.UUID):
    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, ecosystem_id)
        if not is_steward_in(caller, ecosystem_id):
            return json({"error": "Only ecosystem stewards may remove AZOA bindings"}, status=403)
        binding = await session.get(AzoaAgreementBinding, binding_id)
        if binding is None or binding.ecosystem_id != ecosystem_id:
            return json({"error": "Binding not found"}, status=404)
        binding.is_active = False
        await session.commit()
        return json({"deactivated": True, "id": str(binding.id)})


@azoa_api_bp.get("/me/preference")
@authenticated
async def get_member_preference(request: Request):
    eco_id_raw = request.args.get("ecosystem_id")
    if not eco_id_raw:
        return json({"error": "ecosystem_id query parameter is required"}, status=400)
    try:
        eco_id = uuid.UUID(eco_id_raw)
    except ValueError:
        return json({"error": "Invalid ecosystem_id"}, status=400)

    async with request.app.ctx.db() as session:
        member = await caller_in(session, request, eco_id)
        if member is None:
            return json({"error": "Ecosystem membership required"}, status=403)
        ident = await session.scalar(
            select(UserExternalIdentity).where(
                UserExternalIdentity.user_id == member.user_id,
                UserExternalIdentity.provider == AZOA_PROVIDER,
                UserExternalIdentity.revoked_at.is_(None),
            )
        )
        pref = await session.scalar(
            select(AzoaMemberPreference).where(
                AzoaMemberPreference.ecosystem_id == eco_id,
                AzoaMemberPreference.member_id == member.id,
            )
        )
        return json({
            "ecosystem_id": str(eco_id),
            "member_id": str(member.id),
            "azoa_linked": ident is not None,
            "opted_in": bool(pref is not None and pref.enforcement_opt_in_at is not None and pref.revoked_at is None),
            "enforcement_opt_in_at": pref.enforcement_opt_in_at.isoformat() if pref and pref.enforcement_opt_in_at else None,
            "revoked_at": pref.revoked_at.isoformat() if pref and pref.revoked_at else None,
        })


@azoa_api_bp.put("/me/preference")
@authenticated
async def set_member_preference(request: Request):
    body = request.json if isinstance(request.json, dict) else {}
    eco_id_raw = body.get("ecosystem_id")
    if not eco_id_raw:
        return json({"error": "ecosystem_id is required"}, status=400)
    try:
        eco_id = uuid.UUID(str(eco_id_raw))
    except ValueError:
        return json({"error": "Invalid ecosystem_id"}, status=400)

    opt_in = bool(body.get("opt_in", False))
    async with request.app.ctx.db() as session:
        member = await caller_in(session, request, eco_id)
        if member is None:
            return json({"error": "Ecosystem membership required"}, status=403)

        pref = await session.scalar(
            select(AzoaMemberPreference).where(
                AzoaMemberPreference.ecosystem_id == eco_id,
                AzoaMemberPreference.member_id == member.id,
            )
        )
        now = _utcnow_naive()
        if pref is None:
            pref = AzoaMemberPreference(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                member_id=member.id,
                user_id=member.user_id,
                enforcement_opt_in_at=now if opt_in else None,
                revoked_at=None if opt_in else now,
            )
            session.add(pref)
        else:
            if opt_in:
                pref.enforcement_opt_in_at = now
                pref.revoked_at = None
            else:
                pref.revoked_at = now

        await session.commit()
        return json({
            "ecosystem_id": str(eco_id),
            "member_id": str(member.id),
            "opted_in": bool(pref.enforcement_opt_in_at is not None and pref.revoked_at is None),
        })


@azoa_api_bp.post("/me/replay-pending")
@authenticated
async def replay_my_pending_entitlements(request: Request):
    """POST /api/v1/azoa/me/replay-pending — Idempotently replay `skipped_unlinked` outbox rows."""
    body = request.json if isinstance(request.json, dict) else {}
    eco_id_raw = body.get("ecosystem_id") or request.args.get("ecosystem_id")
    if not eco_id_raw:
        return json({"error": "ecosystem_id is required"}, status=400)
    try:
        eco_id = uuid.UUID(str(eco_id_raw))
    except ValueError:
        return json({"error": "Invalid ecosystem_id"}, status=400)

    async with request.app.ctx.db() as session:
        session.info["settings"] = request.app.ctx.settings
        member = await caller_in(session, request, eco_id)
        if member is None:
            return json({"error": "Ecosystem membership required"}, status=403)

        replayed = await replay_pending_for_member(
            session,
            ecosystem_id=eco_id,
            member=member,
        )
        await session.commit()
        return json({
            "replayed_count": len(replayed),
            "outbox_ids": [str(r.id) for r in replayed],
            "states": {str(r.id): r.state for r in replayed},
        })


@azoa_api_bp.get("/ecosystems/<ecosystem_id:uuid>/outbox")
@authenticated
async def list_outbox(request: Request, ecosystem_id: uuid.UUID):
    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, ecosystem_id)
        if not is_steward_in(caller, ecosystem_id):
            return json({"error": "Only ecosystem stewards may inspect AZOA outbox"}, status=403)

        stmt = select(AzoaEnforcementOutbox).where(
            AzoaEnforcementOutbox.ecosystem_id == ecosystem_id
        ).order_by(AzoaEnforcementOutbox.created_at.desc())
        state_filter = request.args.get("state")
        if state_filter:
            stmt = stmt.where(AzoaEnforcementOutbox.state == state_filter)
        rows = list((await session.scalars(stmt)).all())
        effects = list(
            (
                await session.scalars(
                    select(AzoaActiveEffect).where(AzoaActiveEffect.ecosystem_id == ecosystem_id)
                )
            ).all()
        )
        return json({
            "outbox": [_serialize_outbox(r) for r in rows],
            "active_effects": [
                {
                    "id": str(e.id),
                    "agreement_id": str(e.agreement_id) if e.agreement_id else None,
                    "member_id": str(e.member_id) if e.member_id else None,
                    "effect_kind": e.effect_kind,
                    "external_resource_id": e.external_resource_id,
                    "revoked_at": e.revoked_at.isoformat() if e.revoked_at else None,
                }
                for e in effects
            ],
        })


@azoa_api_bp.post("/outbox/<outbox_id:uuid>/stepup")
@authenticated
async def submit_outbox_stepup(request: Request, outbox_id: uuid.UUID):
    """POST /api/v1/azoa/outbox/<outbox_id>/stepup — Verify AZOA-APPROVE-v2/v1 envelope and release row.

    Enrolled keys, expected audience, and required algorithm policy are loaded
    exclusively from server-trusted DB records and node configuration (never
    from the untrusted HTTP request body).
    """
    body = request.json if isinstance(request.json, dict) else {}
    envelope = body.get("envelope")
    if not isinstance(envelope, dict):
        return json({"error": "envelope is required"}, status=400)

    req_obj = envelope.get("request")
    device_id = req_obj.get("deviceId") if isinstance(req_obj, dict) else None

    async with request.app.ctx.db() as session:
        row = await session.get(AzoaEnforcementOutbox, outbox_id)
        if row is None:
            return json({"error": "Outbox item not found"}, status=404)
        caller = await caller_in(session, request, row.ecosystem_id)
        if not is_steward_in(caller, row.ecosystem_id):
            return json({"error": "Only ecosystem stewards may submit step-up approvals"}, status=403)

        eco_config = await session.scalar(
            select(AzoaEcosystemConfig).where(AzoaEcosystemConfig.ecosystem_id == row.ecosystem_id)
        )
        settings = getattr(request.app.ctx, "settings", None)
        enrolled_keys, expected_subject = await load_steward_enrolled_stepup_keys(
            session,
            caller.user_id,
            device_id=str(device_id) if device_id is not None else None,
        )
        if not enrolled_keys:
            return json(
                {"error": "No server-enrolled step-up keys found for steward", "reason": "NO_ENROLLED_KEYS"},
                status=422,
            )

        expected_audience = resolve_stepup_expected_audience(eco_config, settings)
        required_algorithms = resolve_stepup_required_algorithms(settings)

        ok, reason = await submit_stepup_approval(
            session,
            row,
            envelope,
            enrolled_keys=enrolled_keys,
            expected_audience=expected_audience,
            expected_subject=expected_subject,
            required_algorithms=required_algorithms,
        )
        if not ok:
            return json({"error": "Step-up verification failed", "reason": reason}, status=422)
        await session.commit()
        return json({"released": True, "outbox": _serialize_outbox(row)})
