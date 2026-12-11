"""Add revoked_by_admin_at to outbound_webhooks and push_subscriptions.

Additive and idempotent: a node-admin revoke stamps the column so the owner cannot
re-activate the row. Existing rows stay NULL. Downgrade drops the columns when present.
"""
from alembic import op
import sqlalchemy as sa

revision = "c9e1a4d7b2f3"
down_revision = "a7b1d5f9c3e6"
branch_labels = None
depends_on = None

_TABLES = ("outbound_webhooks", "push_subscriptions")


def _columns(bind, table):
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade():
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    for table in _TABLES:
        if table in existing_tables and "revoked_by_admin_at" not in _columns(bind, table):
            op.add_column(table, sa.Column("revoked_by_admin_at", sa.DateTime(), nullable=True))


def downgrade():
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    for table in _TABLES:
        if table in existing_tables and "revoked_by_admin_at" in _columns(bind, table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column("revoked_by_admin_at")
