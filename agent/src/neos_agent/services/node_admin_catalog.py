"""Allowlisted support surfaces; see services/AGENTS.md, Node support."""
from __future__ import annotations

from dataclasses import dataclass
from sqlalchemy import Boolean, Date, DateTime, Float, Integer, JSON

from neos_agent.db.models import Base
import neos_agent.db.course_models  # noqa: F401


# Each entry declares the fields that technical support can correct.
WRITABLE = {
    "users": "username display_name disabled_at profile_picture headline bio location website social_links skills interests projects",
    "ecosystems": "name description status visibility logo_url location mission tagline sector ethos_type slug external_url image_url parent_ethos_id is_public is_active phase map_url map_type map_title external_links",
    "members": "ecosystem_id user_id member_id display_name current_status role profile onboarding_status skills_offered skills_needed interests privacy",
    "domains": "ecosystem_id domain_id name purpose status steward_id parent_domain_id current_steward version metric_definitions elements",
    "domain_elements": "domain_id element_name element_value",
    "domain_metrics": "domain_id metric target measurement_method",
    "proposals": "ecosystem_id type decision_type title affected_domain urgency proposed_change rationale advice_deadline consent_deadline test_duration governing_agreement_id amends_agreement_id act_policy status",
    "agreements": "ecosystem_id agreement_id title type status text affected_parties domain hierarchy_level parent_agreement_id review_date sunset_date ratification_date requires_explicit_consent prerequisite_scopes prerequisite_domain_ids alignment_points act_policy",
    "decision_records": "ecosystem_id record_id date holding ratio_decidendi obiter_dicta deliberation_summary source_skill source_layer artifact_type artifact_reference domain precedent_level status overruled_by superseded_by related_records review_date",
    "conflict_cases": "ecosystem_id case_id title status severity scope tier root_cause_category urgency safety_flag description facilitator_id domain triage_notes resolution_summary resolved_date",
    "repair_agreement_records": "conflict_case_id title status commitments responsible_party checkin_30_date checkin_60_date checkin_90_date completed_date",
    "emergency_states": "ecosystem_id state auto_revert_at half_open_entered_at recovery_entered_at closed_at post_review_status notes authority_days",
    "exit_records": "ecosystem_id member_id status exit_type declared_date target_completion_date coordinator_id commitment_inventory unwinding_status data_export_requested data_export_completed departure_notice re_entry_eligible completed_date notes",
    "governance_health_audits": "ecosystem_id audit_id status audit_date audit_period_start audit_period_end next_audit_date next_audit_due trigger_type",
    "shares_needs": "ecosystem_id author_member_id domain_id type title description category visibility tags status status_reason",
    "collaborations": "source_domain_id target_domain_id title description status engagement_tier terms linked_shares_needs required_agreement_ids review_date end_reason",
    "compliance_summaries": "ecosystem_id summary_id status period_start period_end summary findings recommendations",
    "courses": "title description sort_order ecosystem_id domain_id is_onboarding_required",
    "quizzes": "ecosystem_id course_id domain_id team_id title description mode survey_json time_limit passing_score allow_retakes visibility is_published is_entry_quiz",
    "quiz_assignments": "quiz_id member_id due_date status assigned_at",
    "quiz_progress": "quiz_id member_id current_question_index answers started_at",
    "user_tags": "member_id quiz_result_id tag_key tag_value tag_category data_type numeric_value",
    "user_badges": "member_id badge_key badge_name badge_description badge_category badge_icon strength source_tag_keys",
    "profile_tiles": "member_id submission_id type data layout_index is_visible",
    "journey_maps": "ecosystem_id slug title description sector_alignment role_types min_alignment_score content_sequence exit_package step_count is_default is_active",
    "user_journey_progress": "member_id ecosystem_id journey_map_id orientation_path current_step completed_steps status completed_at",
    "ethos_user_access": "member_id ecosystem_id role_in_ethos access_level",
    "badge_definitions": "ecosystem_id badge_key badge_name badge_description badge_category badge_icon strength is_active",
    "teams": "ecosystem_id name description is_active",
    "team_members": "team_id member_id role",
    "circle_memberships": "ecosystem_id domain_id member_id circle_id role status",
    "ctc_handoff": "member_id ready_for_neos_den",
    "app_settings": "key value",
    "conversations": "ecosystem_id type title",
    "conversation_participants": "conversation_id member_id role muted last_read_at",
    "messages": "deleted_at",
    "agent_sessions": "archived status ended_at",
    "member_onboarding": "member_id facilitator mentor_id checklist_items completion_percentage",
    "member_decisions": "state",
    "governance_events": "ecosystem_id domain_id title description event_type start_at end_at timezone location meeting_url visibility is_join_event join_stage linked_record_kind linked_record_id status",
    "event_rsvps": "event_id member_id status reminder_minutes",
    "event_alerts": "ecosystem_id source_kind source_id title remind_before_minutes channels fire_at status",
    "automation_rules": "ecosystem_id scope name description trigger_type trigger_config action_type action_config enabled",
    "proposal_alternatives": "ecosystem_id proposal_id title proposed_change rationale status",
    "proposal_templates": "ecosystem_id slug name proposal_type description fields is_active",
    "circle_charters": "ecosystem_id domain_id title status is_primary version sections required_badges joining_note completeness",
    "circle_charter_members": "charter_id member_id role",
    "circle_charter_petitions": "ecosystem_id target_charter_id source_charter_id message status",
    "meeting_sessions": "event_id ecosystem_id status transcript_enabled execution_mode ended_at",
    "projects": "ecosystem_id domain_id project_key name description status visibility lead_member_id swimlane_mode status_columns custom_field_defs start_at target_end_at",
    "project_iterations": "project_id ecosystem_id name goal status start_at end_at capacity_hours sort_order",
    "work_items": "project_id ecosystem_id item_type parent_id domain_id iteration_id title description acceptance_criteria status_key status_category priority sort_order assignee_member_id tags custom_fields start_at due_at completed_at story_points estimated_hours logged_hours remaining_hours archived_at",
    "work_item_links": "ecosystem_id source_item_id target_item_id link_type note",
    "project_governance_links": "ecosystem_id project_id work_item_id target_kind target_id relation_type note",
}
WRITABLE["ecosystems"] += " uaf_agreement_id lock_direct_agreement_edits canon_pack_slug"
WRITABLE["agreements"] += " act_policy plain_summary canon_pack_slug"
WRITABLE["proposals"] += " template_id template_answers"

# Human attestations and historical artifacts retain their original evidence.
EVIDENCE = frozenset({
    "member_status_transitions", "member_alignment_events", "agreement_versions", "agreement_ratification_records",
    "agreement_ceremonies", "agreement_member_consents", "agreement_requirements", "amendment_records", "review_records",
    "advice_logs", "advice_entries", "advice_non_respondents", "consent_records", "consent_participants",
    "consent_integration_rounds", "consent_objections_addressed", "test_reports", "test_success_criteria",
    "decision_dissent_records", "decision_participants", "decision_semantic_tags", "collaboration_approvals",
    "quiz_results", "conversation_links", "proposal_temperature_polls", "circle_charter_solution_marks",
    "meeting_transcript_segments", "meeting_action_drafts",
    "work_item_time_entries",
})
SECURITY = frozenset({
    "auth_sessions", "auth_challenges", "agent_tokens", "push_subscriptions",
    "outbound_webhooks", "calendar_feed_tokens", "user_device_keys", "user_external_identities",
})
INTERNAL = frozenset({"node_admins", "node_admin_actions", "node_admin_snapshots", "ecosystem_admins"})
INTERNAL = INTERNAL | {"orientation_chat_sessions", "matching_consents", "ecosystem_matching_profiles", "matching_answers", "matching_assessments"}
INTERNAL = INTERNAL | {
    "engagement_preferences", "engagement_subscriptions", "engagement_events", "engagement_inbox_items",
    "notification_contacts", "notification_challenges", "engagement_push_devices", "notification_deliveries",
    "notification_consumptions", "notification_webhook_receipts", "notification_rate_limits",
    "outbound_webhook_deliveries",
}
INTERNAL = INTERNAL | {
    "ecosystem_bridge_links", "member_bridge_links", "bridge_draft_confirmations",
    "bridge_notice_outbox", "bridge_onboarding_handoffs",
    "device_guest_journeys", "external_ticket_nonces",
    "azoa_ecosystem_configs", "azoa_member_preferences", "azoa_agreement_bindings",
    "azoa_enforcement_outbox", "azoa_active_effects",
}
SECRET_FIELDS = frozenset({
    "password_hash", "phone", "oauth_id", "share_token", "token_hash", "token", "challenge", "challenge_text",
    "endpoint", "p256dh", "p256dh_key", "auth_key", "auth", "keys", "subscription", "subscription_json",
    "secret", "signing_secret_enc", "target_url", "claim_token",
    "session_id", "auth_session_id", "ip_address", "user_agent", "cookie", "access_token",
    "refresh_token", "inbound_token_hash", "outbound_signing_secret", "pair_code_hash", "encrypted_bridge_key",
    "pin_hash", "azoa_api_key", "linkage_signature", "stepup_envelope_json",
})
SETTING_KEYS = frozenset({"ctc_map", "sharesneeds_categories", "shares_needs_categories"})
LIST_FIELDS = ("id", "name", "title", "display_name", "username", "badge_name", "user_id", "member_id", "ecosystem_id", "status", "current_status", "active", "is_active", "archived", "created_at", "updated_at")


@dataclass(frozen=True)
class SupportResource:
    key: str
    model: type
    editable: frozenset[str]
    category: str

    @property
    def actions(self):
        if self.category == "security":
            return ["revoke"]
        if self.category == "evidence":
            return ["inspect", "archive_evidence", "restore_evidence"]
        actions = ["inspect"]
        if self.editable:
            actions += ["update"]
            if any(name in self.editable for name in ("status", "current_status", "state")):
                actions += ["override_state"]
            required = [c.name for c in self.model.__table__.columns if not c.nullable and not c.primary_key and c.default is None and c.server_default is None]
            supplied = set(self.editable) | {"proposal_id", "support_created_by_user_id", "support_action_id"}
            if set(required) <= supplied and self.key not in {"messages", "agent_sessions", "member_decisions", "conversation_participants", "quiz_progress"}:
                actions += ["create"]
        return actions


def registry() -> dict[str, SupportResource]:
    resources = {}
    for mapper in Base.registry.mappers:
        model = mapper.class_
        key = model.__tablename__
        if key in INTERNAL:
            continue
        if key not in WRITABLE and key not in EVIDENCE and key not in SECURITY:
            # A new model requires an explicit support policy before exposure.
            continue
        columns = set(model.__table__.columns.keys())
        editable = frozenset(WRITABLE.get(key, "").split()) & columns
        resources[key] = SupportResource(key, model, editable - SECRET_FIELDS, "security" if key in SECURITY else "evidence" if key in EVIDENCE else "state")
    return resources


def field_type(column):
    if column.foreign_keys:
        return "reference"
    if isinstance(column.type, Boolean):
        return "boolean"
    if isinstance(column.type, (Integer, Float)):
        return "number"
    if isinstance(column.type, DateTime):
        return "datetime"
    if isinstance(column.type, Date):
        return "date"
    if isinstance(column.type, JSON):
        return "json"
    return "text"


def catalog_entry(spec):
    fields = []
    for column in spec.model.__table__.columns:
        if column.name in SECRET_FIELDS:
            continue
        editable = column.name in spec.editable
        entry = {"name": column.name, "label": column.name.replace("_", " ").capitalize(), "type": field_type(column), "editable": editable,
                 "required": not column.nullable and column.default is None and column.server_default is None and not column.primary_key}
        if column.foreign_keys:
            entry["reference"] = next(iter(column.foreign_keys)).target_fullname.split(".")[0]
        if spec.key == "ecosystems" and column.name == "uaf_agreement_id":
            entry["type"], entry["reference"] = "reference", "agreements"
        if spec.key == "members" and column.name == "role":
            entry["options"] = ["user", "mod", "admin", "owner"]
        if spec.key == "app_settings" and column.name == "key":
            entry["options"] = sorted(SETTING_KEYS)
        fields.append(entry)
    if spec.category == "evidence":
        fields.append({"name": "archive_id", "label": "Archive ID to restore", "type": "text", "editable": True, "required": False})
    return {"key": spec.key, "label": spec.key.replace("_", " ").title(), "organization_scoped": "ecosystem_id" in spec.model.__table__.columns,
            "fields": fields, "actions": spec.actions, "listing_fields": [name for name in LIST_FIELDS if name in spec.model.__table__.columns], "category": spec.category}
