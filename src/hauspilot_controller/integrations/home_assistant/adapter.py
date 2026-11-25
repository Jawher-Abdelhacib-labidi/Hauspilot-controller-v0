"""Home Assistant adapter (IF-2): REST + WebSocket only, never HA's database (Plan §10.1).

HA integrates devices; HausPilot decides. On connection loss the adapter reports it so the
Runtime marks every HA device unavailable and the Security Engine reports degraded
protection ("a stale state is not a current state"). It reconnects with backoff and
re-imports state after every reconnect.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Protocol

from ...domain.contracts import (
    AVAILABILITY_CAPABILITY,
    AdapterCommand,
    AdapterEvent,
    Availability,
    CommandResult,
    utcnow,
)
from ..base import ConnectionListener, EmitEvent
from .mapping import SOURCE, command_to_service, normalise_state, parse_timestamp

log = logging.getLogger(__name__)


class HAError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class HAClient(Protocol):
    async def get_states(self) -> list[dict[str, Any]]: ...

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None: ...

    def subscribe(self) -> AbstractAsyncContextManager[AsyncIterator[dict[str, Any]]]:
        """Open the WebSocket and subscribe to ``state_changed``. Yields HA event dicts
        (``{"event_type", "data": {entity_id, new_state, old_state}, "time_fired"}``). The
        iterator ends or raises when the connection drops."""
        ...

    async def aclose(self) -> None: ...


class HomeAssistantAdapter:
    source = SOURCE

    def __init__(
        self,
        client: HAClient,
        *,
        clock: Callable[[], datetime] = utcnow,
        backoff_initial: float = 1.0,
        backoff_max: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self._clock = clock
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._sleep = sleep
        self._emit: EmitEvent | None = None
        self._listener: ConnectionListener | None = None
        self._connected: bool | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        return bool(self._connected)

    async def start(
        self, emit: EmitEvent, on_connection_change: ConnectionListener | None = None
    ) -> None:
        self._emit, self._listener = emit, on_connection_change
        self._task = asyncio.create_task(self._run(), name="home-assistant-adapter")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._client.aclose()

    async def snapshot(self) -> list[AdapterEvent]:
        return self._snapshot_events(await self._client.get_states())

    def _snapshot_events(self, states: list[dict[str, Any]]) -> list[AdapterEvent]:
        out: list[AdapterEvent] = []
        for s in states:
            ts = parse_timestamp(s.get("last_updated"), self._clock())
            out += normalise_state(s["entity_id"], s.get("state"), s.get("attributes"), ts,
                                   initial=True)
        return out

    async def send_command(self, cmd: AdapterCommand) -> CommandResult:
        if not self.connected:
            return CommandResult("failed", "Home Assistant is not connected")
        mapped = command_to_service(cmd.external_id, cmd.capability, cmd.action, cmd.value)
        if mapped is None:
            return CommandResult(
                "rejected", f"no Home Assistant service for {cmd.capability}/{cmd.action}"
            )
        domain, service, data = mapped
        try:
            await self._client.call_service(domain, service, data)
        except HAError as exc:
            # 4xx (except auth) means HA refused this call; everything else is a failure.
            refused = exc.status_code is not None and 400 <= exc.status_code < 500 and (
                exc.status_code not in (401, 403)
            )
            return CommandResult("rejected" if refused else "failed", str(exc))
        return CommandResult("accepted")  # accepted is NOT confirmed: wait for state_changed

    # ------------------------------------------------------------------ connection loop
    async def _set_connected(self, connected: bool) -> None:
        if self._connected == connected:
            return
        self._connected = connected
        if self._listener is not None:
            await self._listener(self.source, connected)

    async def _deliver(self, event: AdapterEvent) -> None:
        if self._emit is None:
            return
        try:
            await self._emit(event)
        except Exception:
            log.exception("could not ingest Home Assistant event for %s", event.external_id)

    async def _run(self) -> None:
        delay = self._backoff_initial
        while True:
            try:
                async with self._client.subscribe() as events:
                    states = await self._client.get_states()  # subscribe first: no gap
                    await self._set_connected(True)
                    delay = self._backoff_initial
                    for event in self._snapshot_events(states):
                        await self._deliver(event)
                    async for raw in events:
                        await self._handle(raw)
                log.warning("Home Assistant event stream ended")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Home Assistant link lost: %s", exc)
            await self._set_connected(False)
            await self._sleep(delay)
            delay = min(delay * 2, self._backoff_max)

    async def _handle(self, raw: dict[str, Any]) -> None:
        data = raw.get("data", raw)
        entity_id = data.get("entity_id")
        if not entity_id:
            return
        new = data.get("new_state")
        now = self._clock()
        if new is None:  # entity removed from HA
            await self._deliver(AdapterEvent(SOURCE, entity_id, AVAILABILITY_CAPABILITY, "offline",
                                             now, Availability.OFFLINE))
            return
        ts = parse_timestamp(new.get("last_updated") or raw.get("time_fired"), now)
        for event in normalise_state(entity_id, new.get("state"), new.get("attributes"), ts):
            await self._deliver(event)
