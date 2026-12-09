"""Unified, idempotent Waves 1-4 schema foundation.

Revision ID: d2e4f6a8b0c1
Revises: a1b2c3d4e5f6
Create Date: 2026-12-07 18:00:00.000000

Pre-bakes all additive columns and new tables across Waves 1-4:
- Wave 1: Bridge Rooms integration (ecosystem_bridge_links, member_bridge_links,
  bridge_draft_confirmations, bridge_notice_outbox, bridge_onboarding_handoffs) +
  Proposal room quarantine columns + Agreement companion notes & lock +
  AgreementMemberConsent Yes / Let's Talk stance.
- Wave 2: Progressive device identity (device_guest_journeys, user_device_keys,
  user_external_identities, external_ticket_nonces) + RFC 7282 Rough Consensus
  (proposal_alternatives, proposal_templates, proposal_temperature_polls,
  ConsentObjectionAddressed.accommodation_status, DecisionDissentRecord.unheard_power_flag,
  Proposal rough_consensus_* columns).
- Wave 3: Opt-in AZOA agreement enforcement (azoa_ecosystem_configs,
  azoa_member_preferences, azoa_agreement_bindings, azoa_enforcement_outbox,
  azoa_active_effects).
- Wave 4: Generalized Circle Charters & Pool (circle_charters,
  circle_charter_members, circle_charter_solution_marks, circle_charter_petitions)
  + Canon Pack metadata columns.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from neos_agent.db.models._base import GUID


revision = "d2e4f6a8b0c1"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def _col_names(inspector, table_name: str) -> set[str]:
    return {col["name"] for col in inspector.get_columns(table_name)}


def _idx_names(inspector, table_name: str) -> set[str]:
    names = {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}
    names.update(uc["name"] for uc in inspector.get_unique_constraints(table_name) if uc.get("name"))
    return names


def _add_columns_if_missing(bind, table_name: str, columns: list[sa.Column]) -> None:
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return
    existing = _col_names(inspector, table_name)
    for col in columns:
        if col.name not in existing:
            op.add_column(table_name, col)


def _drop_columns_if_present(bind, table_name: str, column_names: list[str]) -> None:
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return
    existing = _col_names(inspector, table_name)
    for name in column_names:
        if name in existing:
            op.drop_column(table_name, name)


def _ensure_index(bind, name: str, table_name: str, columns: list[str], *, unique: bool = False) -> None:
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return
    if name not in _idx_names(inspector, table_name):
        op.create_index(name, table_name, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    # ------------------------------------------------------------------
    # 1. Additive columns on existing core tables
    # ------------------------------------------------------------------
    _add_columns_if_missing(
        bind,
        "proposals",
        [
            sa.Column("from_room", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("room_ref", sa.String(200), nullable=True),
            sa.Column("room_thread_id", sa.String(200), nullable=True),
            sa.Column("room_file_version_id", sa.String(200), nullable=True),
            sa.Column("room_about", sa.String(255), nullable=True),
            sa.Column("room_idempotency_key", sa.String(255), nullable=True),
            sa.Column("room_accepted_at", sa.DateTime(), nullable=True),
            sa.Column("template_id", GUID(), nullable=True),
            sa.Column("template_answers", sa.JSON(), nullable=True),
            sa.Column("rough_consensus_called_at", sa.DateTime(), nullable=True),
            sa.Column("rough_consensus_caller_id", GUID(), nullable=True),
            sa.Column("rough_consensus_rationale", sa.Text(), nullable=True),
            sa.Column("rough_consensus_confirm_ends_at", sa.DateTime(), nullable=True),
        ],
    )
    _ensure_index(
        bind,
        "uq_proposals_eco_room_idempotency",
        "proposals",
        ["ecosystem_id", "room_idempotency_key"],
        unique=True,
    )
    if bind.dialect.name == "postgresql" and "proposals" in tables:
        fk_names = {fk.get("name") for fk in sa.inspect(bind).get_foreign_keys("proposals")}
        if "fk_proposals_rough_consensus_caller_id" not in fk_names:
            op.create_foreign_key(
                "fk_proposals_rough_consensus_caller_id",
                "proposals",
                "members",
                ["rough_consensus_caller_id"],
                ["id"],
                ondelete="SET NULL",
            )

    _add_columns_if_missing(
        bind,
        "agreements",
        [
            sa.Column("plain_summary", sa.Text(), nullable=True),
            sa.Column("canon_pack_slug", sa.String(120), nullable=True),
            sa.Column("removal_log", sa.JSON(), nullable=True),
        ],
    )

    _add_columns_if_missing(
        bind,
        "ecosystems",
        [
            sa.Column("lock_direct_agreement_edits", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("canon_pack_slug", sa.String(120), nullable=True),
        ],
    )

    _add_columns_if_missing(
        bind,
        "agreement_member_consents",
        [
            sa.Column("consent_stance", sa.String(32), nullable=False, server_default="yes"),
            sa.Column("talk_note", sa.Text(), nullable=True),
            sa.Column("talk_resolved_at", sa.DateTime(), nullable=True),
        ],
    )

    _add_columns_if_missing(
        bind,
        "consent_objections_addressed",
        [
            sa.Column("accommodation_status", sa.String(64), nullable=True),
        ],
    )

    _add_columns_if_missing(
        bind,
        "decision_dissent_records",
        [
            sa.Column("unheard_power_flag", sa.Boolean(), nullable=False, server_default=sa.false()),
        ],
    )

    # ------------------------------------------------------------------
    # 2. Bridge Rooms integration tables (db/models/bridge.py)
    # ------------------------------------------------------------------
    if "ecosystem_bridge_links" not in tables:
        op.create_table(
            "ecosystem_bridge_links",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("bridge_api_url", sa.String(500), nullable=False),
            sa.Column("inbound_token_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("outbound_signing_secret", sa.Text(), nullable=False),
            sa.Column("notice_url", sa.String(500), nullable=True),
            sa.Column("key_custody_mode", sa.String(32), nullable=False, server_default="direct_only"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_by_member_id", GUID(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_ecosystem_bridge_links_ecosystem_id", "ecosystem_bridge_links", ["ecosystem_id"])

    if "member_bridge_links" not in tables:
        op.create_table(
            "member_bridge_links",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("room_actor_ref", sa.String(100), nullable=True, unique=True),
            sa.Column("pair_code_hash", sa.String(64), nullable=True),
            sa.Column("pair_code_expires_at", sa.DateTime(), nullable=True),
            sa.Column("allow_room_drafts_at", sa.DateTime(), nullable=True),
            sa.Column("bridge_room_id", sa.String(200), nullable=True),
            sa.Column("encrypted_bridge_key", sa.Text(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_member_bridge_links_eco_member", "member_bridge_links", ["ecosystem_id", "member_id"])
    _ensure_index(bind, "ix_member_bridge_links_user_id", "member_bridge_links", ["user_id"])

    if "bridge_draft_confirmations" not in tables:
        op.create_table(
            "bridge_draft_confirmations",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("auth_session_id", GUID(), sa.ForeignKey("auth_sessions.id"), nullable=True),
            sa.Column("room_id", sa.String(200), nullable=False),
            sa.Column("thread_id", sa.String(200), nullable=True),
            sa.Column("title", sa.String(500), nullable=True),
            sa.Column("action_kind", sa.String(32), nullable=False),
            sa.Column("payload_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("draft_sha256", sa.String(64), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("approved_at", sa.DateTime(), nullable=True),
            sa.Column("executed_at", sa.DateTime(), nullable=True),
            sa.Column("bridge_response_ref", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_bridge_draft_confirmations_user_status", "bridge_draft_confirmations", ["user_id", "status"])
    _ensure_index(bind, "ix_bridge_draft_confirmations_eco_id", "bridge_draft_confirmations", ["ecosystem_id"])

    if "bridge_notice_outbox" not in tables:
        op.create_table(
            "bridge_notice_outbox",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("bridge_link_id", GUID(), sa.ForeignKey("ecosystem_bridge_links.id"), nullable=False),
            sa.Column("event_key", sa.String(255), nullable=False, unique=True),
            sa.Column("payload", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("state", sa.String(32), nullable=False, server_default="pending"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("due_at", sa.DateTime(), nullable=False),
            sa.Column("last_error", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_bridge_notice_outbox_state_due", "bridge_notice_outbox", ["state", "due_at"])
    _ensure_index(bind, "ix_bridge_notice_outbox_eco_id", "bridge_notice_outbox", ["ecosystem_id"])

    if "bridge_onboarding_handoffs" not in tables:
        op.create_table(
            "bridge_onboarding_handoffs",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("room_id", sa.String(200), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("bound_pubkey_thumbprint", sa.String(128), nullable=True),
            sa.Column("pin_hash", sa.String(64), nullable=True),
            sa.Column("expected_did", sa.String(500), nullable=True),
            sa.Column("recommended_domain_id", GUID(), sa.ForeignKey("domains.id"), nullable=True),
            sa.Column("recommended_team_id", GUID(), nullable=True),
            sa.Column("starter_draft_payload", sa.JSON(), nullable=True),
            sa.Column("human_only", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("claimed_by_user_id", GUID(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_bridge_onboarding_handoffs_eco_id", "bridge_onboarding_handoffs", ["ecosystem_id"])

    # ------------------------------------------------------------------
    # 3. Progressive device identity tables (db/models/device_identity.py)
    # ------------------------------------------------------------------
    if "device_guest_journeys" not in tables:
        op.create_table(
            "device_guest_journeys",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("pubkey_did", sa.String(500), nullable=False, unique=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=True),
            sa.Column("micro_actions", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("claimed_by_user_id", GUID(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_device_guest_journeys_pubkey_did", "device_guest_journeys", ["pubkey_did"], unique=True)
    _ensure_index(bind, "ix_device_guest_journeys_eco_id", "device_guest_journeys", ["ecosystem_id"])

    if "user_device_keys" not in tables:
        op.create_table(
            "user_device_keys",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("key_did", sa.String(500), nullable=False, unique=True),
            sa.Column("key_alg", sa.String(32), nullable=False),
            sa.Column("label", sa.String(120), nullable=False, server_default="Primary device"),
            sa.Column("is_non_extractable", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("prev_key_digest", sa.String(128), nullable=True),
            sa.Column("linkage_signature", sa.Text(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_user_device_keys_user_id", "user_device_keys", ["user_id"])
    _ensure_index(bind, "ix_user_device_keys_key_did", "user_device_keys", ["key_did"], unique=True)

    if "user_external_identities" not in tables:
        op.create_table(
            "user_external_identities",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("provider", sa.String(64), nullable=False),
            sa.Column("issuer", sa.String(500), nullable=False),
            sa.Column("subject", sa.String(255), nullable=False),
            sa.Column("correlation_id", sa.String(120), nullable=True),
            sa.Column("verified_email", sa.String(255), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=True),
            sa.Column("linked_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("provider", "issuer", "subject", name="uq_user_ext_identity_iss_sub"),
        )
    _ensure_index(bind, "ix_user_external_identities_user_id", "user_external_identities", ["user_id"])
    _ensure_index(bind, "ix_user_external_identities_correlation_id", "user_external_identities", ["correlation_id"])

    if "external_ticket_nonces" not in tables:
        op.create_table(
            "external_ticket_nonces",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("provider", sa.String(64), nullable=False),
            sa.Column("nonce", sa.String(255), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("provider", "nonce", name="uq_ext_ticket_nonce"),
        )
    _ensure_index(bind, "ix_external_ticket_nonces_expires_at", "external_ticket_nonces", ["expires_at"])

    # ------------------------------------------------------------------
    # 4. Rough Consensus & Counter-Proposal tables (db/models/rough_consensus.py)
    # ------------------------------------------------------------------
    if "proposal_alternatives" not in tables:
        op.create_table(
            "proposal_alternatives",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("proposal_id", GUID(), sa.ForeignKey("proposals.id"), nullable=False),
            sa.Column("author_member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("title", sa.String(500), nullable=False),
            sa.Column("proposed_change", sa.Text(), nullable=False),
            sa.Column("rationale", sa.Text(), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="open"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_proposal_alternatives_eco_proposal", "proposal_alternatives", ["ecosystem_id", "proposal_id"])

    if "proposal_templates" not in tables:
        op.create_table(
            "proposal_templates",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("slug", sa.String(120), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("proposal_type", sa.String(64), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("fields", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("ecosystem_id", "slug", name="uq_proposal_template_eco_slug"),
        )
    _ensure_index(bind, "ix_proposal_templates_eco_active", "proposal_templates", ["ecosystem_id", "is_active"])

    if "proposal_temperature_polls" not in tables:
        op.create_table(
            "proposal_temperature_polls",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("proposal_id", GUID(), sa.ForeignKey("proposals.id"), nullable=False),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("signal", sa.String(32), nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("proposal_id", "member_id", name="uq_temp_poll_proposal_member"),
        )
    _ensure_index(bind, "ix_proposal_temperature_polls_eco_proposal", "proposal_temperature_polls", ["ecosystem_id", "proposal_id"])

    # ------------------------------------------------------------------
    # 5. Opt-in AZOA enforcement tables (db/models/azoa_integration.py)
    # ------------------------------------------------------------------
    if "azoa_ecosystem_configs" not in tables:
        op.create_table(
            "azoa_ecosystem_configs",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False, unique=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("azoa_base_url", sa.String(500), nullable=False),
            sa.Column("azoa_tenant_id", sa.String(120), nullable=True),
            sa.Column("azoa_api_key", sa.Text(), nullable=True),
            sa.Column("azoa_oidc_client_id", sa.String(200), nullable=True),
            sa.Column("require_steward_stepup", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )

    if "azoa_member_preferences" not in tables:
        op.create_table(
            "azoa_member_preferences",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("enforcement_opt_in_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("ecosystem_id", "member_id", name="uq_azoa_member_pref"),
        )
    _ensure_index(bind, "ix_azoa_member_preferences_user_id", "azoa_member_preferences", ["user_id"])

    if "azoa_agreement_bindings" not in tables:
        op.create_table(
            "azoa_agreement_bindings",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("proposal_id", GUID(), sa.ForeignKey("proposals.id"), nullable=True),
            sa.Column("agreement_id", GUID(), sa.ForeignKey("agreements.id"), nullable=True),
            sa.Column("min_version", sa.String(32), nullable=False, server_default="1.0"),
            sa.Column("binding_type", sa.String(64), nullable=False),
            sa.Column("config_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("revoke_on", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("require_stepup", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_azoa_agreement_bindings_eco_agreement", "azoa_agreement_bindings", ["ecosystem_id", "agreement_id"])

    if "azoa_enforcement_outbox" not in tables:
        op.create_table(
            "azoa_enforcement_outbox",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("binding_id", GUID(), sa.ForeignKey("azoa_agreement_bindings.id"), nullable=True),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("idempotency_key", sa.String(255), nullable=False, unique=True),
            sa.Column("operation", sa.String(64), nullable=False),
            sa.Column("payload_json", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("state", sa.String(32), nullable=False, server_default="pending"),
            sa.Column("stepup_envelope_json", sa.JSON(), nullable=True),
            sa.Column("azoa_receipt_json", sa.JSON(), nullable=True),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_azoa_enforcement_outbox_eco_state", "azoa_enforcement_outbox", ["ecosystem_id", "state"])

    if "azoa_active_effects" not in tables:
        op.create_table(
            "azoa_active_effects",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("agreement_id", GUID(), sa.ForeignKey("agreements.id"), nullable=True),
            sa.Column("agreement_version", sa.String(32), nullable=False),
            sa.Column("binding_id", GUID(), sa.ForeignKey("azoa_agreement_bindings.id"), nullable=True),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("effect_kind", sa.String(64), nullable=False),
            sa.Column("external_resource_id", sa.String(255), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_azoa_active_effects_eco_member", "azoa_active_effects", ["ecosystem_id", "member_id"])
    _ensure_index(bind, "ix_azoa_active_effects_agreement", "azoa_active_effects", ["agreement_id"])

    # ------------------------------------------------------------------
    # 6. Circle Charters & Pool tables (db/models/charter_pool.py)
    # ------------------------------------------------------------------
    if "circle_charters" not in tables:
        op.create_table(
            "circle_charters",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("domain_id", GUID(), sa.ForeignKey("domains.id"), nullable=True),
            sa.Column("author_member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="pool_draft"),
            sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("sections", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("required_badges", sa.JSON(), nullable=True),
            sa.Column("joining_note", sa.Text(), nullable=True),
            sa.Column("completeness", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("locked_at", sa.DateTime(), nullable=True),
            sa.Column("locked_by_member_id", GUID(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_circle_charters_eco_status", "circle_charters", ["ecosystem_id", "status"])

    if "circle_charter_members" not in tables:
        op.create_table(
            "circle_charter_members",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("charter_id", GUID(), sa.ForeignKey("circle_charters.id", ondelete="CASCADE"), nullable=False),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("role", sa.String(64), nullable=False, server_default="member"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("charter_id", "member_id", name="uq_charter_member"),
        )
    _ensure_index(bind, "ix_circle_charter_members_charter_id", "circle_charter_members", ["charter_id"])
    _ensure_index(bind, "ix_circle_charter_members_member_id", "circle_charter_members", ["member_id"])

    if "circle_charter_solution_marks" not in tables:
        op.create_table(
            "circle_charter_solution_marks",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("charter_id", GUID(), sa.ForeignKey("circle_charters.id", ondelete="CASCADE"), nullable=False),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("solution_key", sa.String(120), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("charter_id", "member_id", "solution_key", name="uq_charter_sol_mark"),
        )
    _ensure_index(bind, "ix_circle_charter_solution_marks_charter_id", "circle_charter_solution_marks", ["charter_id"])

    if "circle_charter_petitions" not in tables:
        op.create_table(
            "circle_charter_petitions",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("target_charter_id", GUID(), sa.ForeignKey("circle_charters.id", ondelete="CASCADE"), nullable=False),
            sa.Column("petitioner_member_id", GUID(), sa.ForeignKey("members.id"), nullable=False),
            sa.Column("source_charter_id", GUID(), sa.ForeignKey("circle_charters.id"), nullable=True),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
            sa.Column("reviewed_by_member_id", GUID(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    _ensure_index(bind, "ix_circle_charter_petitions_eco_target", "circle_charter_petitions", ["ecosystem_id", "target_charter_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    for table_name in (
        "circle_charter_petitions",
        "circle_charter_solution_marks",
        "circle_charter_members",
        "circle_charters",
        "azoa_active_effects",
        "azoa_enforcement_outbox",
        "azoa_agreement_bindings",
        "azoa_member_preferences",
        "azoa_ecosystem_configs",
        "proposal_temperature_polls",
        "proposal_templates",
        "proposal_alternatives",
        "external_ticket_nonces",
        "user_external_identities",
        "user_device_keys",
        "device_guest_journeys",
        "bridge_onboarding_handoffs",
        "bridge_notice_outbox",
        "bridge_draft_confirmations",
        "member_bridge_links",
        "ecosystem_bridge_links",
    ):
        if table_name in tables:
            op.drop_table(table_name)

    inspector = sa.inspect(bind)
    if "proposals" in inspector.get_table_names():
        if bind.dialect.name == "postgresql":
            fk_names = {fk.get("name") for fk in inspector.get_foreign_keys("proposals")}
            if "fk_proposals_rough_consensus_caller_id" in fk_names:
                op.drop_constraint("fk_proposals_rough_consensus_caller_id", "proposals", type_="foreignkey")
        if "uq_proposals_eco_room_idempotency" in {idx["name"] for idx in inspector.get_indexes("proposals")}:
            op.drop_index("uq_proposals_eco_room_idempotency", table_name="proposals")

    _drop_columns_if_present(bind, "decision_dissent_records", ["unheard_power_flag"])
    _drop_columns_if_present(bind, "consent_objections_addressed", ["accommodation_status"])
    _drop_columns_if_present(bind, "agreement_member_consents", ["talk_resolved_at", "talk_note", "consent_stance"])
    _drop_columns_if_present(bind, "ecosystems", ["canon_pack_slug", "lock_direct_agreement_edits"])
    _drop_columns_if_present(bind, "agreements", ["removal_log", "canon_pack_slug", "plain_summary"])
    _drop_columns_if_present(
        bind,
        "proposals",
        [
            "rough_consensus_confirm_ends_at",
            "rough_consensus_rationale",
            "rough_consensus_caller_id",
            "rough_consensus_called_at",
            "template_answers",
            "template_id",
            "room_accepted_at",
            "room_idempotency_key",
            "room_about",
            "room_file_version_id",
            "room_thread_id",
            "room_ref",
            "from_room",
        ],
    )
