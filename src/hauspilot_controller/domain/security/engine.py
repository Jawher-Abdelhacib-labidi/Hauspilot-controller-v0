"""Security Engine: deterministic local alarm logic (Handoff §3, §7, §12).

No AI and no cloud dependency: every decision here is made from local events, so a WAN or
cloud outage cannot stop it (tests T03, T05). PROPOSED defaults (open questions in the PDF's
5.7): direct transitions between armed modes are allowed, arming while the alarm is
triggered is refused, there are no entry/exit delays, and a triggered alarm is restored and
re-sounded after a restart.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ...persistence.records import SecurityConfiguration, SecurityEventRecord
from ..auth import Permission, Principal
from ..contracts import (
    AVAILABILITY_CAPABILITY,
    Availability,
    Command,
    CommandRecord,
    CommandStatus,
    NormalizedEvent,
    new_id,
    to_iso,
    utcnow,
)
from ..devices.manager import DeviceManager
from ..devices.models import DeviceRecord
from ..errors import PermissionDenied, SecurityStateError
from ..outbox import OutboxPolicy
from .models import DEFAULT_POLICIES, AlarmState, SecurityMode, SecurityStatus

if TYPE_CHECKING:
    from ...persistence.ports import Store

log = logging.getLogger(__name__)
_OK = (CommandStatus.ACCEPTED, CommandStatus.CONFIRMED)
ENGINE = "security_engine"


class SecurityEngine:
    def __init__(
        self,
        store: Store,
        devices: DeviceManager,
        outbox: OutboxPolicy,
        *,
        clock: Callable[[], datetime] = utcnow,
        siren_max_attempts: int = 2,
        on_change: Callable[[SecurityStatus], None] | None = None,
    ) -> None:
        self._store = store
        self._devices = devices
        self._outbox = outbox
        self._clock = clock
        self._max_attempts = max(1, siren_max_attempts)
        self._on_change = on_change
        self._mode = SecurityMode.DISARMED
        self._alarm = AlarmState.IDLE
        self._policies: dict[str, list[dict[str, str]]] = copy.deepcopy(DEFAULT_POLICIES)
        self._updated_at = clock()
        self._siren_fault = False
        self._lock = asyncio.Lock()
        self._seen: deque[str] = deque(maxlen=512)  # second line of defence for T07

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        async with self._store.read() as tx:
            config = await tx.security.load_configuration()
        if config is None:
            await self._commit(config_changed=True, events=[])
            return
        self._mode = SecurityMode(config.mode)
        self._alarm = AlarmState(config.alarm_state)
        self._policies = config.sensor_policies or copy.deepcopy(DEFAULT_POLICIES)
        self._updated_at = config.updated_at

    async def resume(self) -> None:
        """Call after the adapters are up: a triggered alarm survives a restart."""
        if self._alarm is AlarmState.TRIGGERED:
            await self._sound_sirens(source_event_id=None)

    # ------------------------------------------------------------------ queries
    @property
    def mode(self) -> str:
        return self._mode.value

    @property
    def policies(self) -> dict[str, list[dict[str, str]]]:
        return copy.deepcopy(self._policies)

    def status(self) -> SecurityStatus:
        reasons = tuple(self._degraded_reasons())
        return SecurityStatus(
            mode=self._mode.value,
            armed=self._mode is not SecurityMode.DISARMED,
            alarm_state=self._alarm.value,
            degraded=bool(reasons),
            degraded_reasons=reasons,
            updated_at=self._updated_at,
        )

    async def recent_events(self, limit: int = 100) -> list[SecurityEventRecord]:
        async with self._store.read() as tx:
            return await tx.security.recent_events(limit)

    def _relevant(self, device: DeviceRecord) -> bool:
        if self._mode is SecurityMode.DISARMED:
            triggers = [t for ts in self._policies.values() for t in ts]
        else:
            triggers = self._policies.get(self._mode.value, [])
        return any(t.get("kind") == device.kind or t.get("device_id") == device.id for t in triggers)

    def _degraded_reasons(self) -> list[str]:
        reasons = [
            f"sensor_unavailable:{d.id}"
            for d in self._devices.devices()
            if d.kind != "siren" and self._relevant(d) and d.availability is not Availability.ONLINE
        ]
        sirens = self._devices.by_kind("siren")
        if not any(s.availability is Availability.ONLINE for s in sirens):
            reasons.append("siren_unavailable")
        if self._siren_fault:
            reasons.append("siren_command_failed")
        reasons += [f"adapter_unavailable:{s}" for s in self._devices.sources_down()]
        return reasons

    # ------------------------------------------------------------------ commands
    async def arm(self, mode: SecurityMode, principal: Principal) -> SecurityStatus:
        if mode is SecurityMode.DISARMED:
            raise ValueError("use disarm() to disarm")
        if not principal.can(Permission.ARM):
            await self._deny("unauthorized_arm", principal)
            raise PermissionDenied(f"{principal.subject} may not arm")
        async with self._lock:
            if self._alarm is AlarmState.TRIGGERED:
                raise SecurityStateError("the alarm is triggered: disarm first")
            previous, self._mode = self._mode, mode
            await self._commit(
                config_changed=True,
                events=[self._event("mode_changed", actor=principal.subject,
                                    detail={"from": previous.value, "to": mode.value})],
            )
        return self.status()

    async def disarm(self, principal: Principal) -> SecurityStatus:
        if not principal.can(Permission.DISARM):
            await self._deny("unauthorized_disarm", principal)
            raise PermissionDenied(f"{principal.subject} may not disarm")
        async with self._lock:
            was_triggered = self._alarm is AlarmState.TRIGGERED
            previous, self._mode = self._mode, SecurityMode.DISARMED
            self._alarm = AlarmState.IDLE
            self._siren_fault = False
            events = [self._event("mode_changed", actor=principal.subject,
                                  detail={"from": previous.value, "to": "disarmed"})]
            if was_triggered:
                events.append(self._event("alarm_cleared", actor=principal.subject))
            await self._commit(config_changed=True, events=events)
        await self._silence_sirens(was_triggered)
        return self.status()

    async def set_policies(self, policies: dict[str, list[dict[str, str]]]) -> None:
        """Configurable sensor policies (programmatic for now; an API is still to design)."""
        for mode, triggers in policies.items():
            if mode not in {m.value for m in SecurityMode} - {"disarmed"}:
                raise ValueError(f"unknown mode {mode!r}")
            for t in triggers:
                if not (t.get("kind") or t.get("device_id")) or "capability" not in t or "value" not in t:
                    raise ValueError(f"trigger {t!r} needs kind|device_id, capability and value")
        async with self._lock:
            self._policies = copy.deepcopy(policies)
            await self._commit(config_changed=True, events=[])

    # ------------------------------------------------------------------ event handling
    async def on_event(self, event: NormalizedEvent) -> None:
        if event.capability == AVAILABILITY_CAPABILITY:
            self._publish()  # degraded protection must be visible, never hidden
            return
        if event.availability is not Availability.ONLINE:
            return
        if self._mode is SecurityMode.DISARMED or self._alarm is AlarmState.TRIGGERED:
            return
        if event.event_id in self._seen:
            return
        self._seen.append(event.event_id)
        device = self._devices.get(event.device_id)
        if device is None:
            return
        for t in self._policies.get(self._mode.value, []):
            if (
                t.get("device_id") in (None, device.id)
                and t.get("kind") in (None, device.kind)
                and t["capability"] == event.capability
                and t["value"] == event.value
            ):
                await self._trigger(event, device)
                return

    async def _trigger(self, event: NormalizedEvent, device: DeviceRecord) -> None:
        async with self._lock:
            if self._alarm is AlarmState.TRIGGERED or self._mode is SecurityMode.DISARMED:
                return
            self._alarm = AlarmState.TRIGGERED
            await self._commit(
                config_changed=True,
                events=[self._event("intrusion", device_id=device.id, source_event_id=event.event_id,
                                    detail={"mode": self._mode.value, "capability": event.capability,
                                            "value": event.value})],
            )
        await self._sound_sirens(source_event_id=event.event_id)

    async def on_command_update(self, record: CommandRecord) -> None:
        """Command listener: a siren command that is never confirmed is a degraded alarm."""
        if record.requested_by != ENGINE or record.capability != "alarm":
            return
        if record.action == "activate":
            if record.status is CommandStatus.UNCONFIRMED:
                self._siren_fault = True
                await self._commit(config_changed=False, events=[self._event(
                    "siren_unconfirmed", device_id=record.device_id,
                    detail={"command_id": record.command_id})])
            elif record.status is CommandStatus.CONFIRMED and self._siren_fault:
                self._siren_fault = False
                self._publish()

    # ------------------------------------------------------------------ sirens
    async def _sound_sirens(self, *, source_event_id: str | None) -> None:
        sirens = self._devices.by_kind("siren")
        if not sirens:
            self._siren_fault = True
            await self._commit(config_changed=False, events=[self._event(
                "siren_failed", source_event_id=source_event_id,
                detail={"reason": "no siren is registered"})])
            return
        for siren in sirens:
            record: CommandRecord | None = None
            attempts = 0
            while attempts < self._max_attempts:
                attempts += 1
                record = await self._devices.submit_command(
                    Command(new_id(), siren.id, "alarm", "activate", ENGINE))
                if record.status in _OK:
                    break
            if record is not None and record.status not in _OK:
                self._siren_fault = True  # recorded and reported (T11), never hidden
                await self._commit(config_changed=False, events=[self._event(
                    "siren_failed", device_id=siren.id, source_event_id=source_event_id,
                    detail={"status": record.status.value, "code": record.code,
                            "detail": record.detail, "attempts": attempts})])

    async def _silence_sirens(self, was_triggered: bool) -> None:
        for siren in self._devices.by_kind("siren"):
            state = siren.states.get("alarm")
            if not (was_triggered or (state is not None and state.value == "active")):
                continue
            record = await self._devices.submit_command(
                Command(new_id(), siren.id, "alarm", "deactivate", ENGINE))
            if record.status not in _OK:
                self._siren_fault = True
                await self._commit(config_changed=False, events=[self._event(
                    "siren_failed", device_id=siren.id,
                    detail={"action": "deactivate", "status": record.status.value,
                            "code": record.code})])

    # ------------------------------------------------------------------ persistence
    def _event(self, type_: str, *, device_id: str | None = None, source_event_id: str | None = None,
               actor: str | None = None, detail: dict[str, Any] | None = None) -> SecurityEventRecord:
        return SecurityEventRecord(
            id=new_id(), type=type_, mode=self._mode.value, occurred_at=self._clock(),
            device_id=device_id, source_event_id=source_event_id, actor=actor, detail=detail or {})

    async def _deny(self, type_: str, principal: Principal) -> None:
        await self._commit(config_changed=False, events=[
            self._event(type_, actor=principal.subject, detail={"roles": sorted(principal.roles)})])

    async def _commit(self, *, config_changed: bool, events: list[SecurityEventRecord]) -> None:
        now = self._clock()
        if config_changed:
            self._updated_at = now
        async with self._store.transaction() as tx:
            if config_changed:
                await tx.security.save_configuration(SecurityConfiguration(
                    self._mode.value, self._alarm.value, copy.deepcopy(self._policies), now))
            for e in events:
                await tx.security.add_event(e)
                if self._outbox.enabled:
                    await tx.outbox.add(self._outbox.row("security_events", e.id, {
                        "event_id": e.id, "schema_version": 1, "type": e.type, "mode": e.mode,
                        "device_id": e.device_id, "source_event_id": e.source_event_id,
                        "actor": e.actor, "detail": e.detail, "timestamp": to_iso(e.occurred_at),
                    }, now))
        if events and self._outbox.enabled:
            self._outbox.wake()
        self._publish()

    def _publish(self) -> None:
        if self._on_change is not None:
            self._on_change(self.status())
