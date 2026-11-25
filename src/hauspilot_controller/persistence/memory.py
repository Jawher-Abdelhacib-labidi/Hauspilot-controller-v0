"""In-memory Store: fast unit tests with the same semantics as the SQL store."""
from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from ..domain.contracts import CommandRecord
from ..domain.devices.models import DeviceRecord, DeviceUpdate
from .ports import Transaction
from .records import (
    OUTBOX_DELIVERED,
    OUTBOX_IN_FLIGHT,
    OUTBOX_PENDING,
    AutomationRuleRecord,
    AutomationRunRecord,
    OutboxRow,
    SecurityConfiguration,
    SecurityEventRecord,
    StoredEvent,
)


class _State:
    def __init__(self) -> None:
        self.devices: dict[str, DeviceRecord] = {}
        self.events: dict[str, StoredEvent] = {}
        self.commands: dict[str, CommandRecord] = {}
        self.security_config: SecurityConfiguration | None = None
        self.security_events: list[SecurityEventRecord] = []
        self.rules: dict[str, AutomationRuleRecord] = {}
        self.runs: list[AutomationRunRecord] = []
        self.outbox: dict[int, OutboxRow] = {}
        self.next_outbox_id = 1
        self.checkpoints: dict[str, int] = {}


def _c(value: Any) -> Any:
    return copy.deepcopy(value)


class _Devices:
    def __init__(self, s: _State) -> None:
        self._s = s

    async def all(self) -> list[DeviceRecord]:
        return [_c(d) for d in self._s.devices.values()]

    async def get(self, device_id: str) -> DeviceRecord | None:
        d = self._s.devices.get(device_id)
        return _c(d) if d else None

    async def save(self, device: DeviceRecord) -> None:
        stored = self._s.devices.get(device.id)
        new = _c(device)
        if stored is not None:  # registry save never touches per-capability states
            new.states = stored.states
        self._s.devices[device.id] = new

    async def apply_update(self, update: DeviceUpdate) -> None:
        dev = self._s.devices[update.device_id]
        dev.availability = update.availability
        dev.last_seen = update.last_seen
        if update.summary_state is not None:
            dev.state = update.summary_state
        if update.capability is not None and update.state is not None:
            dev.states[update.capability] = _c(update.state)


class _Events:
    def __init__(self, s: _State) -> None:
        self._s = s

    async def exists(self, event_id: str) -> bool:
        return event_id in self._s.events

    async def add(self, event: StoredEvent) -> None:
        if event.id in self._s.events:
            raise ValueError(f"duplicate event id {event.id}")
        self._s.events[event.id] = _c(event)

    async def recent(self, limit: int = 100, device_id: str | None = None) -> list[StoredEvent]:
        items = [e for e in reversed(self._s.events.values()) if device_id in (None, e.device_id)]
        items.sort(key=lambda e: e.occurred_at, reverse=True)  # stable: newest insert first on ties
        return [_c(e) for e in items[:limit]]


class _Commands:
    def __init__(self, s: _State) -> None:
        self._s = s

    async def get(self, command_id: str) -> CommandRecord | None:
        r = self._s.commands.get(command_id)
        return r.copy() if r else None

    async def save(self, record: CommandRecord) -> None:
        self._s.commands[record.command_id] = record.copy()

    async def recent(self, limit: int = 100) -> list[CommandRecord]:
        items = sorted(self._s.commands.values(), key=lambda r: r.created_at, reverse=True)
        return [r.copy() for r in items[:limit]]


class _Security:
    def __init__(self, s: _State) -> None:
        self._s = s

    async def load_configuration(self) -> SecurityConfiguration | None:
        return _c(self._s.security_config)

    async def save_configuration(self, config: SecurityConfiguration) -> None:
        self._s.security_config = _c(config)

    async def add_event(self, event: SecurityEventRecord) -> None:
        self._s.security_events.append(_c(event))

    async def recent_events(self, limit: int = 100) -> list[SecurityEventRecord]:
        items = list(reversed(self._s.security_events))
        items.sort(key=lambda e: e.occurred_at, reverse=True)
        return [_c(e) for e in items[:limit]]


class _Automations:
    def __init__(self, s: _State) -> None:
        self._s = s

    async def rules(self) -> list[AutomationRuleRecord]:
        return [_c(r) for r in sorted(self._s.rules.values(), key=lambda r: r.id)]

    async def save_rule(self, rule: AutomationRuleRecord) -> None:
        self._s.rules[rule.id] = _c(rule)

    async def delete_rule(self, rule_id: str) -> bool:
        removed = self._s.rules.pop(rule_id, None) is not None
        self._s.runs = [r for r in self._s.runs if r.rule_id != rule_id]
        return removed

    async def add_run(self, run: AutomationRunRecord) -> None:
        self._s.runs.append(_c(run))

    async def recent_runs(
        self, rule_id: str | None = None, limit: int = 100
    ) -> list[AutomationRunRecord]:
        items = [r for r in reversed(self._s.runs) if rule_id in (None, r.rule_id)]
        items.sort(key=lambda r: r.started_at, reverse=True)
        return [_c(r) for r in items[:limit]]


class _Outbox:
    def __init__(self, s: _State) -> None:
        self._s = s

    async def add(self, row: OutboxRow) -> None:
        row.id = self._s.next_outbox_id
        self._s.next_outbox_id += 1
        if any(r.event_id == row.event_id for r in self._s.outbox.values()):
            raise ValueError(f"event {row.event_id} already in outbox")
        self._s.outbox[row.id] = _c(row)

    async def due(self, now: datetime, limit: int) -> list[OutboxRow]:
        rows = [
            r
            for r in self._s.outbox.values()
            if r.status == OUTBOX_PENDING and r.next_attempt_at <= now
        ]
        rows.sort(key=lambda r: r.id or 0)
        return [_c(r) for r in rows[:limit]]

    async def update(self, rows: list[OutboxRow]) -> None:
        for row in rows:
            if row.id is None or row.id not in self._s.outbox:
                raise KeyError(f"unknown outbox row {row.id}")
            self._s.outbox[row.id] = _c(row)

    async def reset_in_flight(self) -> int:
        n = 0
        for r in self._s.outbox.values():
            if r.status == OUTBOX_IN_FLIGHT:
                r.status = OUTBOX_PENDING
                n += 1
        return n

    async def next_due_at(self) -> datetime | None:
        times = [r.next_attempt_at for r in self._s.outbox.values() if r.status == OUTBOX_PENDING]
        return min(times) if times else None

    async def min_open_id(self) -> int | None:
        ids = [
            r.id
            for r in self._s.outbox.values()
            if r.status in (OUTBOX_PENDING, OUTBOX_IN_FLIGHT) and r.id is not None
        ]
        return min(ids) if ids else None

    async def max_id(self) -> int | None:
        return max(self._s.outbox) if self._s.outbox else None

    async def get_checkpoint(self, stream: str) -> int | None:
        return self._s.checkpoints.get(stream)

    async def save_checkpoint(self, stream: str, last_outbox_id: int, now: datetime) -> None:
        self._s.checkpoints[stream] = last_outbox_id

    async def prune_delivered(self, before: datetime) -> int:
        doomed = [
            i
            for i, r in self._s.outbox.items()
            if r.status == OUTBOX_DELIVERED and r.delivered_at and r.delivered_at < before
        ]
        for i in doomed:
            del self._s.outbox[i]
        return len(doomed)

    async def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self._s.outbox.values():
            out[r.status] = out.get(r.status, 0) + 1
        return out


class _Tx:
    def __init__(self, s: _State) -> None:
        self.devices = _Devices(s)
        self.events = _Events(s)
        self.commands = _Commands(s)
        self.security = _Security(s)
        self.automations = _Automations(s)
        self.outbox = _Outbox(s)


class InMemoryStore:
    """Rollback is implemented by snapshotting the whole state (fine for tests)."""

    def __init__(self) -> None:
        self._state = _State()
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Transaction]:
        async with self._lock:
            snapshot = copy.deepcopy(self._state.__dict__)
            try:
                yield _Tx(self._state)  # type: ignore[misc]
            except BaseException:
                self._state.__dict__.clear()
                self._state.__dict__.update(snapshot)
                raise

    @asynccontextmanager
    async def read(self) -> AsyncIterator[Transaction]:
        yield _Tx(self._state)  # type: ignore[misc]

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None
