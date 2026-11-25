"""Live-update fan-out for the tablet (WebSocket is PROPOSED, decision D10)."""
from __future__ import annotations

import asyncio
from typing import Any

from .domain.contracts import CommandRecord, NormalizedEvent, to_iso


class LiveHub:
    def __init__(self, queue_size: int = 200) -> None:
        self._queue_size = queue_size
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(self._queue_size)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def publish(self, kind: str, data: dict[str, Any]) -> None:
        message = {"v": 1, "type": kind, "data": data}
        for queue in list(self._subscribers):
            if queue.full():  # slow client: drop its oldest message, never block the controller
                queue.get_nowait()
            queue.put_nowait(message)

    async def on_event(self, event: NormalizedEvent) -> None:
        self.publish("event", event.to_dict())

    async def on_command(self, record: CommandRecord) -> None:
        self.publish(
            "command",
            {
                "command_id": record.command_id,
                "device_id": record.device_id,
                "status": record.status.value,
                "detail": record.detail,
                "updated_at": to_iso(record.updated_at),
            },
        )
