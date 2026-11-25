"""Device registry types (Plan §8: device record; Handoff §5)."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from ..contracts import Availability


@dataclass(slots=True)
class StateValue:
    value: Any
    availability: Availability
    updated_at: datetime


@dataclass(slots=True)
class DeviceRecord:
    id: str  # stable HausPilot device_id, never the HA entity id alone (Plan §8)
    kind: str
    integration_source: str  # simulator | home_assistant | mqtt
    external_id: str | None = None
    name: str | None = None
    room_id: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    capabilities: list[str] = field(default_factory=list)
    availability: Availability = Availability.UNKNOWN
    last_seen: datetime | None = None
    state: str = "unknown"  # summary of the primary capability: the starter's ``state`` field
    states: dict[str, StateValue] = field(default_factory=dict)

    def copy(self) -> DeviceRecord:
        return replace(
            self,
            capabilities=list(self.capabilities),
            states={k: replace(v) for k, v in self.states.items()},
        )


@dataclass(frozen=True, slots=True)
class DeviceSpec:
    """Registration request: creates a device or re-maps/updates an existing one."""

    id: str
    kind: str
    integration_source: str = "simulator"
    external_id: str | None = None  # defaults to ``id`` for the simulator
    name: str | None = None
    room_id: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    capabilities: tuple[str, ...] | None = None  # default: every capability of the kind


@dataclass(frozen=True, slots=True)
class DeviceUpdate:
    """What one applied event changes on a device (persisted and mirrored in memory)."""

    device_id: str
    availability: Availability
    last_seen: datetime
    summary_state: str | None  # new value of the legacy ``state`` column, if it changes
    capability: str | None  # state row to upsert; None for availability-only events
    state: StateValue | None


@dataclass(frozen=True, slots=True)
class Evaluation:
    newer: bool  # not older than what we already know (out-of-order guard)
    changed: bool  # differs from the known state/availability
    update: DeviceUpdate
