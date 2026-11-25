"""Composition root: wires the modules together (no web framework, no ORM imports).

Startup order follows the PDF's 4.3: load devices and state, start adapters, start engines
(restore security mode and rules), resume the sync worker. ``alembic upgrade head`` runs
before the process starts (Dockerfile CMD).
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .cloud.sync import CloudSyncEngine, SyncSettings
from .cloud.transport import CloudTransport
from .domain.automations.engine import AutomationEngine
from .domain.bus import EventBus
from .domain.contracts import (
    AVAILABILITY_CAPABILITY,
    Availability,
    NormalizedEvent,
    new_id,
    to_iso,
    utcnow,
)
from .domain.devices.manager import CommandSettings, DeviceManager
from .domain.events.manager import EventManager
from .domain.outbox import OutboxPolicy
from .domain.security.engine import SecurityEngine
from .domain.security.models import SecurityStatus
from .integrations.base import DeviceAdapter
from .integrations.simulator.adapter import SimulatorAdapter
from .live import LiveHub
from .persistence.ports import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    controller_id: str = "local-dev-controller"
    command_dispatch_timeout: float = 5.0
    command_confirm_timeout: float = 10.0
    siren_max_attempts: int = 2
    enable_simulator: bool = False  # development and tests only
    simulator_latency: float = 0.0
    sync: SyncSettings = field(default_factory=SyncSettings)


def status_payload(status: SecurityStatus) -> dict[str, Any]:
    return {
        "mode": status.mode,
        "armed": status.armed,
        "alarm_state": status.alarm_state,
        "degraded": status.degraded,
        "degraded_reasons": list(status.degraded_reasons),
        "updated_at": to_iso(status.updated_at),
    }


class Runtime:
    def __init__(
        self,
        store: Store,
        config: RuntimeConfig | None = None,
        *,
        adapters: Sequence[DeviceAdapter] = (),
        cloud: CloudTransport | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.config = config or RuntimeConfig()
        self.store = store
        self.clock = clock
        self.bus = EventBus()
        self.live = LiveHub()
        self.outbox = OutboxPolicy(enabled=cloud is not None)  # outbox only if cloud is configured
        self.devices = DeviceManager(
            store,
            settings=CommandSettings(self.config.command_dispatch_timeout,
                                     self.config.command_confirm_timeout),
            clock=clock,
        )
        self.events = EventManager(store, self.devices, self.bus, self.outbox, clock=clock)
        self.security = SecurityEngine(
            store, self.devices, self.outbox, clock=clock,
            siren_max_attempts=self.config.siren_max_attempts, on_change=self._security_changed,
        )
        self.automations = AutomationEngine(
            store, self.devices, mode_provider=lambda: self.security.mode, clock=clock
        )
        self.sync: CloudSyncEngine | None = (
            CloudSyncEngine(store, self.devices, cloud, self.outbox,
                            controller_id=self.config.controller_id,
                            settings=self.config.sync, clock=clock)
            if cloud is not None else None
        )
        self.simulator: SimulatorAdapter | None = (
            SimulatorAdapter(self.devices.register, clock=clock, latency=self.config.simulator_latency)
            if self.config.enable_simulator else None
        )
        self.adapters: list[DeviceAdapter] = ([self.simulator] if self.simulator else []) + list(adapters)

        # Dispatch order matters: confirm commands first, then decide, then push to the tablet.
        self.bus.subscribe("devices", self.devices.on_event)
        self.bus.subscribe("security", self.security.on_event)
        self.bus.subscribe("automations", self.automations.on_event)
        self.bus.subscribe("live", self.live.on_event)
        self.devices.add_command_listener(self.security.on_command_update)
        self.devices.add_command_listener(self.live.on_command)
        self._started = False

    def _security_changed(self, status: SecurityStatus) -> None:
        self.live.publish("security", status_payload(status))

    async def on_connection_change(self, source: str, connected: bool) -> None:
        """An adapter's upstream came or went. A lost link makes its devices unavailable."""
        self.devices.set_source_connected(source, connected)
        if connected:
            self._security_changed(self.security.status())
            return
        for device in self.devices.by_source(source):
            if device.availability.value != "offline":
                await self.events.ingest(NormalizedEvent(
                    event_id=new_id(), device_id=device.id, capability=AVAILABILITY_CAPABILITY,
                    value="offline", source=source, timestamp=self.clock(),
                    availability=Availability.OFFLINE))
        self._security_changed(self.security.status())

    async def start(self) -> None:
        if self._started:
            return
        await self.devices.load()
        for adapter in self.adapters:
            self.devices.register_adapter(adapter)
        if self.simulator is not None:
            for device in self.devices.by_source("simulator"):
                self.simulator.restore(device)
        await self.security.start()
        await self.automations.start()
        for adapter in self.adapters:
            try:
                await adapter.start(self.events.ingest_adapter_event, self.on_connection_change)
            except Exception:
                log.exception("adapter %s failed to start", adapter.source)
                await self.on_connection_change(adapter.source, False)
        await self.security.resume()
        if self.sync is not None:
            await self.sync.start()
        self._started = True

    async def stop(self) -> None:
        if self.sync is not None:
            await self.sync.stop()
        for adapter in self.adapters:
            await adapter.stop()
        await self.devices.stop()
        self._started = False

    async def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "controller_id": self.config.controller_id,
            "store": await self.store.ping(),
            "adapters": {a.source: self.devices.source_connected(a.source) for a in self.adapters},
        }
