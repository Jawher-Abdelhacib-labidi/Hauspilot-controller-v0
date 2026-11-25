"""M5 cloud sync: durable outbox and per-stream checkpoints.

Revision ID: 0005_cloud_sync
Revises: 0004_security
"""
from alembic import op
import sqlalchemy as sa

revision = "0005_cloud_sync"
down_revision = "0004_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sync_outbox",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.String(64), nullable=False),
        sa.Column("stream", sa.String(40), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_sync_outbox_event_id", "sync_outbox", ["event_id"], unique=True)
    op.create_index("ix_sync_outbox_status", "sync_outbox", ["status"])
    op.create_table(
        "sync_checkpoints",
        sa.Column("stream", sa.String(40), primary_key=True),
        sa.Column("last_outbox_id", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("sync_checkpoints")
    op.drop_index("ix_sync_outbox_status", table_name="sync_outbox")
    op.drop_index("ix_sync_outbox_event_id", table_name="sync_outbox")
    op.drop_table("sync_outbox")
