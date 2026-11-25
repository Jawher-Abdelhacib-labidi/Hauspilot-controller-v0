"""Initial schema: the starter v0.1.0 tables (devices, device_events).

Recreated from the PDF's description (5.8). If your repository already has its own
0001_initial with the same revision id, keep yours and drop this file.

Revision ID: 0001_initial
"""
from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "devices",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("state", sa.String(40), nullable=False),
    )
    op.create_table(
        "device_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("device_id", sa.String(80), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("event_type", sa.String(80), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_device_events_device_id", "device_events", ["device_id"])


def downgrade() -> None:
    op.drop_index("ix_device_events_device_id", table_name="device_events")
    op.drop_table("device_events")
    op.drop_table("devices")
