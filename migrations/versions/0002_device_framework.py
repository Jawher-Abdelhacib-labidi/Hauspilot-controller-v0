"""M2 device framework: device registry fields, per-capability states, normalised events,
command records. Backfills rows written by the starter (all of them were simulated doors).

Revision ID: 0002_device_framework
Revises: 0001_initial
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_device_framework"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.add_column(sa.Column("name", sa.String(120), nullable=True))
        batch.add_column(sa.Column("room_id", sa.String(80), nullable=True))
        batch.add_column(sa.Column("manufacturer", sa.String(80), nullable=True))
        batch.add_column(sa.Column("model", sa.String(80), nullable=True))
        batch.add_column(sa.Column("integration_source", sa.String(40), nullable=False,
                                   server_default="simulator"))
        batch.add_column(sa.Column("external_id", sa.String(200), nullable=True))
        batch.add_column(sa.Column("capabilities", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(sa.Column("availability", sa.String(16), nullable=False,
                                   server_default="unknown"))
        batch.add_column(sa.Column("last_seen", sa.DateTime(), nullable=True))
    op.create_index("uq_devices_source_external", "devices", ["integration_source", "external_id"],
                    unique=True)

    with op.batch_alter_table("device_events") as batch:
        batch.add_column(sa.Column("capability", sa.String(40), nullable=True))
        batch.add_column(sa.Column("value", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("source", sa.String(40), nullable=False,
                                   server_default="simulator"))
        batch.add_column(sa.Column("availability", sa.String(16), nullable=False,
                                   server_default="online"))
        batch.add_column(sa.Column("schema_version", sa.Integer(), nullable=False,
                                   server_default="1"))

    op.create_table(
        "device_states",
        sa.Column("device_id", sa.String(80), sa.ForeignKey("devices.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("capability", sa.String(40), primary_key=True),
        sa.Column("value", sa.JSON(), nullable=True),
        sa.Column("availability", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "commands",
        sa.Column("command_id", sa.String(64), primary_key=True),
        sa.Column("device_id", sa.String(80), nullable=False),
        sa.Column("capability", sa.String(40), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("value", sa.JSON(), nullable=True),
        sa.Column("requested_by", sa.String(120), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("code", sa.String(32), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_commands_device_id", "commands", ["device_id"])
    op.create_index("ix_commands_status", "commands", ["status"])

    # Backfill rows from the starter: every device was a simulated door sensor.
    op.execute(
        "UPDATE devices SET external_id = id, name = id, availability = 'online', "
        "capabilities = '[\"contact\"]' WHERE kind = 'door_sensor'"
    )
    op.execute(
        "UPDATE device_events SET capability = 'contact', "
        "value = CASE event_type WHEN 'door_open' THEN '\"open\"' "
        "WHEN 'door_closed' THEN '\"closed\"' ELSE NULL END WHERE capability IS NULL"
    )
    op.execute(
        "UPDATE devices SET last_seen = (SELECT MAX(e.occurred_at) FROM device_events e "
        "WHERE e.device_id = devices.id)"
    )
    op.execute(
        "INSERT INTO device_states (device_id, capability, value, availability, updated_at) "
        "SELECT d.id, 'contact', '\"' || d.state || '\"', 'online', "
        "COALESCE(d.last_seen, CURRENT_TIMESTAMP) FROM devices d WHERE d.kind = 'door_sensor'"
    )


def downgrade() -> None:
    op.drop_index("ix_commands_status", table_name="commands")
    op.drop_index("ix_commands_device_id", table_name="commands")
    op.drop_table("commands")
    op.drop_table("device_states")
    with op.batch_alter_table("device_events") as batch:
        for column in ("schema_version", "availability", "source", "value", "capability"):
            batch.drop_column(column)
    op.drop_index("uq_devices_source_external", table_name="devices")
    with op.batch_alter_table("devices") as batch:
        for column in ("last_seen", "availability", "capabilities", "external_id",
                       "integration_source", "model", "manufacturer", "room_id", "name"):
            batch.drop_column(column)
