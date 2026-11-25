"""Store ports: what the domain needs from persistence (Handoff §5).

Two implementations exist: ``memory.InMemoryStore`` (unit tests) and
``sqlalchemy_store.SqlAlchemyStore`` (SQLite, SQLAlchemy 2 async, the V1 baseline).
``tests/store_contract.py`` runs the same assertions against both.

Rules every implementation must follow:
* ``transaction()`` serialises writers and is atomic: all-or-nothing on exit.
* Reads return copies; mutating a returned object never changes stored data.
* Timestamps are timezone-aware UTC in and out.
"""
from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol

from ..domain.contracts import CommandRecord
from ..domain.devices.models import DeviceRecord, DeviceUpdate
from .records import (
    AutomationRuleRecord,
    AutomationRunRecord,
    OutboxRow,
    SecurityConfiguration,
    SecurityEventRecord,
    StoredEvent,
)


class DeviceRepository(Protocol):
    async def all(self) -> list[DeviceRecord]: ...  # including per-capability states

    async def get(self, device_id: str) -> DeviceRecord | None: ...

    async def save(self, device: DeviceRecord) -> None: ...  # registry fields only

    async def apply_update(self, update: DeviceUpdate) -> None: ...  # row summary + state row


class EventRepository(Protocol):
    async def exists(self, event_id: str) -> bool: ...

    async def add(self, event: StoredEvent) -> None: ...

    async def recent(self, limit: int = 100, device_id: str | None = None) -> list[StoredEvent]:
        """Newest first by occurred_at (ties: most recently inserted first)."""
        ...


class CommandRepository(Protocol):
    async def get(self, command_id: str) -> CommandRecord | None: ...

    async def save(self, record: CommandRecord) -> None: ...  # upsert by command_id

    async def recent(self, limit: int = 100) -> list[CommandRecord]: ...


class SecurityRepository(Protocol):
    async def load_configuration(self) -> SecurityConfiguration | None: ...

    async def save_configuration(self, config: SecurityConfiguration) -> None: ...

    async def add_event(self, event: SecurityEventRecord) -> None: ...

    async def recent_events(self, limit: int = 100) -> list[SecurityEventRecord]: ...


class AutomationRepository(Protocol):
    async def rules(self) -> list[AutomationRuleRecord]: ...

    async def save_rule(self, rule: AutomationRuleRecord) -> None: ...

    async def delete_rule(self, rule_id: str) -> bool: ...

    async def add_run(self, run: AutomationRunRecord) -> None: ...

    async def recent_runs(
        self, rule_id: str | None = None, limit: int = 100
    ) -> list[AutomationRunRecord]: ...


class OutboxRepository(Protocol):
    async def add(self, row: OutboxRow) -> None: ...  # assigns row.id

    async def due(self, now: datetime, limit: int) -> list[OutboxRow]: ...  # pending, oldest first

    async def update(self, rows: list[OutboxRow]) -> None: ...  # write back mutable fields

    async def reset_in_flight(self) -> int: ...  # crash recovery (test T10)

    async def next_due_at(self) -> datetime | None: ...

    async def min_open_id(self) -> int | None: ...  # lowest pending/in_flight id

    async def max_id(self) -> int | None: ...

    async def get_checkpoint(self, stream: str) -> int | None: ...

    async def save_checkpoint(self, stream: str, last_outbox_id: int, now: datetime) -> None: ...

    async def prune_delivered(self, before: datetime) -> int: ...

    async def counts(self) -> dict[str, int]: ...  # status -> number of rows


class Transaction(Protocol):
    devices: DeviceRepository
    events: EventRepository
    commands: CommandRepository
    security: SecurityRepository
    automations: AutomationRepository
    outbox: OutboxRepository


class Store(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[Transaction]:
        """Write transaction. Writers are serialised; exceptions roll everything back."""
        ...

    def read(self) -> AbstractAsyncContextManager[Transaction]:
        """Read-only access (by convention; implementations may not enforce it)."""
        ...

    async def ping(self) -> bool: ...

    async def close(self) -> None: ...
