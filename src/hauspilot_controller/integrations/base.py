"""Adapter interface IF-8 (in-process). ILLUSTRATIVE sketch from Plan §8 / Handoff §3, to be
agreed in IOT-03: ``start`` gained an optional connection listener so that an adapter can
report that its upstream (e.g. Home Assistant) is gone and the devices become unavailable.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from ..domain.contracts import AdapterCommand, AdapterEvent, CommandResult, IngestResult

EmitEvent = Callable[[AdapterEvent], Awaitable[IngestResult]]
ConnectionListener = Callable[[str, bool], Awaitable[None]]  # (source, connected)


class DeviceAdapter(Protocol):
    source: str  # "simulator" | "home_assistant" | "mqtt"

    async def start(
        self, emit: EmitEvent, on_connection_change: ConnectionListener | None = None
    ) -> None: ...

    async def stop(self) -> None: ...

    async def send_command(self, cmd: AdapterCommand) -> CommandResult: ...

    async def snapshot(self) -> list[AdapterEvent]:
        """Current state of every known entity (initial=True), used after every (re)connect."""
        ...
