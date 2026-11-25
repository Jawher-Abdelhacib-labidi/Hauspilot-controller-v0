"""Plain records exchanged through the store ports (no ORM types leak into the domain)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

OUTBOX_PENDING = "pending"
OUTBOX_IN_FLIGHT = "in_flight"
OUTBOX_DELIVERED = "delivered"
OUTBOX_REJECTED = "rejected"


@dataclass(slots=True)
class StoredEvent:
    id: str  # event_id
    device_id: str
    event_type: str
    occurred_at: datetime
    capability: str | None = None
    value: Any = None
    source: str = "simulator"
    availability: str = "online"
    schema_version: int = 1


@dataclass(slots=True)
class SecurityConfiguration:
    mode: str
    alarm_state: str
    sensor_policies: dict[str, Any]
    updated_at: datetime


@dataclass(slots=True)
class SecurityEventRecord:
    id: str
    type: str
    mode: str
    occurred_at: datetime
    device_id: str | None = None
    source_event_id: str | None = None
    actor: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AutomationRuleRecord:
    id: str
    name: str
    enabled: bool
    definition: dict[str, Any]
    created_at: datetime
    updated_at: datetime


@dataclass(slots=True)
class AutomationRunRecord:
    id: str
    rule_id: str
    status: str  # executed | skipped | failed
    started_at: datetime
    event_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class OutboxRow:
    event_id: str
    stream: str  # device_events | security_events
    payload: dict[str, Any]
    created_at: datetime
    next_attempt_at: datetime
    status: str = OUTBOX_PENDING
    attempts: int = 0
    id: int | None = None  # assigned by the store (monotonic)
    delivered_at: datetime | None = None
    last_error: str | None = None
