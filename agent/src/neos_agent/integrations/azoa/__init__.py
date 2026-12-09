"""Opt-in AZOA agreement enforcement adapter (zero core-table pollution)."""

from .api import azoa_api_bp
from .service import (
    APPROVAL_CONTEXT_V1,
    APPROVAL_CONTEXT_V2,
    compute_key_set_digest,
    digest_action_detail,
    make_idempotency_key,
    register_azoa_hooks,
    replay_pending_for_member,
    submit_stepup_approval,
    unregister_azoa_hooks,
    verify_stepup_envelope,
)
from .worker import drain_azoa_outbox

__all__ = [
    "APPROVAL_CONTEXT_V1",
    "APPROVAL_CONTEXT_V2",
    "azoa_api_bp",
    "compute_key_set_digest",
    "digest_action_detail",
    "drain_azoa_outbox",
    "make_idempotency_key",
    "register_azoa_hooks",
    "replay_pending_for_member",
    "submit_stepup_approval",
    "unregister_azoa_hooks",
    "verify_stepup_envelope",
]
