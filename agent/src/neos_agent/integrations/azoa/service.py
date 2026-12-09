"""Opt-in AZOA agreement enforcement service, hooks, and AZOA-APPROVE-v2 step-up verifier.

Three-level opt-in:
  1. Node setting: ``settings.AZOA_ENFORCEMENT_ENABLED is True``
  2. Ecosystem config: ``AzoaEcosystemConfig(ecosystem_id=..., enabled=True)``
  3. Member preference: ``AzoaMemberPreference(enforcement_opt_in_at != None, revoked_at=None)``
     plus an active ``UserExternalIdentity(provider="azoa", revoked_at=None)``

Zero lock-in guarantee:
  - Tier 0 anonymous members are NEVER auto-provisioned with custodial AZOA shells.
  - Governance ceremonies NEVER fail because a member is unlinked or not opted in.
  - Instead, an ``AzoaEnforcementOutbox(state="skipped_unlinked")`` row is written
    and can be replayed idempotently via ``replay_pending_for_member()`` if they opt in later.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from cryptography.hazmat.primitives.serialization import load_der_public_key, load_pem_public_key
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from neos_agent.auth.did import decode_did_key
from neos_agent.config import get_settings
from neos_agent.db.models import (
    Agreement,
    AgreementMemberConsent,
    AzoaActiveEffect,
    AzoaAgreementBinding,
    AzoaEcosystemConfig,
    AzoaEnforcementOutbox,
    AzoaMemberPreference,
    DecisionRecord,
    Member,
    Proposal,
    ReviewRecord,
    TestReport,
    UserDeviceKey,
    UserExternalIdentity,
)
from neos_agent.services import act_gates
from neos_agent.services.engagement_events import (
    DomainOccurrence,
    on_domain_occurrence,
    remove_domain_occurrence_listener,
)

logger = logging.getLogger(__name__)

APPROVAL_CONTEXT_V1 = "AZOA-APPROVE-v1"
APPROVAL_CONTEXT_V2 = "AZOA-APPROVE-v2"
AZOA_PROVIDER = "azoa"

MEMBER_SCOPED_BINDING_TYPES = frozenset({
    "action_invite",
    "role_credential",
    "escrow_hold",
    "reserve_allocation",
})
ALL_BINDING_TYPES = frozenset({
    "action_invite",
    "role_credential",
    "escrow_hold",
    "reserve_allocation",
    "workflow_trigger",
    "workflow_signal",
})

_HOOKS_REGISTERED = False


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_azoa_enforcement_enabled(session=None, settings=None) -> bool:
    """Level-1 opt-in check: node-wide ``AZOA_ENFORCEMENT_ENABLED``."""
    cfg = settings
    if cfg is None and session is not None and hasattr(session, "info"):
        cfg = session.info.get("settings")
    if cfg is None:
        try:
            cfg = get_settings()
        except Exception:
            return False
    return getattr(cfg, "AZOA_ENFORCEMENT_ENABLED", False) is True


def make_idempotency_key(
    ecosystem_id: uuid.UUID | str,
    agreement_id: uuid.UUID | str,
    version: str,
    binding_id: uuid.UUID | str,
    subject_key: str,
) -> str:
    """Deterministic outbox idempotency key."""
    return f"neos:{ecosystem_id}:{agreement_id}:v{version}:{binding_id}:{subject_key}"


# ---------------------------------------------------------------------------
# AZOA-APPROVE-v2 / v1 Composite Step-Up Verification
# ---------------------------------------------------------------------------

def canonical_json(obj: Any) -> str:
    """Canonical compact sorted-key JSON matching azoa-authenticator's `canonicalJson`."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest_action_detail(detail: dict[str, Any]) -> str:
    """WYSIWYS SHA3-256 digest over canonical `action.detail`."""
    digest = hashlib.sha3_256(canonical_json(detail).encode("utf-8")).hexdigest()
    return f"sha3-256:{digest}"


def _decode_bytes(raw: bytes | str) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if not isinstance(raw, str):
        raise ValueError("Expected bytes or base64url/hex string")
    text = raw.strip()
    if text.startswith("-----BEGIN "):
        return text.encode("utf-8")
    # Try base64url first (azoa-authenticator wire format)
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception:
        return bytes.fromhex(text)


def compute_key_set_digest(enrolled_keys: list[dict[str, Any]]) -> str:
    """Deterministic SHA3-256 commitment over enrolled `{alg, keyId, pkDigest}` sorted by `(alg, keyId)`."""
    descriptors = []
    for key in enrolled_keys:
        pk_bytes = _decode_bytes(key["publicKey"])
        descriptors.append({
            "alg": str(key["alg"]),
            "keyId": str(key["keyId"]),
            "pkDigest": f"sha3-256:{hashlib.sha3_256(pk_bytes).hexdigest()}",
        })
    descriptors.sort(key=lambda d: (d["alg"], d["keyId"]))
    digest = hashlib.sha3_256(canonical_json(descriptors).encode("utf-8")).hexdigest()
    return f"sha3-256:{digest}"


def _load_es256_public_key(pk_bytes: bytes) -> ec.EllipticCurvePublicKey:
    if pk_bytes.startswith(b"-----BEGIN "):
        key = load_pem_public_key(pk_bytes)
        if not isinstance(key, ec.EllipticCurvePublicKey):
            raise ValueError("PEM key is not an EC public key")
        return key
    if len(pk_bytes) == 65 and pk_bytes[0] == 0x04:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pk_bytes)
    key = load_der_public_key(pk_bytes)
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise ValueError("DER key is not an EC public key")
    return key


def _verify_es256_signature(sig_bytes: bytes, payload: bytes, pk_bytes: bytes) -> bool:
    """Verify an ES256 signature in either IEEE P1363 raw 64-byte `r||s` or ASN.1 DER format."""
    try:
        pub = _load_es256_public_key(pk_bytes)
        if len(sig_bytes) == 64:
            r = int.from_bytes(sig_bytes[:32], "big")
            s = int.from_bytes(sig_bytes[32:], "big")
            der_sig = asym_utils.encode_dss_signature(r, s)
        else:
            der_sig = sig_bytes
        pub.verify(der_sig, payload, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def verify_stepup_envelope(
    envelope: dict[str, Any],
    *,
    enrolled_keys: list[dict[str, Any]],
    expected_detail_fields: dict[str, Any] | None = None,
    expected_audience: str | None = None,
    expected_subject: str | None = None,
    required_algorithms: tuple[str, ...] = ("ES256",),
    extra_verifiers: dict[str, Callable[[bytes, bytes, bytes], bool]] | None = None,
    now_seconds: float | None = None,
) -> tuple[bool, str | None]:
    """Verify an `AZOA-APPROVE-v2` (or `v1`) composite step-up envelope.

    Checks context, expiry, audience, WYSIWYS SHA3-256 action digest, bound
    governance fields (`decision_record_id`, `agreement_id`, `version_fingerprint`),
    composite `keySetDigest` (mandatory in v2 or whenever present), algorithm
    policy, and every enrolled key's signature.
    """
    if not isinstance(envelope, dict):
        return False, "MALFORMED_ENVELOPE"
    req = envelope.get("request")
    sigs = envelope.get("signatures")
    if not isinstance(req, dict) or not isinstance(sigs, list):
        return False, "MALFORMED_ENVELOPE"

    ctx = req.get("context")
    if ctx not in {APPROVAL_CONTEXT_V1, APPROVAL_CONTEXT_V2}:
        return False, "CONTEXT_MISMATCH"

    now = time.time() if now_seconds is None else now_seconds
    expires_at = req.get("expiresAt")
    if not isinstance(expires_at, (int, float)) or now >= expires_at:
        return False, "EXPIRED"

    if expected_audience is not None and req.get("audience") != expected_audience:
        return False, "AUDIENCE_MISMATCH"

    if expected_subject is not None and req.get("subject") != expected_subject:
        return False, "SUBJECT_MISMATCH"

    action = req.get("action")
    if not isinstance(action, dict) or not isinstance(action.get("detail"), dict):
        return False, "DIGEST_MISMATCH"

    detail = action["detail"]
    expected_digest = digest_action_detail(detail)
    supplied_digest = action.get("digest")
    if not isinstance(supplied_digest, str) or not hmac.compare_digest(expected_digest, supplied_digest):
        return False, "DIGEST_MISMATCH"

    # Bind governance artifact fields into WYSIWYS detail
    for field_name, expected_val in (expected_detail_fields or {}).items():
        if expected_val is not None and str(detail.get(field_name) or "") != str(expected_val):
            return False, f"DETAIL_MISMATCH:{field_name}"

    if not enrolled_keys:
        return False, "POLICY_UNMET"

    # Composite keySetDigest binding (mandatory in AZOA-APPROVE-v2 or whenever supplied)
    if ctx == APPROVAL_CONTEXT_V2 or req.get("keySetDigest") is not None:
        computed_ksd = compute_key_set_digest(enrolled_keys)
        supplied_ksd = req.get("keySetDigest")
        if not isinstance(supplied_ksd, str) or not hmac.compare_digest(computed_ksd, supplied_ksd):
            return False, "KEYSET_MISMATCH"

    enrolled_algs = {str(k["alg"]) for k in enrolled_keys}
    for req_alg in required_algorithms:
        if req_alg not in enrolled_algs:
            return False, f"POLICY_UNMET:{req_alg}"

    sig_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in sigs:
        if not isinstance(entry, dict):
            return False, "UNEXPECTED_SIGNATURE"
        pair = (str(entry.get("alg") or ""), str(entry.get("keyId") or ""))
        if pair in sig_by_key:
            return False, "UNEXPECTED_SIGNATURE"
        sig_by_key[pair] = entry

    enrolled_pairs = {(str(k["alg"]), str(k["keyId"])) for k in enrolled_keys}
    for pair in sig_by_key:
        if pair not in enrolled_pairs:
            return False, f"UNEXPECTED_SIGNATURE:{pair[0]}"

    verifiers: dict[str, Callable[[bytes, bytes, bytes], bool]] = {"ES256": _verify_es256_signature}
    if extra_verifiers:
        verifiers.update(extra_verifiers)

    payload = canonical_json(req).encode("utf-8")
    for key in enrolled_keys:
        alg = str(key["alg"])
        key_id = str(key["keyId"])
        verifier = verifiers.get(alg)
        if verifier is None:
            return False, f"UNSUPPORTED_ALGORITHM:{alg}"
        entry = sig_by_key.get((alg, key_id))
        if entry is None:
            return False, f"MISSING_SIGNATURE:{alg}"
        try:
            sig_bytes = _decode_bytes(entry["sig"])
            pk_bytes = _decode_bytes(key["publicKey"])
        except Exception:
            return False, f"BAD_SIGNATURE:{alg}"
        if not verifier(sig_bytes, payload, pk_bytes):
            return False, f"BAD_SIGNATURE:{alg}"

    return True, None


def resolve_stepup_required_algorithms(settings=None) -> tuple[str, ...]:
    """Resolve server-enforced AZOA step-up algorithm policy from node settings."""
    cfg = settings
    if cfg is None:
        try:
            cfg = get_settings()
        except Exception:
            cfg = None
    raw = getattr(cfg, "AZOA_STEPUP_REQUIRED_ALGORITHMS", "ES256") if cfg is not None else "ES256"
    if isinstance(raw, (list, tuple)):
        algs = tuple(str(a).strip() for a in raw if str(a).strip())
    else:
        algs = tuple(part.strip() for part in str(raw or "").split(",") if part.strip())
    return algs or ("ES256",)


def resolve_stepup_expected_audience(
    eco_config: AzoaEcosystemConfig | None,
    settings=None,
) -> str:
    """Resolve server-trusted expected audience for AZOA-APPROVE-v2/v1 step-up envelopes."""
    if eco_config is not None and eco_config.azoa_oidc_client_id:
        return eco_config.azoa_oidc_client_id.strip()
    if settings is not None:
        aud = (getattr(settings, "AZOA_OIDC_AUDIENCE", "") or "").strip()
        if aud:
            return aud
        cid = (getattr(settings, "AZOA_OIDC_CLIENT_ID", "") or "").strip()
        if cid:
            return cid
    return "neos-node"


def _sanitize_enrolled_key_list(raw_keys: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_keys, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_keys:
        if not isinstance(item, dict):
            continue
        alg = str(item.get("alg") or "").strip()
        key_id = str(item.get("keyId") or "").strip()
        pub = item.get("publicKey")
        if alg and key_id and isinstance(pub, (str, bytes, bytearray)) and pub:
            out.append({"alg": alg, "keyId": key_id, "publicKey": pub})
    return out


async def load_steward_enrolled_stepup_keys(
    session,
    user_id: uuid.UUID,
    *,
    device_id: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Load server-trusted enrolled step-up keys for a steward from DB.

    Priority:
      1. Active ``UserExternalIdentity(provider="azoa")`` ``metadata_json``
         (``devices[device_id]`` when a ``devices`` map is present, else ``enrolled_keys``).
      2. Active non-revoked P-256 ``UserDeviceKey`` rows owned by ``user_id``.

    Returns ``(enrolled_keys, expected_subject)``. Never trusts keys from the HTTP request.
    """
    ident = await session.scalar(
        select(UserExternalIdentity).where(
            UserExternalIdentity.user_id == user_id,
            UserExternalIdentity.provider == AZOA_PROVIDER,
            UserExternalIdentity.revoked_at.is_(None),
        )
    )
    if ident is not None and isinstance(ident.metadata_json, dict):
        devices = ident.metadata_json.get("devices")
        if isinstance(devices, dict):
            dev_key = str(device_id or "").strip()
            if dev_key and dev_key in devices:
                return _sanitize_enrolled_key_list(devices[dev_key]), ident.subject
            return [], ident.subject
        ext_keys = _sanitize_enrolled_key_list(ident.metadata_json.get("enrolled_keys"))
        if ext_keys:
            return ext_keys, ident.subject

    # Fallback: derive ES256 enrolled keys from the steward's active P-256 UserDeviceKey rows
    device_keys = list(
        (
            await session.scalars(
                select(UserDeviceKey)
                .where(
                    UserDeviceKey.user_id == user_id,
                    UserDeviceKey.revoked_at.is_(None),
                    UserDeviceKey.key_alg == "p256",
                )
                .order_by(UserDeviceKey.created_at.asc())
            )
        ).all()
    )
    derived: list[dict[str, Any]] = []
    for dk in device_keys:
        try:
            alg, compressed = decode_did_key(dk.key_did)
            if alg != "p256":
                continue
            pub_obj = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), compressed)
            uncompressed = pub_obj.public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )
            pub_b64 = base64.urlsafe_b64encode(uncompressed).rstrip(b"=").decode("ascii")
            derived.append({"alg": "ES256", "keyId": dk.key_did, "publicKey": pub_b64})
        except ValueError:
            continue
    return derived, (ident.subject if ident is not None else None)


async def submit_stepup_approval(
    session,
    outbox_row: AzoaEnforcementOutbox,
    envelope: dict[str, Any],
    *,
    enrolled_keys: list[dict[str, Any]],
    expected_audience: str | None = None,
    expected_subject: str | None = None,
    required_algorithms: tuple[str, ...] = ("ES256",),
    extra_verifiers: dict[str, Callable[[bytes, bytes, bytes], bool]] | None = None,
    now_seconds: float | None = None,
) -> tuple[bool, str | None]:
    """Verify a steward `AZOA-APPROVE-v2`/`v1` envelope and release an `awaiting_stepup` outbox row."""
    if outbox_row.state != "awaiting_stepup":
        return False, "OUTBOX_NOT_AWAITING_STEPUP"

    payload = outbox_row.payload_json or {}
    expected_fields = {
        k: payload.get(k)
        for k in ("decision_record_id", "agreement_id", "version_fingerprint")
        if payload.get(k) is not None
    }
    ok, reason = verify_stepup_envelope(
        envelope,
        enrolled_keys=enrolled_keys,
        expected_detail_fields=expected_fields,
        expected_audience=expected_audience,
        expected_subject=expected_subject,
        required_algorithms=required_algorithms,
        extra_verifiers=extra_verifiers,
        now_seconds=now_seconds,
    )
    if not ok:
        return False, reason

    outbox_row.stepup_envelope_json = envelope
    outbox_row.state = "pending"
    outbox_row.last_error = None
    await session.flush()
    return True, None


# ---------------------------------------------------------------------------
# Outbox Enqueue & Opt-In Resolution Helpers
# ---------------------------------------------------------------------------

async def _get_enabled_ecosystem_config(session, ecosystem_id: uuid.UUID) -> AzoaEcosystemConfig | None:
    if not is_azoa_enforcement_enabled(session):
        return None
    return await session.scalar(
        select(AzoaEcosystemConfig).where(
            AzoaEcosystemConfig.ecosystem_id == ecosystem_id,
            AzoaEcosystemConfig.enabled.is_(True),
        )
    )


async def _resolve_member_azoa_link(
    session,
    ecosystem_id: uuid.UUID,
    member: Member,
) -> tuple[UserExternalIdentity | None, AzoaMemberPreference | None]:
    """Return `(active_azoa_identity, active_member_pref)` for a member; either may be None."""
    ident = await session.scalar(
        select(UserExternalIdentity).where(
            UserExternalIdentity.user_id == member.user_id,
            UserExternalIdentity.provider == AZOA_PROVIDER,
            UserExternalIdentity.revoked_at.is_(None),
        )
    )
    pref = await session.scalar(
        select(AzoaMemberPreference).where(
            AzoaMemberPreference.ecosystem_id == ecosystem_id,
            AzoaMemberPreference.member_id == member.id,
            AzoaMemberPreference.enforcement_opt_in_at.is_not(None),
            AzoaMemberPreference.revoked_at.is_(None),
        )
    )
    return ident, pref


async def _latest_decision_record_id(session, agreement: Agreement) -> str | None:
    """Best-effort lookup of the latest DecisionRecord record_id associated with an Agreement."""
    proposal_id = await session.scalar(
        select(Proposal.id)
        .where(Proposal.registered_agreement_id == agreement.id)
        .order_by(Proposal.created_at.desc())
        .limit(1)
    )
    if proposal_id is not None:
        dr_id = await session.scalar(
            select(DecisionRecord.record_id)
            .where(DecisionRecord.source_proposal_id == proposal_id)
            .order_by(DecisionRecord.created_at.desc())
            .limit(1)
        )
        if dr_id:
            return str(dr_id)
    dr_id = await session.scalar(
        select(DecisionRecord.record_id)
        .where(DecisionRecord.source_agreement_id == agreement.id)
        .order_by(DecisionRecord.created_at.desc())
        .limit(1)
    )
    return str(dr_id) if dr_id else None


async def _enqueue_outbox_idempotent(
    session,
    *,
    ecosystem_id: uuid.UUID,
    binding_id: uuid.UUID | None,
    member_id: uuid.UUID | None,
    idempotency_key: str,
    operation: str,
    payload_json: dict[str, Any],
    state: str,
) -> AzoaEnforcementOutbox:
    existing = await session.scalar(
        select(AzoaEnforcementOutbox).where(
            AzoaEnforcementOutbox.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        return existing

    row = AzoaEnforcementOutbox(
        id=uuid.uuid4(),
        ecosystem_id=ecosystem_id,
        binding_id=binding_id,
        member_id=member_id,
        idempotency_key=idempotency_key,
        operation=operation,
        payload_json=payload_json,
        state=state,
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
        return row
    except IntegrityError:
        existing = await session.scalar(
            select(AzoaEnforcementOutbox).where(
                AzoaEnforcementOutbox.idempotency_key == idempotency_key
            )
        )
        return existing


async def _enqueue_binding_for_member(
    session,
    *,
    eco_config: AzoaEcosystemConfig,
    agreement: Agreement,
    binding: AzoaAgreementBinding,
    member: Member,
    decision_record_id: str | None = None,
) -> AzoaEnforcementOutbox:
    ident, pref = await _resolve_member_azoa_link(session, agreement.ecosystem_id, member)
    needs_stepup = bool(binding.require_stepup or eco_config.require_steward_stepup)

    if ident is None or pref is None:
        state = "skipped_unlinked"
    elif needs_stepup:
        state = "awaiting_stepup"
    else:
        state = "pending"

    idem_key = make_idempotency_key(
        agreement.ecosystem_id,
        agreement.id,
        agreement.version,
        binding.id,
        f"member:{member.id}",
    )
    payload = {
        "ecosystem_id": str(agreement.ecosystem_id),
        "agreement_id": str(agreement.id),
        "agreement_version": agreement.version,
        "version_fingerprint": agreement.version_fingerprint,
        "decision_record_id": decision_record_id,
        "binding_id": str(binding.id),
        "binding_type": binding.binding_type,
        "config": dict(binding.config_json or {}),
        "member_id": str(member.id),
        "user_id": str(member.user_id),
        "azoa_tenant_id": eco_config.azoa_tenant_id,
        "azoa_subject": ident.subject if ident is not None else None,
        "azoa_id": ident.correlation_id if ident is not None else None,
    }
    return await _enqueue_outbox_idempotent(
        session,
        ecosystem_id=agreement.ecosystem_id,
        binding_id=binding.id,
        member_id=member.id,
        idempotency_key=idem_key,
        operation=binding.binding_type,
        payload_json=payload,
        state=state,
    )


async def _enqueue_agreement_level_binding(
    session,
    *,
    eco_config: AzoaEcosystemConfig,
    agreement: Agreement,
    binding: AzoaAgreementBinding,
    subject_key: str = "agreement",
    decision_record_id: str | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> AzoaEnforcementOutbox:
    needs_stepup = bool(binding.require_stepup or eco_config.require_steward_stepup)
    state = "awaiting_stepup" if needs_stepup else "pending"
    idem_key = make_idempotency_key(
        agreement.ecosystem_id,
        agreement.id,
        agreement.version,
        binding.id,
        subject_key,
    )
    payload = {
        "ecosystem_id": str(agreement.ecosystem_id),
        "agreement_id": str(agreement.id),
        "agreement_version": agreement.version,
        "version_fingerprint": agreement.version_fingerprint,
        "decision_record_id": decision_record_id,
        "binding_id": str(binding.id),
        "binding_type": binding.binding_type,
        "config": dict(binding.config_json or {}),
        "azoa_tenant_id": eco_config.azoa_tenant_id,
    }
    if extra_payload:
        payload.update(extra_payload)
    return await _enqueue_outbox_idempotent(
        session,
        ecosystem_id=agreement.ecosystem_id,
        binding_id=binding.id,
        member_id=None,
        idempotency_key=idem_key,
        operation=binding.binding_type,
        payload_json=payload,
        state=state,
    )


async def _enqueue_bindings_for_agreement(
    session,
    agreement: Agreement,
    *,
    single_member: Member | None = None,
    decision_record_id: str | None = None,
) -> list[AzoaEnforcementOutbox]:
    eco_config = await _get_enabled_ecosystem_config(session, agreement.ecosystem_id)
    if eco_config is None:
        return []

    bindings = list(
        (
            await session.scalars(
                select(AzoaAgreementBinding).where(
                    AzoaAgreementBinding.ecosystem_id == agreement.ecosystem_id,
                    AzoaAgreementBinding.agreement_id == agreement.id,
                    AzoaAgreementBinding.is_active.is_(True),
                )
            )
        ).all()
    )
    if not bindings:
        return []

    dr_id = decision_record_id or await _latest_decision_record_id(session, agreement)
    created: list[AzoaEnforcementOutbox] = []

    if single_member is not None:
        for binding in bindings:
            if binding.binding_type in MEMBER_SCOPED_BINDING_TYPES:
                created.append(
                    await _enqueue_binding_for_member(
                        session,
                        eco_config=eco_config,
                        agreement=agreement,
                        binding=binding,
                        member=single_member,
                        decision_record_id=dr_id,
                    )
                )
        return created

    # Agreement-level activation/registration: dispatch agreement-level bindings + consented members
    consented_member_ids = list(
        (
            await session.scalars(
                select(AgreementMemberConsent.member_id).where(
                    AgreementMemberConsent.agreement_id == agreement.id,
                    AgreementMemberConsent.agreement_version == agreement.version,
                    AgreementMemberConsent.withdrawn_at.is_(None),
                )
            )
        ).all()
    )
    consented_members: list[Member] = []
    if consented_member_ids:
        consented_members = list(
            (
                await session.scalars(
                    select(Member).where(Member.id.in_(consented_member_ids))
                )
            ).all()
        )

    for binding in bindings:
        if binding.binding_type == "workflow_signal":
            continue
        if binding.binding_type == "workflow_trigger":
            created.append(
                await _enqueue_agreement_level_binding(
                    session,
                    eco_config=eco_config,
                    agreement=agreement,
                    binding=binding,
                    subject_key="agreement",
                    decision_record_id=dr_id,
                )
            )
        elif binding.binding_type in MEMBER_SCOPED_BINDING_TYPES:
            if consented_members:
                for member in consented_members:
                    created.append(
                        await _enqueue_binding_for_member(
                            session,
                            eco_config=eco_config,
                            agreement=agreement,
                            binding=binding,
                            member=member,
                            decision_record_id=dr_id,
                        )
                    )
            elif binding.binding_type in {"escrow_hold", "reserve_allocation"}:
                created.append(
                    await _enqueue_agreement_level_binding(
                        session,
                        eco_config=eco_config,
                        agreement=agreement,
                        binding=binding,
                        subject_key="agreement",
                        decision_record_id=dr_id,
                    )
                )

    return created


async def _enqueue_revocations(
    session,
    *,
    ecosystem_id: uuid.UUID,
    reason: str,
    member_id: uuid.UUID | None = None,
    agreement_id: uuid.UUID | None = None,
    revoke_tenant_consent: bool = False,
) -> list[AzoaEnforcementOutbox]:
    eco_config = await _get_enabled_ecosystem_config(session, ecosystem_id)
    if eco_config is None:
        return []

    stmt = select(AzoaActiveEffect).where(
        AzoaActiveEffect.ecosystem_id == ecosystem_id,
        AzoaActiveEffect.revoked_at.is_(None),
    )
    if member_id is not None:
        stmt = stmt.where(AzoaActiveEffect.member_id == member_id)
    if agreement_id is not None:
        stmt = stmt.where(AzoaActiveEffect.agreement_id == agreement_id)

    effects = list((await session.scalars(stmt)).all())
    enqueued: list[AzoaEnforcementOutbox] = []

    for effect in effects:
        binding = await session.get(AzoaAgreementBinding, effect.binding_id) if effect.binding_id else None
        revoke_triggers = (binding.revoke_on if binding is not None else None) or []
        if revoke_triggers and reason not in revoke_triggers:
            continue

        azoa_subject = None
        if effect.member_id is not None:
            member = await session.get(Member, effect.member_id)
            if member is not None:
                ident = await session.scalar(
                    select(UserExternalIdentity).where(
                        UserExternalIdentity.user_id == member.user_id,
                        UserExternalIdentity.provider == AZOA_PROVIDER,
                    ).order_by(UserExternalIdentity.linked_at.desc())
                )
                if ident is not None:
                    azoa_subject = ident.subject

        idem_key = make_idempotency_key(
            ecosystem_id,
            effect.agreement_id or "none",
            effect.agreement_version or "0",
            effect.binding_id or "none",
            f"revoke:{effect.id}:{reason}",
        )
        enqueued.append(
            await _enqueue_outbox_idempotent(
                session,
                ecosystem_id=ecosystem_id,
                binding_id=effect.binding_id,
                member_id=effect.member_id,
                idempotency_key=idem_key,
                operation="revoke_effect",
                payload_json={
                    "ecosystem_id": str(ecosystem_id),
                    "effect_id": str(effect.id),
                    "effect_kind": effect.effect_kind,
                    "external_resource_id": effect.external_resource_id,
                    "agreement_id": str(effect.agreement_id) if effect.agreement_id else None,
                    "member_id": str(effect.member_id) if effect.member_id else None,
                    "azoa_subject": azoa_subject,
                    "azoa_tenant_id": eco_config.azoa_tenant_id,
                    "config": dict(binding.config_json or {}) if binding is not None else {},
                    "reason": reason,
                },
                state="pending",
            )
        )

    if revoke_tenant_consent and member_id is not None:
        member = await session.get(Member, member_id)
        if member is not None:
            ident = await session.scalar(
                select(UserExternalIdentity).where(
                    UserExternalIdentity.user_id == member.user_id,
                    UserExternalIdentity.provider == AZOA_PROVIDER,
                    UserExternalIdentity.revoked_at.is_(None),
                )
            )
            if ident is not None:
                idem_key = make_idempotency_key(
                    ecosystem_id,
                    "tenant",
                    "1",
                    "consent",
                    f"revoke_tenant_consent:{member.id}:{reason}",
                )
                enqueued.append(
                    await _enqueue_outbox_idempotent(
                        session,
                        ecosystem_id=ecosystem_id,
                        binding_id=None,
                        member_id=member.id,
                        idempotency_key=idem_key,
                        operation="revoke_tenant_consent",
                        payload_json={
                            "ecosystem_id": str(ecosystem_id),
                            "member_id": str(member.id),
                            "azoa_subject": ident.subject,
                            "azoa_id": ident.correlation_id,
                            "azoa_tenant_id": eco_config.azoa_tenant_id,
                            "reason": reason,
                        },
                        state="pending",
                    )
                )

    return enqueued


async def replay_pending_for_member(
    session,
    *,
    ecosystem_id: uuid.UUID,
    member: Member,
) -> list[AzoaEnforcementOutbox]:
    """Replay all `skipped_unlinked` outbox rows for a member who has now linked AZOA and opted in."""
    eco_config = await _get_enabled_ecosystem_config(session, ecosystem_id)
    if eco_config is None:
        return []

    ident, pref = await _resolve_member_azoa_link(session, ecosystem_id, member)
    if ident is None or pref is None:
        return []

    rows = list(
        (
            await session.scalars(
                select(AzoaEnforcementOutbox).where(
                    AzoaEnforcementOutbox.ecosystem_id == ecosystem_id,
                    AzoaEnforcementOutbox.member_id == member.id,
                    AzoaEnforcementOutbox.state == "skipped_unlinked",
                )
            )
        ).all()
    )
    replayed: list[AzoaEnforcementOutbox] = []
    for row in rows:
        binding = await session.get(AzoaAgreementBinding, row.binding_id) if row.binding_id else None
        needs_stepup = bool(
            (binding is not None and binding.require_stepup)
            or eco_config.require_steward_stepup
        )
        updated_payload = dict(row.payload_json or {})
        updated_payload["azoa_subject"] = ident.subject
        updated_payload["azoa_id"] = ident.correlation_id
        row.payload_json = updated_payload
        row.state = "awaiting_stepup" if needs_stepup else "pending"
        row.last_error = None
        replayed.append(row)

    await session.flush()
    return replayed


# ---------------------------------------------------------------------------
# In-Transaction Lifecycle Hooks
# ---------------------------------------------------------------------------

async def _handle_transition(session, transition: act_gates.Transition) -> None:
    """`act_gates.on_transition` listener writing transactional AZOA outbox rows."""
    if not is_azoa_enforcement_enabled(session):
        return
    record = transition.record

    if isinstance(record, Agreement):
        if transition.target == "active":
            await _enqueue_bindings_for_agreement(session, record)
        elif transition.target in {"sunset", "archived"}:
            await _enqueue_revocations(
                session,
                ecosystem_id=record.ecosystem_id,
                agreement_id=record.id,
                reason=transition.target,
            )
    elif isinstance(record, Proposal):
        if transition.target == "ratified":
            eco_config = await _get_enabled_ecosystem_config(session, record.ecosystem_id)
            if eco_config is None:
                return
            proposal_bindings = list(
                (
                    await session.scalars(
                        select(AzoaAgreementBinding).where(
                            AzoaAgreementBinding.ecosystem_id == record.ecosystem_id,
                            AzoaAgreementBinding.proposal_id == record.id,
                            AzoaAgreementBinding.agreement_id.is_(None),
                            AzoaAgreementBinding.is_active.is_(True),
                        )
                    )
                ).all()
            )
            if not proposal_bindings:
                return
            dr_id = await session.scalar(
                select(DecisionRecord.decision_id)
                .where(DecisionRecord.source_proposal_id == record.id)
                .order_by(DecisionRecord.created_at.desc())
                .limit(1)
            )
            for binding in proposal_bindings:
                needs_stepup = bool(binding.require_stepup or eco_config.require_steward_stepup)
                idem_key = make_idempotency_key(
                    record.ecosystem_id,
                    record.id,
                    record.version or "1.0",
                    binding.id,
                    "proposal_ratified",
                )
                await _enqueue_outbox_idempotent(
                    session,
                    ecosystem_id=record.ecosystem_id,
                    binding_id=binding.id,
                    member_id=None,
                    idempotency_key=idem_key,
                    operation=binding.binding_type,
                    payload_json={
                        "ecosystem_id": str(record.ecosystem_id),
                        "proposal_id": str(record.id),
                        "decision_record_id": str(dr_id) if dr_id else None,
                        "binding_id": str(binding.id),
                        "binding_type": binding.binding_type,
                        "config": dict(binding.config_json or {}),
                        "azoa_tenant_id": eco_config.azoa_tenant_id,
                    },
                    state="awaiting_stepup" if needs_stepup else "pending",
                )


async def _handle_domain_occurrence(session, occurrence: DomainOccurrence) -> None:
    """`engagement_events.on_domain_occurrence` listener for consent, lifecycle, test, and review events."""
    if not is_azoa_enforcement_enabled(session):
        return

    kind = occurrence.kind
    action = occurrence.action
    eco_id = occurrence.ecosystem_id

    # 1. Agreement registered/amended -> bind proposal-level bindings if present & enqueue active agreement bindings
    if kind == "agreement" and action in {"registered", "amended"} and isinstance(occurrence.source, Agreement):
        agreement = occurrence.source
        linked_proposals = list(
            (
                await session.scalars(
                    select(Proposal.id).where(Proposal.registered_agreement_id == agreement.id)
                )
            ).all()
        )
        if linked_proposals:
            proposal_bindings = list(
                (
                    await session.scalars(
                        select(AzoaAgreementBinding).where(
                            AzoaAgreementBinding.proposal_id.in_(linked_proposals),
                            AzoaAgreementBinding.agreement_id.is_(None),
                        )
                    )
                ).all()
            )
            for pb in proposal_bindings:
                pb.agreement_id = agreement.id
            await session.flush()
        if agreement.status == "active":
            await _enqueue_bindings_for_agreement(session, agreement)
        return

    # 2. Member attested agreement consent
    if kind == "agreement_consent" and action == "consented":
        meta = occurrence.metadata or {}
        agr_id_raw = meta.get("agreement_id") or getattr(occurrence.source, "agreement_id", None)
        member_id = occurrence.member_id or getattr(occurrence.source, "member_id", None)
        if not agr_id_raw or not member_id:
            return
        agreement = await session.get(Agreement, uuid.UUID(str(agr_id_raw)))
        member = await session.get(Member, member_id)
        if agreement is None or member is None:
            return
        if agreement.status == "active":
            await _enqueue_bindings_for_agreement(session, agreement, single_member=member)
        return

    # 3. Member withdrew agreement consent -> automatic revocation of active effects on that agreement
    if kind == "agreement_consent" and action == "withdrawn":
        meta = occurrence.metadata or {}
        agr_id_raw = meta.get("agreement_id") or getattr(occurrence.source, "agreement_id", None)
        member_id = occurrence.member_id or getattr(occurrence.source, "member_id", None)
        if not eco_id or not member_id:
            return
        await _enqueue_revocations(
            session,
            ecosystem_id=eco_id,
            member_id=member_id,
            agreement_id=uuid.UUID(str(agr_id_raw)) if agr_id_raw else None,
            reason="consent_withdrawn",
        )
        return

    # 4. Member suspended / exited / standing cleared -> automatic revocation + tenant consent revocation on exit
    if kind == "member_lifecycle":
        member_id = occurrence.member_id
        if not eco_id or not member_id:
            return
        if action == "status_transition":
            to_status = (occurrence.metadata or {}).get("to_status")
            if to_status == "suspended":
                await _enqueue_revocations(
                    session,
                    ecosystem_id=eco_id,
                    member_id=member_id,
                    reason="suspended",
                )
            elif to_status in {"exited", "inactive"}:
                await _enqueue_revocations(
                    session,
                    ecosystem_id=eco_id,
                    member_id=member_id,
                    reason="end_membership",
                    revoke_tenant_consent=(to_status == "exited"),
                )
        elif action == "standing_cleared":
            await _enqueue_revocations(
                session,
                ecosystem_id=eco_id,
                member_id=member_id,
                reason="end_membership",
                revoke_tenant_consent=True,
            )
        return

    # 5. TestReport(outcome="passed") -> workflow_signal
    if (
        (kind == "test_report" and action == "passed")
        or (isinstance(occurrence.source, TestReport) and occurrence.source.outcome == "passed")
    ):
        report = occurrence.source
        proposal_id = getattr(report, "proposal_id", None)
        if proposal_id is None:
            return
        proposal = await session.get(Proposal, proposal_id)
        if proposal is None:
            return
        eco_config = await _get_enabled_ecosystem_config(session, proposal.ecosystem_id)
        if eco_config is None:
            return
        agreement = (
            await session.get(Agreement, proposal.registered_agreement_id)
            if proposal.registered_agreement_id
            else None
        )
        stmt = select(AzoaAgreementBinding).where(
            AzoaAgreementBinding.ecosystem_id == proposal.ecosystem_id,
            AzoaAgreementBinding.binding_type == "workflow_signal",
            AzoaAgreementBinding.is_active.is_(True),
        )
        if agreement is not None:
            stmt = stmt.where(
                (AzoaAgreementBinding.agreement_id == agreement.id)
                | (AzoaAgreementBinding.proposal_id == proposal.id)
            )
        else:
            stmt = stmt.where(AzoaAgreementBinding.proposal_id == proposal.id)
        signal_bindings = list((await session.scalars(stmt)).all())
        for binding in signal_bindings:
            idem_key = make_idempotency_key(
                proposal.ecosystem_id,
                agreement.id if agreement else proposal.id,
                agreement.version if agreement else (proposal.version or "1.0"),
                binding.id,
                f"test_passed:{report.id}",
            )
            await _enqueue_outbox_idempotent(
                session,
                ecosystem_id=proposal.ecosystem_id,
                binding_id=binding.id,
                member_id=getattr(report, "reporter_member_id", None),
                idempotency_key=idem_key,
                operation="workflow_signal",
                payload_json={
                    "ecosystem_id": str(proposal.ecosystem_id),
                    "proposal_id": str(proposal.id),
                    "agreement_id": str(agreement.id) if agreement else None,
                    "test_report_id": str(report.id),
                    "signal_name": (binding.config_json or {}).get("signal_name", "test_passed"),
                    "config": dict(binding.config_json or {}),
                    "azoa_tenant_id": eco_config.azoa_tenant_id,
                },
                state="awaiting_stepup" if (binding.require_stepup or eco_config.require_steward_stepup) else "pending",
            )
        return

    # 6. AgreementReviewRecord / ReviewRecord(outcome="renewed") -> workflow_signal
    if (
        (kind in {"agreement_review", "review_record"} and action == "renewed")
        or (isinstance(occurrence.source, ReviewRecord) and occurrence.source.outcome == "renewed")
    ):
        review = occurrence.source
        agreement_id = getattr(review, "agreement_id", None)
        if agreement_id is None:
            return
        agreement = await session.get(Agreement, agreement_id)
        if agreement is None:
            return
        eco_config = await _get_enabled_ecosystem_config(session, agreement.ecosystem_id)
        if eco_config is None:
            return
        signal_bindings = list(
            (
                await session.scalars(
                    select(AzoaAgreementBinding).where(
                        AzoaAgreementBinding.ecosystem_id == agreement.ecosystem_id,
                        AzoaAgreementBinding.agreement_id == agreement.id,
                        AzoaAgreementBinding.binding_type == "workflow_signal",
                        AzoaAgreementBinding.is_active.is_(True),
                    )
                )
            ).all()
        )
        for binding in signal_bindings:
            await _enqueue_agreement_level_binding(
                session,
                eco_config=eco_config,
                agreement=agreement,
                binding=binding,
                subject_key=f"review_renewed:{review.id}",
                extra_payload={
                    "review_record_id": str(review.id),
                    "signal_name": (binding.config_json or {}).get("signal_name", "agreement_renewed"),
                },
            )


def register_azoa_hooks() -> None:
    """Register in-transaction AZOA enforcement hooks on `act_gates` and `engagement_events`."""
    global _HOOKS_REGISTERED
    if _HOOKS_REGISTERED:
        return
    if _handle_transition not in act_gates._TRANSITION_LISTENERS:
        act_gates.on_transition(_handle_transition)
    on_domain_occurrence(_handle_domain_occurrence)
    _HOOKS_REGISTERED = True


def unregister_azoa_hooks() -> None:
    """Unregister AZOA hooks (primarily for test isolation)."""
    global _HOOKS_REGISTERED
    while _handle_transition in act_gates._TRANSITION_LISTENERS:
        act_gates._TRANSITION_LISTENERS.remove(_handle_transition)
    remove_domain_occurrence_listener(_handle_domain_occurrence)
    _HOOKS_REGISTERED = False
