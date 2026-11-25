"""In-process dispatch of persisted events to the engines and the live-update channel."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from .contracts import NormalizedEvent

log = logging.getLogger(__name__)
Handler = Callable[[NormalizedEvent], Awaitable[None]]


class EventBus:
    """Handlers run sequentially in subscription order. A failing handler is logged and never
    affects the persisted event or the other handlers."""

    def __init__(self) -> None:
        self._handlers: list[tuple[str, Handler]] = []

    def subscribe(self, name: str, handler: Handler) -> None:
        self._handlers.append((name, handler))

    async def publish(self, event: NormalizedEvent) -> None:
        for name, handler in list(self._handlers):
            try:
                await handler(event)
            except Exception:
                log.exception("event handler %s failed for event %s", name, event.event_id)
