"""Outbox policy shared by every module that writes events the cloud must receive."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..persistence.records import OutboxRow


class OutboxPolicy:
    """Rows are written only when cloud sync is configured; the Cloud Sync Engine registers
    a waker so that a fresh row triggers an immediate delivery attempt."""

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled
        self._waker: Callable[[], None] | None = None

    def set_waker(self, waker: Callable[[], None] | None) -> None:
        self._waker = waker

    def wake(self) -> None:
        if self._waker is not None:
            self._waker()

    @staticmethod
    def row(stream: str, event_id: str, payload: dict[str, Any], now: datetime) -> OutboxRow:
        return OutboxRow(
            event_id=event_id, stream=stream, payload=payload, created_at=now, next_attempt_at=now
        )
