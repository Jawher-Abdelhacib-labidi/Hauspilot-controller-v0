"""SQLAlchemy 2 ORM models: the SQL schema behind the store ports (Handoff §5, Plan §8).

Timestamps: SQLite keeps no timezone, so ``UTCDateTime`` stores naive UTC and always returns
timezone-aware UTC (fixes the starter's observation 6). Every schema change needs an Alembic
migration in ``migrations/versions``; ``tests/test_migrations.py`` checks that models and
migrations do not drift apart.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime rejected: use timezone-aware UTC")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class DeviceRow(Base):
    __tablename__ = "devices"
    __table_args__ = (
        Index("uq_devices_source_external", "integration_source", "external_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(80), primary_key=True)  # stable HausPilot device_id
    kind: Mapped[str] = mapped_column(String(40))
    state: Mapped[str] = mapped_column(String(40), default="unknown")  # primary-capability summary
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    room_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    manufacturer: Mapped[str | None] = mapped_column(String(80), nullable=True)
    model: Mapped[str | None] = mapped_column(String(80), nullable=True)
    integration_source: Mapped[str] = mapped_column(
        String(40), default="simulator", server_default="simulator"
    )
    external_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    availability: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    last_seen: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class DeviceStateRow(Base):
    __tablename__ = "device_states"

    device_id: Mapped[str] = mapped_column(
        String(80), ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True
    )
    capability: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
    availability: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class DeviceEventRow(Base):
    __tablename__ = "device_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # event_id (uuid4)
    device_id: Mapped[str] = mapped_column(String(80), ForeignKey("devices.id"), index=True)
    event_type: Mapped[str] = mapped_column(String(80))
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime())
    capability: Mapped[str | None] = mapped_column(String(40), nullable=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(40), default="simulator", server_default="simulator")
    availability: Mapped[str] = mapped_column(String(16), default="online", server_default="online")
    schema_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class CommandRow(Base):
    __tablename__ = "commands"

    command_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # No foreign key: rejected commands for unknown devices are recorded too (test T09).
    device_id: Mapped[str] = mapped_column(String(80), index=True)
    capability: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(40))
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
    requested_by: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16), index=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AutomationRuleRow(Base):
    __tablename__ = "automation_rules"

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AutomationRunRow(Base):
    __tablename__ = "automation_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    rule_id: Mapped[str] = mapped_column(
        String(80), ForeignKey("automation_rules.id", ondelete="CASCADE"), index=True
    )
    event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class SecurityConfigurationRow(Base):
    __tablename__ = "security_configurations"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)  # single row: "default"
    mode: Mapped[str] = mapped_column(String(16))
    alarm_state: Mapped[str] = mapped_column(String(16))
    sensor_policies: Mapped[dict[str, Any]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class SecurityEventRow(Base):
    __tablename__ = "security_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    type: Mapped[str] = mapped_column(String(40))
    mode: Mapped[str] = mapped_column(String(16))
    device_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    source_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(120), nullable=True)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class SyncOutboxRow(Base):
    __tablename__ = "sync_outbox"
    __table_args__ = {"sqlite_autoincrement": True}  # ids are never reused: checkpoints stay valid

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    stream: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class SyncCheckpointRow(Base):
    __tablename__ = "sync_checkpoints"

    stream: Mapped[str] = mapped_column(String(40), primary_key=True)
    last_outbox_id: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
