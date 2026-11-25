"""Pydantic v2 request/response models: the typed tablet contract (replaces plain dicts)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..domain.capabilities import KINDS
from ..domain.contracts import CommandRecord
from ..domain.devices.models import DeviceRecord
from ..domain.security.models import SecurityStatus
from ..persistence.records import SecurityEventRecord, StoredEvent


class CapabilityOut(BaseModel):
    name: str
    readable: bool = True
    actions: list[str] = Field(default_factory=list)  # empty = read-only
    unit: str | None = None


class DeviceStateOut(BaseModel):
    capability: str
    value: Any = None
    availability: str
    updated_at: datetime


class DeviceOut(BaseModel):
    id: str
    kind: str
    state: str  # summary of the primary capability (kept from the starter)
    name: str | None = None
    room_id: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    integration_source: str
    external_id: str | None = None
    availability: str
    last_seen: datetime | None = None
    capabilities: list[CapabilityOut]


class DeviceDetailOut(DeviceOut):
    states: list[DeviceStateOut]


class DeviceIn(BaseModel):
    kind: str
    integration_source: str = "simulator"
    external_id: str | None = None
    name: str | None = None
    room_id: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    capabilities: list[str] | None = None


class EventOut(BaseModel):
    id: str
    device_id: str
    event_type: str
    occurred_at: datetime
    capability: str | None = None
    value: Any = None
    source: str
    availability: str
    schema_version: int


class CommandIn(BaseModel):
    capability: str
    action: str
    value: Any = None
    command_id: str | None = Field(default=None, max_length=64)  # client id = idempotency key


class CommandOut(BaseModel):
    command_id: str
    device_id: str
    capability: str
    action: str
    value: Any = None
    requested_by: str
    status: str
    detail: str | None = None
    code: str | None = None
    expires_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class SecurityStatusOut(BaseModel):
    mode: str
    armed: bool
    alarm_state: str
    degraded: bool
    degraded_reasons: list[str]
    updated_at: datetime


class ArmIn(BaseModel):
    mode: Literal["home", "away", "night", "simple"]


class SecurityEventOut(BaseModel):
    id: str
    type: str
    mode: str
    occurred_at: datetime
    device_id: str | None = None
    source_event_id: str | None = None
    actor: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class RunOut(BaseModel):
    id: str
    rule_id: str
    status: str
    started_at: datetime
    event_id: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class DoorUpdate(BaseModel):
    state: Literal["open", "closed"]


class DoorResult(BaseModel):
    device_id: str
    state: str
    event_id: str


class SimDeviceIn(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    kind: str
    name: str | None = None


class SimActionIn(BaseModel):
    action: str
    value: Any = None


class SimActionResult(BaseModel):
    device_id: str
    status: str
    event_id: str
    reason: str | None = None


class SimFaultIn(BaseModel):
    fault: Literal["fail_commands", "ignore_commands"]
    enabled: bool = True


def device_out(d: DeviceRecord) -> DeviceOut:
    kind = KINDS[d.kind]
    capabilities = []
    for name in d.capabilities:
        cap = kind.capability(name)
        capabilities.append(CapabilityOut(
            name=name, actions=list(cap.actions) if cap else [], unit=cap.unit if cap else None))
    return DeviceOut(
        id=d.id, kind=d.kind, state=d.state, name=d.name, room_id=d.room_id,
        manufacturer=d.manufacturer, model=d.model, integration_source=d.integration_source,
        external_id=d.external_id, availability=d.availability.value, last_seen=d.last_seen,
        capabilities=capabilities)


def device_detail_out(d: DeviceRecord) -> DeviceDetailOut:
    base = device_out(d).model_dump()
    states = [
        DeviceStateOut(capability=cap, value=s.value, availability=s.availability.value,
                       updated_at=s.updated_at)
        for cap, s in sorted(d.states.items())
    ]
    return DeviceDetailOut(**base, states=states)


def event_out(e: StoredEvent) -> EventOut:
    return EventOut(id=e.id, device_id=e.device_id, event_type=e.event_type, occurred_at=e.occurred_at,
                    capability=e.capability, value=e.value, source=e.source,
                    availability=e.availability, schema_version=e.schema_version)


def command_out(c: CommandRecord) -> CommandOut:
    return CommandOut(
        command_id=c.command_id, device_id=c.device_id, capability=c.capability, action=c.action,
        value=c.value, requested_by=c.requested_by, status=c.status.value, detail=c.detail,
        code=c.code, expires_at=c.expires_at, created_at=c.created_at, updated_at=c.updated_at)


def security_status_out(s: SecurityStatus) -> SecurityStatusOut:
    return SecurityStatusOut(
        mode=s.mode, armed=s.armed, alarm_state=s.alarm_state, degraded=s.degraded,
        degraded_reasons=list(s.degraded_reasons), updated_at=s.updated_at)


def security_event_out(e: SecurityEventRecord) -> SecurityEventOut:
    return SecurityEventOut(id=e.id, type=e.type, mode=e.mode, occurred_at=e.occurred_at,
                            device_id=e.device_id, source_event_id=e.source_event_id,
                            actor=e.actor, detail=e.detail)
