"""Event Manager: the single entry point for every normalised event (Handoff §3).

validate -> de-duplicate -> persist (event + state + outbox row, ONE transaction) ->
only then dispatch. Nothing is dispatched or acknowledged before it is durable
(docs/02 §6, Handoff §5).
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from ..bus import EventBus
from ..capabilities import KINDS, event_type_for
from ..contracts import (
    AVAILABILITY_CAPABILITY,
    SCHEMA_VERSION,
    AdapterEvent,
    Availability,
    IngestResult,
    NormalizedEvent,
    ensure_utc,
    new_id,
    utcnow,
)
from ..devices.manager import DeviceManager
from ..outbox import OutboxPolicy

if TYPE_CHECKING:
    from ...persistence.ports import Store

from ...persistence.records import StoredEvent

log = logging.getLogger(__name__)


class EventManager:
    def __init__(
        self,
        store: Store,
        devices: DeviceManager,
        bus: EventBus,
        outbox: OutboxPolicy,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._store = store
        self._devices = devices
        self._bus = bus
        self._outbox = outbox
        self._clock = clock

    async def ingest_adapter_event(self, event: AdapterEvent) -> IngestResult:
        """Map the adapter's external id to the stable device_id, then ingest."""
        event_id = event.event_id or new_id()
        device_id = self._devices.resolve(event.source, event.external_id)
        if device_id is None:
            return IngestResult(
                "rejected", event_id, f"unknown external id {event.external_id!r} ({event.source})"
            )
        return await self.ingest(
            NormalizedEvent(
                event_id=event_id,
                device_id=device_id,
                capability=event.capability,
                value=event.value,
                source=event.source,
                timestamp=ensure_utc(event.timestamp),
                availability=event.availability,
            ),
            initial=event.initial,
        )

    def _validate(self, event: NormalizedEvent) -> str | None:
        if event.schema_version != SCHEMA_VERSION:
            return f"unsupported schema_version {event.schema_version}"
        device = self._devices.get(event.device_id)
        if device is None:
            return f"unknown device {event.device_id!r}"
        if event.timestamp.tzinfo is None:
            return "timestamp must be timezone-aware (UTC)"
        if event.source != device.integration_source:
            return f"source {event.source!r} does not match {device.integration_source!r}"
        if event.capability == AVAILABILITY_CAPABILITY:
            if event.value not in {a.value for a in Availability}:
                return f"invalid availability {event.value!r}"
            return None
        cap = KINDS[device.kind].capability(event.capability)
        if cap is None or event.capability not in device.capabilities:
            return f"{device.id} does not support capability {event.capability!r}"
        if not cap.accepts(event.value):
            return f"invalid value {event.value!r} for {event.capability}"
        return None

    async def ingest(self, event: NormalizedEvent, *, initial: bool = False) -> IngestResult:
        reason = self._validate(event)
        if reason is not None:
            log.debug("rejected event %s: %s", event.event_id, reason)
            return IngestResult("rejected", event.event_id, reason)
        wrote_outbox = False
        async with self._store.transaction() as tx:
            if await tx.events.exists(event.event_id):
                return IngestResult("duplicate", event.event_id)  # replay: no second action (T07)
            evaluation = self._devices.evaluate(event)  # under the write lock: ordering is safe
            if initial and not evaluation.changed:
                return IngestResult("unchanged", event.event_id)
            await tx.events.add(
                StoredEvent(
                    id=event.event_id,
                    device_id=event.device_id,
                    event_type=event_type_for(event.capability, event.value),
                    occurred_at=event.timestamp,
                    capability=event.capability,
                    value=event.value,
                    source=event.source,
                    availability=event.availability.value,
                    schema_version=event.schema_version,
                )
            )
            # A snapshot (``initial``) is authoritative for *now*, whatever last_updated says:
            # without this, a device made unavailable by a link loss would stay stuck offline
            # when the re-imported state carries an older timestamp than our last event.
            applied = evaluation.newer or initial
            if applied:
                await tx.devices.apply_update(evaluation.update)
            if self._outbox.enabled:
                await tx.outbox.add(
                    self._outbox.row("device_events", event.event_id, event.to_dict(), self._clock())
                )
                wrote_outbox = True
        # ---- committed: from here the event is durable ----
        if applied:
            self._devices.apply_update(evaluation.update)  # synchronous: no interleaving
        if wrote_outbox:
            self._outbox.wake()
        if not applied:
            return IngestResult("stale", event.event_id, "older than the current state")
        await self._bus.publish(event)
        return IngestResult("persisted", event.event_id)
