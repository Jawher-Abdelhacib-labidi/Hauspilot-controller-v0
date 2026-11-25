"""Device Manager: source of truth for logical devices and for command status (Handoff §3).

Owns: stable device ids, external-id mapping, capabilities, availability, last known state,
command validation and the command lifecycle (accepted is NOT confirmed, Plan §9.2).
Persistence of *events* belongs to the Event Manager; it asks this module to ``evaluate`` an
event inside its transaction and to ``apply_update`` after commit (assumption A11).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..capabilities import KINDS, expected_value, values_match
from ..contracts import (
    AVAILABILITY_CAPABILITY,
    AdapterCommand,
    Availability,
    Command,
    CommandRecord,
    CommandResult,
    CommandStatus,
    NormalizedEvent,
    utcnow,
)
from ..errors import (
    DeviceKindConflict,
    DeviceNotFound,
    ExternalIdConflict,
    InvalidDevice,
    UnknownKind,
)
from .models import DeviceRecord, DeviceSpec, DeviceUpdate, Evaluation, StateValue

if TYPE_CHECKING:
    from ...integrations.base import DeviceAdapter
    from ...persistence.ports import Store

log = logging.getLogger(__name__)
CommandListener = Callable[[CommandRecord], Awaitable[None]]

_ORDER = {
    CommandStatus.RECEIVED: 0,
    CommandStatus.VALIDATED: 1,
    CommandStatus.DISPATCHED: 2,
    CommandStatus.ACCEPTED: 3,
}


@dataclass(frozen=True, slots=True)
class CommandSettings:
    dispatch_timeout: float = 5.0  # seconds to wait for the adapter to take the command
    confirm_timeout: float = 10.0  # seconds to wait for the confirming state event


@dataclass(slots=True)
class _Pending:
    device_id: str
    capability: str
    expected: Any


def _can_move(current: CommandStatus, new: CommandStatus) -> bool:
    if current.is_terminal:
        return False
    return new.is_terminal or _ORDER[new] > _ORDER[current]


def _summary(value: Any) -> str:
    return "unknown" if value is None else str(value)


class DeviceManager:
    def __init__(
        self,
        store: Store,
        *,
        settings: CommandSettings | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._store = store
        self._settings = settings or CommandSettings()
        self._clock = clock
        self._devices: dict[str, DeviceRecord] = {}
        self._by_external: dict[tuple[str, str], str] = {}
        self._adapters: dict[str, DeviceAdapter] = {}
        self._source_connected: dict[str, bool] = {}
        self._records: dict[str, CommandRecord] = {}
        self._pending: dict[str, _Pending] = {}
        self._confirm_events: dict[str, asyncio.Event] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._cmd_lock = asyncio.Lock()
        self._listeners: list[CommandListener] = []

    # ------------------------------------------------------------------ registry
    def register_adapter(self, adapter: DeviceAdapter) -> None:
        self._adapters[adapter.source] = adapter

    async def load(self) -> None:
        async with self._store.read() as tx:
            devices = await tx.devices.all()
        self._devices = {d.id: d for d in devices}
        self._by_external = {
            (d.integration_source, d.external_id): d.id for d in devices if d.external_id
        }

    async def register(self, spec: DeviceSpec) -> DeviceRecord:
        """Create a device or update/re-map an existing one (the logical role survives a
        hardware replacement, Plan §8)."""
        kind = KINDS.get(spec.kind)
        if kind is None:
            raise UnknownKind(f"unknown device kind {spec.kind!r}")
        caps = list(spec.capabilities) if spec.capabilities is not None else [
            c.name for c in kind.capabilities
        ]
        unsupported = [c for c in caps if kind.capability(c) is None]
        if unsupported or not caps:
            raise InvalidDevice(f"capabilities {unsupported or caps} not valid for {spec.kind}")
        external_id = spec.external_id
        if external_id is None and spec.integration_source == "simulator":
            external_id = spec.id
        if external_id is None:
            raise InvalidDevice("external_id is required for non-simulator devices")
        existing = self._devices.get(spec.id)
        if existing is not None and existing.kind != spec.kind:
            raise DeviceKindConflict(f"{spec.id} is a {existing.kind}, not a {spec.kind}")
        owner = self._by_external.get((spec.integration_source, external_id))
        if owner is not None and owner != spec.id:
            raise ExternalIdConflict(
                f"{spec.integration_source}:{external_id} is already mapped to {owner}"
            )
        if existing is None:
            record = DeviceRecord(
                id=spec.id,
                kind=spec.kind,
                integration_source=spec.integration_source,
                external_id=external_id,
                name=spec.name or spec.id,
                room_id=spec.room_id,
                manufacturer=spec.manufacturer,
                model=spec.model,
                capabilities=caps,
            )
        else:
            record = existing.copy()
            if existing.external_id:
                self._by_external.pop((existing.integration_source, existing.external_id), None)
            record.integration_source = spec.integration_source
            record.external_id = external_id
            record.name = spec.name or record.name
            record.room_id = spec.room_id if spec.room_id is not None else record.room_id
            record.manufacturer = spec.manufacturer or record.manufacturer
            record.model = spec.model or record.model
            if spec.capabilities is not None:
                record.capabilities = caps
        async with self._store.transaction() as tx:
            await tx.devices.save(record)
        if existing is None:
            self._devices[record.id] = record
        else:
            existing.integration_source = record.integration_source
            existing.external_id = record.external_id
            existing.name, existing.room_id = record.name, record.room_id
            existing.manufacturer, existing.model = record.manufacturer, record.model
            existing.capabilities = record.capabilities
            record = existing
        self._by_external[(record.integration_source, external_id)] = record.id
        return record

    def get(self, device_id: str) -> DeviceRecord | None:
        return self._devices.get(device_id)

    def require(self, device_id: str) -> DeviceRecord:
        device = self._devices.get(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        return device

    def devices(self) -> list[DeviceRecord]:
        return sorted(self._devices.values(), key=lambda d: d.id)

    def by_kind(self, kind: str) -> list[DeviceRecord]:
        return [d for d in self.devices() if d.kind == kind]

    def by_source(self, source: str) -> list[DeviceRecord]:
        return [d for d in self.devices() if d.integration_source == source]

    def resolve(self, source: str, external_id: str) -> str | None:
        return self._by_external.get((source, external_id))

    # ------------------------------------------------------------------ source health
    def set_source_connected(self, source: str, connected: bool) -> None:
        self._source_connected[source] = connected

    def source_connected(self, source: str) -> bool | None:
        return self._source_connected.get(source)

    def sources_down(self) -> list[str]:
        return sorted(s for s, ok in self._source_connected.items() if not ok)

    # ------------------------------------------------------------------ state (events)
    def evaluate(self, event: NormalizedEvent) -> Evaluation:
        """Pure: what would this event change? Called by the Event Manager inside its
        transaction so that ordering decisions are made while holding the write lock."""
        dev = self._devices[event.device_id]
        last_seen = event.timestamp if dev.last_seen is None else max(dev.last_seen, event.timestamp)
        if event.capability == AVAILABILITY_CAPABILITY:
            new_av = Availability(event.value)
            update = DeviceUpdate(dev.id, new_av, last_seen, None, None, None)
            # The latest availability report always wins: the controller itself reports a lost
            # link with its own clock, which may be behind the upstream's timestamps.
            return Evaluation(True, new_av != dev.availability, update)
        current = dev.states.get(event.capability)
        newer = current is None or event.timestamp >= current.updated_at
        changed = (
            current is None
            or current.value != event.value
            or current.availability != event.availability
            or dev.availability != event.availability
        )
        primary = KINDS[dev.kind].primary
        update = DeviceUpdate(
            dev.id,
            event.availability,
            last_seen,
            _summary(event.value) if event.capability == primary else None,
            event.capability,
            StateValue(event.value, event.availability, event.timestamp),
        )
        return Evaluation(newer, changed, update)

    def apply_update(self, update: DeviceUpdate) -> None:
        dev = self._devices[update.device_id]
        dev.availability = update.availability
        dev.last_seen = update.last_seen
        if update.summary_state is not None:
            dev.state = update.summary_state
        if update.capability is not None and update.state is not None:
            dev.states[update.capability] = update.state

    # ------------------------------------------------------------------ commands
    def add_command_listener(self, listener: CommandListener) -> None:
        self._listeners.append(listener)

    async def get_command(self, command_id: str) -> CommandRecord | None:
        cached = self._records.get(command_id)
        if cached is not None:
            return cached.copy()
        async with self._store.read() as tx:
            return await tx.commands.get(command_id)

    def _validate(self, cmd: Command, now: datetime) -> tuple[CommandStatus, str | None, str | None]:
        rejected = CommandStatus.REJECTED
        if cmd.expires_at is not None and cmd.expires_at <= now:
            return CommandStatus.EXPIRED, "expired", "command expired before dispatch"
        device = self._devices.get(cmd.device_id)
        if device is None:
            return rejected, "unknown_device", f"unknown device {cmd.device_id!r}"
        cap = KINDS[device.kind].capability(cmd.capability)
        if cap is None or cmd.capability not in device.capabilities:
            return rejected, "unsupported_capability", f"{device.id} has no {cmd.capability!r}"
        if cmd.action not in cap.actions:
            return rejected, "unsupported_action", f"{cmd.capability} does not accept {cmd.action!r}"
        if cmd.action == "set" and (cmd.value is None or not cap.accepts(cmd.value)):
            return rejected, "invalid_value", f"invalid value {cmd.value!r} for {cmd.capability}"
        if device.availability is not Availability.ONLINE:
            return rejected, "device_unavailable", f"{device.id} is {device.availability.value}"
        if device.integration_source not in self._adapters or (
            self._source_connected.get(device.integration_source) is False
        ):
            return rejected, "adapter_unavailable", f"{device.integration_source} is not connected"
        return CommandStatus.VALIDATED, None, None

    async def submit_command(self, cmd: Command) -> CommandRecord:
        """Validate, record and dispatch. Returns once the adapter has answered; the
        confirming state event arrives later (``confirmed``) or never (``unconfirmed``)."""
        existing = await self.get_command(cmd.command_id)
        if existing is not None:  # idempotent by command_id (replayed cloud commands too)
            return existing
        now = self._clock()
        status, code, detail = self._validate(cmd, now)
        record = CommandRecord(
            command_id=cmd.command_id,
            device_id=cmd.device_id,
            capability=cmd.capability,
            action=cmd.action,
            requested_by=cmd.requested_by,
            status=status,
            created_at=now,
            updated_at=now,
            value=cmd.value,
            detail=detail,
            code=code,
            expires_at=cmd.expires_at,
        )
        self._records[cmd.command_id] = record
        await self._persist(record.copy())
        if status is not CommandStatus.VALIDATED:
            await self._notify(record.copy())
            return record.copy()

        device = self._devices[cmd.device_id]
        adapter = self._adapters[device.integration_source]
        expected = expected_value(cmd.action, cmd.value)
        self._pending[cmd.command_id] = _Pending(cmd.device_id, cmd.capability, expected)
        self._confirm_events[cmd.command_id] = asyncio.Event()
        await self._advance(cmd.command_id, CommandStatus.DISPATCHED)
        try:
            result = await asyncio.wait_for(
                adapter.send_command(
                    AdapterCommand(
                        cmd.command_id,
                        device.external_id or device.id,
                        cmd.capability,
                        cmd.action,
                        cmd.value,
                    )
                ),
                self._settings.dispatch_timeout,
            )
        except TimeoutError:
            result = CommandResult("failed", "adapter timeout")
        except Exception as exc:  # adapter bug or transport error: record it, never raise
            log.exception("adapter %s failed on command %s", adapter.source, cmd.command_id)
            result = CommandResult("failed", f"adapter error: {exc}")

        if result.status == "accepted":
            current = await self._advance(cmd.command_id, CommandStatus.ACCEPTED, detail=result.detail)
            if current.status is CommandStatus.ACCEPTED:
                state = device.states.get(cmd.capability)
                if (
                    state is not None
                    and state.availability is Availability.ONLINE
                    and values_match(expected, state.value)
                ):
                    # HA only emits state_changed on change, so an idempotent command would
                    # otherwise time out as unconfirmed (documented deviation, BUILD-NOTES).
                    await self._advance(
                        cmd.command_id, CommandStatus.CONFIRMED, detail="already in requested state"
                    )
                    self._forget(cmd.command_id)
                else:
                    self._start_watchdog(cmd.command_id)
        else:
            terminal = (
                CommandStatus.REJECTED if result.status == "rejected" else CommandStatus.FAILED
            )
            await self._advance(
                cmd.command_id, terminal, detail=result.detail, code=f"adapter_{result.status}"
            )
            self._forget(cmd.command_id)
        return self._records[cmd.command_id].copy()

    async def on_event(self, event: NormalizedEvent) -> None:
        """Bus handler: a state event that matches a pending command confirms it."""
        for command_id, pending in list(self._pending.items()):
            if (
                pending.device_id == event.device_id
                and pending.capability == event.capability
                and event.availability is Availability.ONLINE
                and values_match(pending.expected, event.value)
            ):
                await self._advance(
                    command_id, CommandStatus.CONFIRMED, detail="state change observed"
                )
                waiter = self._confirm_events.get(command_id)
                self._forget(command_id)
                if waiter is not None:
                    waiter.set()

    def _forget(self, command_id: str) -> None:
        self._pending.pop(command_id, None)
        self._confirm_events.pop(command_id, None)

    def _start_watchdog(self, command_id: str) -> None:
        waiter = self._confirm_events.get(command_id)
        if waiter is None:
            return
        task = asyncio.create_task(self._watch(command_id, waiter))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _watch(self, command_id: str, waiter: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(waiter.wait(), self._settings.confirm_timeout)
        except TimeoutError:
            await self._advance(
                command_id,
                CommandStatus.UNCONFIRMED,
                detail="no confirming state change before the timeout",
                code="timeout",
            )
        finally:
            self._forget(command_id)

    async def _advance(
        self,
        command_id: str,
        status: CommandStatus,
        *,
        detail: str | None = None,
        code: str | None = None,
    ) -> CommandRecord:
        async with self._cmd_lock:
            record = self._records[command_id]
            if not _can_move(record.status, status):
                return record.copy()
            record.status = status
            record.updated_at = self._clock()
            if detail is not None:
                record.detail = detail
            if code is not None:
                record.code = code
            snapshot = record.copy()
            await self._persist(snapshot)
        await self._notify(snapshot)
        return snapshot

    async def _persist(self, record: CommandRecord) -> None:
        async with self._store.transaction() as tx:
            await tx.commands.save(record)

    async def _notify(self, record: CommandRecord) -> None:
        for listener in list(self._listeners):
            try:
                await listener(record.copy())
            except Exception:
                log.exception("command listener failed for %s", record.command_id)

    async def settle(self) -> None:
        """Wait for outstanding confirmation watchdogs (tests, graceful shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*list(self._tasks), return_exceptions=True)
