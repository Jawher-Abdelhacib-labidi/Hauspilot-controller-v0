"""Cloud Sync Engine: durable controller-to-cloud delivery (Handoff §3, §8; docs/02 §6-7).

* The controller always initiates; the cloud never connects in (IF-5).
* Events leave through the ``sync_outbox``: at-least-once delivery, idempotent by event_id on
  the cloud side, so retries give exactly-once *effects*.
* Failures use exponential backoff; pending rows survive a restart (test T10); the cloud
  being down never blocks local decisions (tests T05, T06).
* Cloud commands must carry ``expires_at``; replays are ignored by command_id.
"""
from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..domain.contracts import SCHEMA_VERSION, Command, from_iso, new_id, to_iso, utcnow
from ..domain.devices.manager import DeviceManager
from ..domain.outbox import OutboxPolicy
from ..persistence.records import OUTBOX_DELIVERED, OUTBOX_IN_FLIGHT, OUTBOX_PENDING, OUTBOX_REJECTED
from .transport import CloudTransport, TransportError

if TYPE_CHECKING:
    from ..persistence.ports import Store, Transaction

log = logging.getLogger(__name__)
CHECKPOINT_STREAM = "events"


@dataclass(frozen=True, slots=True)
class SyncSettings:
    batch_size: int = 100
    interval: float = 5.0  # idle poll period (seconds); new outbox rows wake the worker at once
    backoff_base: float = 2.0
    backoff_max: float = 300.0
    retention: timedelta = timedelta(days=7)  # delivered rows are pruned after this (D14)
    poll_commands: bool = True


@dataclass(slots=True)
class SyncReport:
    sent: int = 0
    delivered: int = 0
    rejected: int = 0
    failed: int = 0
    error: str | None = None


class CloudSyncEngine:
    def __init__(
        self,
        store: Store,
        devices: DeviceManager,
        transport: CloudTransport,
        outbox: OutboxPolicy,
        *,
        controller_id: str,
        settings: SyncSettings | None = None,
        clock: Callable[[], datetime] = utcnow,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._store = store
        self._devices = devices
        self._transport = transport
        self._outbox = outbox
        self._controller_id = controller_id
        self._settings = settings or SyncSettings()
        self._clock = clock
        self._rng = rng
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ lifecycle
    async def recover(self) -> int:
        """Rows left 'in flight' by a crash go back to pending (test T10)."""
        async with self._store.transaction() as tx:
            return await tx.outbox.reset_in_flight()

    async def start(self) -> None:
        await self.recover()
        self._outbox.set_waker(self.wake)
        self._task = asyncio.create_task(self._run(), name="cloud-sync")

    async def stop(self) -> None:
        self._outbox.set_waker(None)
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._transport.aclose()

    def wake(self) -> None:
        self._wake.set()

    # ------------------------------------------------------------------ delivery
    def _backoff(self, attempts: int) -> float:
        s = self._settings
        delay = min(s.backoff_max, s.backoff_base * 2 ** max(0, attempts - 1))
        return min(s.backoff_max, delay * (1 + (self._rng() - 0.5) * 0.4))

    async def sync_once(self) -> SyncReport:
        """Send one batch of due outbox rows. Never raises for network problems."""
        report = SyncReport()
        now = self._clock()
        async with self._store.transaction() as tx:
            rows = await tx.outbox.due(now, self._settings.batch_size)
            for row in rows:
                row.status = OUTBOX_IN_FLIGHT
                row.attempts += 1
            if rows:
                await tx.outbox.update(rows)
        if not rows:
            return report
        report.sent = len(rows)
        body = {
            "schema_version": SCHEMA_VERSION,
            "controller_id": self._controller_id,
            "batch_id": new_id(),
            "sent_at": to_iso(now),
            "events": [{"event_id": r.event_id, "stream": r.stream, "payload": r.payload} for r in rows],
        }
        error: str | None = None
        accepted: set[str] = set()
        rejected: dict[str, str] = {}
        try:
            response = await self._transport.post_events(body)
            if response.status_code == 200:
                accepted = set(response.accepted)
                rejected = dict(response.rejected)
            else:
                error = f"cloud answered HTTP {response.status_code}"
        except TransportError as exc:
            error = str(exc) or "transport error"
        except Exception as exc:  # a bug in the transport must not kill the worker
            log.exception("unexpected transport failure")
            error = f"unexpected: {exc}"
        done = self._clock()
        for row in rows:
            if row.event_id in accepted:
                row.status, row.delivered_at, row.last_error = OUTBOX_DELIVERED, done, None
                report.delivered += 1
            elif row.event_id in rejected:
                row.status, row.last_error = OUTBOX_REJECTED, rejected[row.event_id]
                report.rejected += 1
            else:  # failed or not acknowledged (partial ACK): retry later with backoff
                row.status = OUTBOX_PENDING
                row.last_error = error or "not acknowledged"
                row.next_attempt_at = done + timedelta(seconds=self._backoff(row.attempts))
                report.failed += 1
        async with self._store.transaction() as tx:
            await tx.outbox.update(rows)
            await self._advance_checkpoint(tx, done)
            if report.delivered:
                await tx.outbox.prune_delivered(done - self._settings.retention)
        report.error = error
        if error:
            log.warning("cloud sync failed (%s); %d row(s) will be retried", error, report.failed)
        return report

    async def _advance_checkpoint(self, tx: Transaction, now: datetime) -> None:
        """Checkpoint = highest outbox id such that everything up to it is settled."""
        lowest_open = await tx.outbox.min_open_id()
        last = (lowest_open - 1) if lowest_open is not None else await tx.outbox.max_id()
        if last is not None:
            await tx.outbox.save_checkpoint(CHECKPOINT_STREAM, last, now)

    # ------------------------------------------------------------------ cloud commands
    @staticmethod
    def _parse_command(item: dict[str, Any]) -> Command:
        try:
            if not item.get("expires_at"):
                raise ValueError("cloud commands must carry expires_at")
            return Command(
                command_id=str(item["command_id"]),
                device_id=str(item["device_id"]),
                capability=str(item["capability"]),
                action=str(item["action"]),
                requested_by="cloud",
                value=item.get("value"),
                expires_at=from_iso(item["expires_at"]),
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"malformed cloud command: missing {exc}") from exc

    async def poll_commands(self) -> int:
        """Poll for cloud commands and run them through the normal command path. Expired
        commands are recorded as ``expired``; a replayed command_id is a no-op."""
        try:
            items = await self._transport.pending_commands()
        except TransportError as exc:
            log.warning("cloud command poll failed: %s", exc)
            return 0
        handled = 0
        for item in items:
            try:
                command = self._parse_command(item)
            except ValueError as exc:
                log.warning("ignoring cloud command: %s", exc)
                continue
            record = await self._devices.submit_command(command)
            handled += 1
            try:
                await self._transport.post_command_result(
                    record.command_id, record.status.value, record.detail
                )
            except TransportError:
                log.warning("could not report the result of cloud command %s", record.command_id)
        return handled

    # ------------------------------------------------------------------ worker loop
    async def _next_wait(self) -> float:
        async with self._store.read() as tx:
            next_due = await tx.outbox.next_due_at()
        if next_due is None:
            return self._settings.interval
        seconds = (next_due - self._clock()).total_seconds()
        return max(0.0, min(self._settings.interval, seconds))

    async def _run(self) -> None:
        while True:
            try:
                await self.sync_once()
                if self._settings.poll_commands:
                    await self.poll_commands()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("cloud sync iteration failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=await self._next_wait() or 0.01)
            except TimeoutError:
                pass
            self._wake.clear()
