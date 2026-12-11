"""Add owner- and ecosystem-scoped outbound webhooks and durable delivery outbox."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "a7b1d5f9c3e6"
down_revision = "d2e4f6a8b0c1"
branch_labels = None
depends_on = None


def _idx_names(inspector, table_name: str) -> set[str]:
    names = {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}
    names.update(uc["name"] for uc in inspector.get_unique_constraints(table_name) if uc.get("name"))
    return names


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "outbound_webhooks" not in existing_tables:
        op.create_table(
            "outbound_webhooks",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("owner_user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("scope", sa.String(20), nullable=False, server_default="personal"),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=True),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("target_url", sa.String(2048), nullable=False),
            sa.Column("signing_secret_enc", sa.Text(), nullable=False),
            sa.Column("secret_prefix", sa.String(16), nullable=False),
            sa.Column("event_types", sa.JSON(), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("last_delivered_at", sa.DateTime(), nullable=True),
            sa.Column("last_failed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        inspector = sa.inspect(bind)

    hook_indexes = _idx_names(inspector, "outbound_webhooks")
    if "ix_outbound_webhooks_owner_active" not in hook_indexes:
        op.create_index("ix_outbound_webhooks_owner_active", "outbound_webhooks", ["owner_user_id", "active"])
    if "ix_outbound_webhooks_eco_active" not in hook_indexes:
        op.create_index("ix_outbound_webhooks_eco_active", "outbound_webhooks", ["ecosystem_id", "active"])

    if "outbound_webhook_deliveries" not in existing_tables:
        op.create_table(
            "outbound_webhook_deliveries",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column(
                "webhook_id",
                sa.Uuid(),
                sa.ForeignKey("outbound_webhooks.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("event_id", sa.String(160), nullable=False),
            sa.Column("event_type", sa.String(80), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
            sa.Column("last_http_status", sa.Integer(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
            sa.Column("delivered_at", sa.DateTime(), nullable=True),
            sa.Column("claim_token", sa.String(64), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("webhook_id", "event_id", name="uq_outbound_webhook_delivery_event"),
        )
        inspector = sa.inspect(bind)

    del_indexes = _idx_names(inspector, "outbound_webhook_deliveries")
    if "uq_outbound_webhook_delivery_event" not in del_indexes:
        op.create_unique_constraint(
            "uq_outbound_webhook_delivery_event",
            "outbound_webhook_deliveries",
            ["webhook_id", "event_id"],
        )
    if "ix_outbound_webhook_deliveries_hook_created" not in del_indexes:
        op.create_index(
            "ix_outbound_webhook_deliveries_hook_created",
            "outbound_webhook_deliveries",
            ["webhook_id", "created_at"],
        )
    if "ix_outbound_webhook_deliveries_due" not in del_indexes:
        op.create_index(
            "ix_outbound_webhook_deliveries_due",
            "outbound_webhook_deliveries",
            ["status", "next_attempt_at"],
        )
    if "ix_outbound_webhook_deliveries_event_id" not in del_indexes:
        op.create_index(
            "ix_outbound_webhook_deliveries_event_id",
            "outbound_webhook_deliveries",
            ["event_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "outbound_webhook_deliveries" in existing_tables:
        del_indexes = _idx_names(inspector, "outbound_webhook_deliveries")
        for idx in (
            "ix_outbound_webhook_deliveries_event_id",
            "ix_outbound_webhook_deliveries_due",
            "ix_outbound_webhook_deliveries_hook_created",
        ):
            if idx in del_indexes:
                op.drop_index(idx, table_name="outbound_webhook_deliveries")
        op.drop_table("outbound_webhook_deliveries")

    if "outbound_webhooks" in existing_tables:
        hook_indexes = _idx_names(inspector, "outbound_webhooks")
        for idx in ("ix_outbound_webhooks_eco_active", "ix_outbound_webhooks_owner_active"):
            if idx in hook_indexes:
                op.drop_index(idx, table_name="outbound_webhooks")
        op.drop_table("outbound_webhooks")
