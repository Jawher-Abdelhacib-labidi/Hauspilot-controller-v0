"""M4 security: configuration (mode, alarm state, sensor policies) and security events.

Revision ID: 0004_security
Revises: 0003_automation
"""
from alembic import op
import sqlalchemy as sa

revision = "0004_security"
down_revision = "0003_automation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "security_configurations",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("alarm_state", sa.String(16), nullable=False),
        sa.Column("sensor_policies", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "security_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("type", sa.String(40), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("device_id", sa.String(80), nullable=True),
        sa.Column("source_event_id", sa.String(64), nullable=True),
        sa.Column("actor", sa.String(120), nullable=True),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_security_events_occurred_at", "security_events", ["occurred_at"])


def downgrade() -> None:
    op.drop_index("ix_security_events_occurred_at", table_name="security_events")
    op.drop_table("security_events")
    op.drop_table("security_configurations")
