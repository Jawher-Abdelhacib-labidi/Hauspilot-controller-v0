"""Normalised event and command contracts (Plan §8, Handoff §3, docs/02 §6-7).

Field names follow Plan §8 plus the additions docs/02 requires (event_id, schema_version).
They are PROPOSED, not agreed (decision D12). Timestamps are always timezone-aware UTC.
"""
from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

SCHEMA_VERSION = 1
AVAILABILITY_CAPABILITY = "availability"  # pseudo-capability carrying online/offline/unknown


class Availability(enum.StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


class CommandStatus(enum.StrEnum):
    """Proposed state names (assumption A7); see docs/BUILD-NOTES.md."""

    RECEIVED = "received"
    VALIDATED = "validated"
    DISPATCHED = "dispatched"
    ACCEPTED = "accepted"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"
    EXPIRED = "expired"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = frozenset(
    {
        CommandStatus.CONFIRMED,
        CommandStatus.REJECTED,
        CommandStatus.FAILED,
        CommandStatus.UNCONFIRMED,
        CommandStatus.EXPIRED,
    }
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timezone-aware datetime required (UTC)")
    return value.astimezone(UTC)


def to_iso(value: datetime) -> str:
    return ensure_utc(value).isoformat().replace("+00:00", "Z")


def from_iso(text: str) -> datetime:
    return ensure_utc(datetime.fromisoformat(text))


@dataclass(frozen=True, slots=True)
class AdapterEvent:
    """What an adapter emits: keyed by the *external* id; the Device Manager maps it."""

    source: str
    external_id: str
    capability: str
    value: Any
    timestamp: datetime
    availability: Availability = Availability.ONLINE
    event_id: str | None = None  # adapters may supply a stable id (replays, test T07)
    initial: bool = False  # True for state imported by snapshot() after a (re)connect


@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    event_id: str
    device_id: str
    capability: str
    value: Any
    source: str
    timestamp: datetime
    availability: Availability = Availability.ONLINE
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "schema_version": self.schema_version,
            "device_id": self.device_id,
            "capability": self.capability,
            "value": self.value,
            "source": self.source,
            "timestamp": to_iso(self.timestamp),
            "availability": self.availability.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NormalizedEvent:
        return cls(
            event_id=data["event_id"],
            device_id=data["device_id"],
            capability=data["capability"],
            value=data.get("value"),
            source=data["source"],
            timestamp=from_iso(data["timestamp"]),
            availability=Availability(data.get("availability", "online")),
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
        )


@dataclass(frozen=True, slots=True)
class Command:
    """A command from the tablet, an engine or the cloud (Plan §8)."""

    command_id: str
    device_id: str
    capability: str
    action: str
    requested_by: str
    value: Any = None
    expires_at: datetime | None = None  # cloud commands must carry one (Handoff §3)


@dataclass(frozen=True, slots=True)
class AdapterCommand:
    """What the adapter receives: the external id, never the HausPilot device id alone."""

    command_id: str
    external_id: str
    capability: str
    action: str
    value: Any = None


@dataclass(frozen=True, slots=True)
class CommandResult:
    status: Literal["accepted", "rejected", "failed"]
    detail: str | None = None


@dataclass(slots=True)
class CommandRecord:
    command_id: str
    device_id: str
    capability: str
    action: str
    requested_by: str
    status: CommandStatus
    created_at: datetime
    updated_at: datetime
    value: Any = None
    detail: str | None = None
    code: str | None = None
    expires_at: datetime | None = None

    def copy(self) -> CommandRecord:
        return replace(self)


@dataclass(frozen=True, slots=True)
class IngestResult:
    status: Literal["persisted", "duplicate", "rejected", "stale", "unchanged"]
    event_id: str
    reason: str | None = None
