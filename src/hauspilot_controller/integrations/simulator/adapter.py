"""Simulator adapter: virtual devices behind the same interface as real hardware.

Drives every test until Home Assistant arrives at M6 (Handoff §6). Catalogue: door/window,
motion, temperature, light, thermostat, siren, smart plug, camera status. Fault injection:
disconnect (T08), failing / ignored commands (T11), replayed events (T07).
SECURITY: the simulator routes are unauthenticated and must never run on a customer network.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime
from typing import Any

from ...domain.capabilities import KINDS
from ...domain.contracts import (
    AVAILABILITY_CAPABILITY,
    AdapterCommand,
    AdapterEvent,
    Availability,
    CommandResult,
    IngestResult,
    new_id,
    utcnow,
)
from ...domain.devices.models import DeviceRecord, DeviceSpec
from ...domain.errors import DeviceKindConflict, DeviceNotFound
from ..base import ConnectionListener, EmitEvent

log = logging.getLogger(__name__)

DEFAULT_STATES: dict[str, dict[str, Any]] = {
    "door_sensor": {"contact": "closed"},
    "motion_sensor": {"motion": "clear"},
    "temperature_sensor": {"temperature": 20.0},
    "light": {"power": "off", "brightness": 100},
    "smart_plug": {"power": "off"},
    "thermostat": {"temperature": 20.0, "setpoint": 21.0},
    "siren": {"alarm": "idle"},
    "camera": {"status": "idle"},
}

_FIXED_ACTIONS = {
    ("door_sensor", "open"): ("contact", "open"),
    ("door_sensor", "close"): ("contact", "closed"),
    ("motion_sensor", "trigger"): ("motion", "detected"),
    ("motion_sensor", "clear"): ("motion", "clear"),
    ("siren", "activate"): ("alarm", "active"),
    ("siren", "deactivate"): ("alarm", "idle"),
}
FAULTS = ("fail_commands", "ignore_commands")


class _Virtual:
    def __init__(self, device_id: str, kind: str, states: dict[str, Any] | None = None) -> None:
        self.id = device_id
        self.kind = kind
        self.states: dict[str, Any] = dict(DEFAULT_STATES[kind])
        if states:
            self.states.update(states)
        self.online = True
        self.faults: set[str] = set()
        self.last_event: AdapterEvent | None = None


def _physical_change(kind: str, action: str, value: Any) -> tuple[str, Any]:
    if (kind, action) in _FIXED_ACTIONS:
        return _FIXED_ACTIONS[(kind, action)]
    if action == "set_temperature" and kind in ("temperature_sensor", "thermostat"):
        change = ("temperature", value)
    elif action == "switch" and kind in ("light", "smart_plug"):
        change = ("power", value)
    elif action == "setpoint" and kind == "thermostat":
        change = ("setpoint", value)
    else:
        raise ValueError(f"action {action!r} is not available for a {kind}")
    cap = KINDS[kind].capability(change[0])
    if value is None or cap is None or not cap.accepts(value):
        raise ValueError(f"invalid value {value!r} for {change[0]}")
    return change


def _command_effect(cmd: AdapterCommand) -> tuple[str, Any] | None:
    table = {
        ("power", "turn_on"): ("power", "on"),
        ("power", "turn_off"): ("power", "off"),
        ("alarm", "activate"): ("alarm", "active"),
        ("alarm", "deactivate"): ("alarm", "idle"),
    }
    if (cmd.capability, cmd.action) in table:
        return table[(cmd.capability, cmd.action)]
    if cmd.action == "set" and cmd.capability in ("brightness", "setpoint"):
        return cmd.capability, cmd.value
    return None


class SimulatorAdapter:
    source = "simulator"

    def __init__(
        self,
        register_device: Callable[[DeviceSpec], Awaitable[DeviceRecord]],
        *,
        clock: Callable[[], datetime] = utcnow,
        latency: float = 0.0,
    ) -> None:
        self._register = register_device
        self._clock = clock
        self.latency = latency  # seconds between "command accepted" and "state changed"
        self._devices: dict[str, _Virtual] = {}
        self._emit: EmitEvent | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # ---------------------------------------------------------------- adapter interface
    async def start(
        self, emit: EmitEvent, on_connection_change: ConnectionListener | None = None
    ) -> None:
        self._emit = emit
        if on_connection_change is not None:
            await on_connection_change(self.source, True)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*list(self._tasks), return_exceptions=True)
        self._emit = None

    async def send_command(self, cmd: AdapterCommand) -> CommandResult:
        dev = self._devices.get(cmd.external_id)
        if dev is None:
            return CommandResult("rejected", f"unknown simulated device {cmd.external_id!r}")
        if not dev.online:
            return CommandResult("failed", "device is offline")
        if "fail_commands" in dev.faults:
            return CommandResult("failed", "injected failure")
        effect = _command_effect(cmd)
        if effect is None:
            return CommandResult("rejected", f"unsupported command {cmd.capability}/{cmd.action}")
        if "ignore_commands" in dev.faults:
            return CommandResult("accepted", "accepted but ignored (injected fault)")
        self._spawn(self._apply_command(dev, *effect))
        return CommandResult("accepted")

    async def snapshot(self) -> list[AdapterEvent]:
        return [
            AdapterEvent(self.source, d.id, cap, value, self._clock(), initial=True)
            for d in self._devices.values()
            for cap, value in d.states.items()
        ]

    # ---------------------------------------------------------------- simulator API
    def restore(self, device: DeviceRecord) -> None:
        """Rebuild a virtual device from the persisted registry after a restart."""
        if device.kind not in DEFAULT_STATES or device.id in self._devices:
            return
        known = {cap: s.value for cap, s in device.states.items() if s.value is not None}
        virtual = _Virtual(device.id, device.kind, known)
        self._devices[device.id] = virtual

    async def ensure_device(
        self, device_id: str, kind: str, *, name: str | None = None, announce: bool = False
    ) -> bool:
        """Create the virtual device (and register it) if missing. Returns True if created.
        ``announce`` emits the initial state like a device that has just joined."""
        existing = self._devices.get(device_id)
        if existing is not None:
            if existing.kind != kind:
                raise DeviceKindConflict(f"{device_id} is a {existing.kind}, not a {kind}")
            return False
        if kind not in DEFAULT_STATES:
            from ...domain.errors import UnknownKind

            raise UnknownKind(f"unknown device kind {kind!r}")
        await self._register(DeviceSpec(id=device_id, kind=kind, name=name, external_id=device_id))
        virtual = _Virtual(device_id, kind)
        self._devices[device_id] = virtual
        if announce:
            for cap, value in list(virtual.states.items()):
                await self._send(virtual, cap, value)
        return True

    def kind_of(self, device_id: str) -> str | None:
        dev = self._devices.get(device_id)
        return dev.kind if dev else None

    def _require(self, device_id: str) -> _Virtual:
        dev = self._devices.get(device_id)
        if dev is None:
            raise DeviceNotFound(device_id)
        return dev

    async def act(self, device_id: str, action: str, value: Any = None) -> IngestResult:
        """Something happens in the physical world (door opens, motion, switch flipped...)."""
        dev = self._require(device_id)
        if action == "disconnect":
            dev.online = False
            return await self._send(dev, AVAILABILITY_CAPABILITY, "offline", Availability.OFFLINE)
        if action == "reconnect":
            dev.online = True
            result = await self._send(dev, AVAILABILITY_CAPABILITY, "online")
            for cap, state in list(dev.states.items()):  # a rejoining device reports its state
                await self._send(dev, cap, state)
            return result
        if action == "replay":
            return await self.replay_last(device_id)
        capability, new_value = _physical_change(dev.kind, action, value)
        dev.states[capability] = new_value
        return await self._send(dev, capability, new_value)

    async def replay_last(self, device_id: str) -> IngestResult:
        """Re-deliver the last event with the SAME event_id (test T07)."""
        dev = self._require(device_id)
        if dev.last_event is None or self._emit is None:
            raise ValueError("nothing to replay")
        return await self._emit(dev.last_event)

    def set_fault(self, device_id: str, fault: str, enabled: bool = True) -> None:
        if fault not in FAULTS:
            raise ValueError(f"unknown fault {fault!r}; choose from {FAULTS}")
        dev = self._require(device_id)
        dev.faults.add(fault) if enabled else dev.faults.discard(fault)

    async def settle(self) -> None:
        """Wait until every scheduled state change has been delivered (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ---------------------------------------------------------------- internals
    async def _send(
        self,
        dev: _Virtual,
        capability: str,
        value: Any,
        availability: Availability = Availability.ONLINE,
    ) -> IngestResult:
        if self._emit is None:
            raise RuntimeError("simulator adapter is not started")
        event = AdapterEvent(
            self.source, dev.id, capability, value, self._clock(), availability, new_id()
        )
        dev.last_event = event
        return await self._emit(event)

    async def _apply_command(self, dev: _Virtual, capability: str, value: Any) -> None:
        if self.latency:
            await asyncio.sleep(self.latency)
        if not dev.online:
            return
        dev.states[capability] = value
        await self._send(dev, capability, value)

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_log_task_failure)


def _log_task_failure(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("simulator task failed", exc_info=task.exception())
