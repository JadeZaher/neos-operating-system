"""Async outbox worker dispatching pending AZOA enforcement commands with Idempotency-Key headers."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select

from neos_agent.db.models import (
    AzoaActiveEffect,
    AzoaEcosystemConfig,
    AzoaEnforcementOutbox,
)

logger = logging.getLogger(__name__)

MAX_DISPATCH_ATTEMPTS = 5
GRANT_OPERATIONS = frozenset({
    "action_invite",
    "role_credential",
    "escrow_hold",
    "reserve_allocation",
    "workflow_trigger",
})


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _resolve_request_spec(
    eco_config: AzoaEcosystemConfig,
    row: AzoaEnforcementOutbox,
) -> tuple[str, str, dict[str, Any]]:
    """Map an outbox operation to `(method, url, body)` on the ecosystem's AZOA node."""
    base = eco_config.azoa_base_url.rstrip("/")
    payload = dict(row.payload_json or {})
    cfg = dict(payload.get("config") or {})
    op = row.operation

    if op == "action_invite":
        zone_id = cfg.get("action_id") or cfg.get("zone_id") or "default"
        return (
            "POST",
            f"{base}/api/action/{zone_id}/invite",
            {
                "subject": payload.get("azoa_subject"),
                "azoa_id": payload.get("azoa_id"),
                "agreement_id": payload.get("agreement_id"),
                "agreement_version": payload.get("agreement_version"),
                "role": cfg.get("role", "member"),
            },
        )

    if op == "role_credential":
        return (
            "POST",
            f"{base}/api/tenant/credentials/role-attestation",
            {
                "subject": payload.get("azoa_subject"),
                "azoa_id": payload.get("azoa_id"),
                "agreement_id": payload.get("agreement_id"),
                "agreement_version": payload.get("agreement_version"),
                "credential_type": cfg.get("credential_type", "role_attestation"),
                "role": cfg.get("role", "member"),
                "non_financial": True,
            },
        )

    if op == "escrow_hold":
        body: dict[str, Any] = {
            "subject": payload.get("azoa_subject"),
            "agreement_id": payload.get("agreement_id"),
            "agreement_version": payload.get("agreement_version"),
            "decision_record_id": payload.get("decision_record_id"),
            "amount": cfg.get("amount"),
            "currency": cfg.get("currency"),
            "escrow_account_id": cfg.get("escrow_account_id"),
        }
        if row.stepup_envelope_json is not None:
            body["stepup_envelope"] = row.stepup_envelope_json
        return ("POST", f"{base}/api/holds/start", body)

    if op == "reserve_allocation":
        body = {
            "subject": payload.get("azoa_subject"),
            "agreement_id": payload.get("agreement_id"),
            "agreement_version": payload.get("agreement_version"),
            "decision_record_id": payload.get("decision_record_id"),
            "reserve_id": cfg.get("reserve_id"),
            "amount": cfg.get("amount"),
        }
        if row.stepup_envelope_json is not None:
            body["stepup_envelope"] = row.stepup_envelope_json
        return ("POST", f"{base}/api/reserves/allocate", body)

    if op == "workflow_trigger":
        zone_id = cfg.get("action_id") or cfg.get("zone_id") or "default"
        return (
            "POST",
            f"{base}/api/action/{zone_id}/runs",
            {
                "agreement_id": payload.get("agreement_id"),
                "agreement_version": payload.get("agreement_version"),
                "decision_record_id": payload.get("decision_record_id"),
                "inputs": cfg.get("inputs", {}),
            },
        )

    if op == "workflow_signal":
        run_id = cfg.get("run_id") or payload.get("run_id") or "latest"
        return (
            "POST",
            f"{base}/api/action/runs/{run_id}/signal",
            {
                "signal_name": payload.get("signal_name") or cfg.get("signal_name") or "signal",
                "agreement_id": payload.get("agreement_id"),
                "proposal_id": payload.get("proposal_id"),
                "test_report_id": payload.get("test_report_id"),
                "review_record_id": payload.get("review_record_id"),
            },
        )

    if op == "revoke_effect":
        effect_kind = payload.get("effect_kind")
        ext_id = payload.get("external_resource_id") or "unknown"
        if effect_kind == "action_invite":
            zone_id = cfg.get("action_id") or cfg.get("zone_id") or "default"
            subject = payload.get("azoa_subject") or ext_id
            return (
                "DELETE",
                f"{base}/api/action/{zone_id}/invite/{subject}",
                {"reason": payload.get("reason"), "external_resource_id": ext_id},
            )
        return (
            "POST",
            f"{base}/api/tenant/effects/{ext_id}/revoke",
            {
                "effect_kind": effect_kind,
                "subject": payload.get("azoa_subject"),
                "reason": payload.get("reason"),
            },
        )

    if op == "revoke_tenant_consent":
        subject = payload.get("azoa_subject") or "unknown"
        return (
            "DELETE",
            f"{base}/api/tenant/consent/{subject}",
            {"reason": payload.get("reason"), "ecosystem_id": payload.get("ecosystem_id")},
        )

    raise ValueError(f"Unsupported AZOA outbox operation: {op}")


async def drain_azoa_outbox(
    session,
    http_client: httpx.AsyncClient | None = None,
    *,
    ecosystem_id: uuid.UUID | None = None,
    limit: int = 50,
) -> dict[str, int]:
    """Dispatch `pending` AZOA outbox rows with `Idempotency-Key` headers and record `AzoaActiveEffect` receipts."""
    stmt = (
        select(AzoaEnforcementOutbox)
        .where(AzoaEnforcementOutbox.state == "pending")
        .order_by(AzoaEnforcementOutbox.created_at.asc())
        .limit(limit)
    )
    if ecosystem_id is not None:
        stmt = stmt.where(AzoaEnforcementOutbox.ecosystem_id == ecosystem_id)

    rows = list((await session.scalars(stmt)).all())
    stats = {"processed": 0, "applied": 0, "failed": 0, "skipped": 0}
    if not rows:
        return stats

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15)
    try:
        for row in rows:
            eco_config = await session.scalar(
                select(AzoaEcosystemConfig).where(
                    AzoaEcosystemConfig.ecosystem_id == row.ecosystem_id,
                    AzoaEcosystemConfig.enabled.is_(True),
                )
            )
            if eco_config is None:
                stats["skipped"] += 1
                continue

            stats["processed"] += 1
            row.attempt_count = (row.attempt_count or 0) + 1
            try:
                method, url, body = _resolve_request_spec(eco_config, row)
                headers = {
                    "Idempotency-Key": row.idempotency_key,
                    "Content-Type": "application/json",
                }
                if eco_config.azoa_api_key:
                    headers["Authorization"] = f"Bearer {eco_config.azoa_api_key}"
                if eco_config.azoa_tenant_id:
                    headers["X-AZOA-Tenant-Id"] = eco_config.azoa_tenant_id

                resp = await client.request(method, url, json=body, headers=headers)
            except Exception as exc:
                row.last_error = f"{type(exc).__name__}: {exc}"
                if row.attempt_count >= MAX_DISPATCH_ATTEMPTS:
                    row.state = "failed"
                stats["failed"] += 1
                continue

            if 200 <= resp.status_code < 300:
                try:
                    receipt = resp.json() if resp.content else {"status": resp.status_code}
                except Exception:
                    receipt = {"status": resp.status_code, "text": resp.text[:500]}

                row.azoa_receipt_json = receipt if isinstance(receipt, dict) else {"receipt": receipt}
                row.state = "applied"
                row.last_error = None
                stats["applied"] += 1

                payload = row.payload_json or {}
                if row.operation in GRANT_OPERATIONS:
                    ext_id = str(
                        (row.azoa_receipt_json or {}).get("resource_id")
                        or (row.azoa_receipt_json or {}).get("id")
                        or row.idempotency_key
                    )[:255]
                    agr_id_raw = payload.get("agreement_id")
                    session.add(
                        AzoaActiveEffect(
                            id=uuid.uuid4(),
                            ecosystem_id=row.ecosystem_id,
                            agreement_id=uuid.UUID(str(agr_id_raw)) if agr_id_raw else None,
                            agreement_version=str(payload.get("agreement_version") or "1.0")[:32],
                            binding_id=row.binding_id,
                            member_id=row.member_id,
                            effect_kind=row.operation,
                            external_resource_id=ext_id,
                        )
                    )
                elif row.operation == "revoke_effect":
                    effect_id_raw = payload.get("effect_id")
                    if effect_id_raw:
                        effect = await session.get(AzoaActiveEffect, uuid.UUID(str(effect_id_raw)))
                        if effect is not None and effect.revoked_at is None:
                            effect.revoked_at = _utcnow_naive()
            else:
                row.last_error = f"HTTP {resp.status_code}: {resp.text[:400]}"
                if row.attempt_count >= MAX_DISPATCH_ATTEMPTS:
                    row.state = "failed"
                stats["failed"] += 1

        await session.flush()
    finally:
        if owns_client:
            await client.aclose()

    return stats
